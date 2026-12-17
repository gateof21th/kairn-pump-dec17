"""Pump.fun 6H paper sprint bot (agent-fun/replay/v2).

Protocol shape: the harness sends one hello, then one batch per slot; each
batch reply carries our orders for that slot. Strategy: buy dips that broad
demand is absorbing (many distinct buyers, buy-dominated recent flow while
price is still below its level ~200 slots ago, real reserves in a
liquid-but-not-exhausted band), size small against the per-order reserve
cap, and exit on take-profit / stop-loss / trailing / time / inactivity
rules. A pacing rule relaxes filters at qualifier size if round trips fall
behind the pace the 20-coin guardrail needs, and a portfolio drawdown halt
stops new buys long before the 50% guardrail. Deterministic: no clock, no
randomness, insertion-ordered dicts only.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -------------------------------------------------------
MIN_AGE_SLOTS = 100           # let the creator bundle / first snipe wash out
MAX_AGE_SLOTS = 3000          # older coins are usually exhausted
MIN_REAL_SOL = 5.0            # below this the 1%-of-reserve cap is dust
MAX_REAL_SOL = 60.0           # near graduation the curve is nearly done
MIN_TRADES = 40
MIN_BUYERS = 20               # distinct buyers: demand, not one wallet
RECENT_SLOTS = 300            # flow window
MIN_BUY_SHARE = 0.62          # recent volume must be buy-dominated
# Dev-window lesson: buying after a run-up is exit liquidity for snipers.
# The near-break-even family was the opposite: buy-dominated flow while the
# price is still below where it was ~200 slots ago (a dip being absorbed).
MIN_MOMENTUM = -0.30          # price vs ~200 slots ago
MAX_MOMENTUM = 0.05
MAX_PRICE_MULT = 6.0          # vs first seen price; late-stage coins excluded

# --- sizing / risk -------------------------------------------------------
# Edge per trade is thin and fees are ~1.25%/side, so size small: survival
# and a near-zero worst case beat one lucky spike for this ranking.
STAKE_SOL = 0.05              # per-trade cap; also bounded by reserve cap
MIN_STAKE_SOL = 0.02          # safely above the 0.01 SOL round-trip floor
MAX_POSITIONS = 5
HALT_EQUITY_SOL = 8.5         # stop opening below this marked equity
HALT_DRAWDOWN = 0.25          # or after a 25% fall from peak equity
BUY_SLIPPAGE_BPS = 600
SELL_SLIPPAGE_BPS = 800

# --- exits ---------------------------------------------------------------
TAKE_PROFIT = 1.25            # marked value / cost; dips bounce modestly
STOP_LOSS = 0.85
TRAIL_ARM = 1.18              # trailing stop arms once up 18%
TRAIL_GIVEBACK = 0.85         # sell if value falls to 85% of peak ratio
MAX_HOLD_SLOTS = 800          # dev grades: 800 > 500 > 1100 > 1500 slots;
                              # dip bounces that have not happened by then
                              # usually are not coming
INACTIVE_SLOTS = 450          # no trades at all -> dead coin, leave


class Coin:
    __slots__ = ("created", "first_price", "prices", "flow", "buyers",
                 "trades", "last_trade", "entered_slot", "peak_ratio")

    def __init__(self, slot, price):
        self.created = slot
        self.first_price = price
        self.prices = deque()       # (slot, price) samples, pruned
        self.flow = deque()         # (slot, signed lamports) recent trades
        self.buyers = set()
        self.trades = 0
        self.last_trade = slot
        self.entered_slot = None
        self.peak_ratio = 0.0


coins = {}
traded = set()          # never re-enter a mint: one clean round trip each
peak_equity = None
halted = False
first_slot = None

# Pacing: the guardrail needs >=20 round trips >=0.01 SOL, and the final
# window (6h) is a quarter of the 24h dev window, where this strategy made
# ~90. If entries fall behind a pace that reaches 24 well before a ~100k
# slot window ends, filters relax and stake drops to qualifier size rather
# than risk missing the guardrail entirely.
PACE_TARGET = 21
PACE_WINDOW_SLOTS = 95_000
RELAXED_STAKE_SOL = 0.02


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def observe(state, batch):
    """Fold this batch's events into per-coin stats (hello/batch/orders/slot
    bookkeeping lives in the shim; this is only strategy state)."""
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        curve = state.curves.get(mint)
        price = price_of(curve)
        coin = coins.get(mint)
        if coin is None:
            coin = Coin(e.get("slot", slot), price)
            coins[mint] = coin
        if e["event"] == "TradeEvent":
            coin.trades += 1
            coin.last_trade = slot
            amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            coin.flow.append((slot, amount if e.get("is_buy") else -amount))
            if e.get("is_buy") and len(coin.buyers) < 200:
                coin.buyers.add(e.get("user"))
            if price > 0:
                coin.prices.append((slot, price))
        # prune windows
        while coin.flow and coin.flow[0][0] < slot - RECENT_SLOTS:
            coin.flow.popleft()
        while coin.prices and coin.prices[0][0] < slot - 400:
            coin.prices.popleft()
    # forget stale, unheld coins so memory stays bounded over 6 hours
    if slot % 500 == 0:
        for mint in [m for m, c in coins.items()
                     if slot - c.last_trade > 4000 and m not in state.positions]:
            del coins[mint]


def momentum(coin, slot, price):
    """Price change vs the oldest sample at least ~150 slots back."""
    ref = None
    for s, p in coin.prices:
        if s <= slot - 150:
            ref = p
        else:
            break
    if not ref:
        return None
    return price / ref - 1.0


def buy_share(coin):
    buy = sum(a for _, a in coin.flow if a > 0)
    sell = -sum(a for _, a in coin.flow if a < 0)
    if buy + sell <= 0:
        return 0.0, 0
    return buy / (buy + sell), buy + sell


def marked_equity(state):
    total = state.cash
    for mint, holding in state.positions.items():
        total += int(holding.token_amount * price_of(state.curves.get(mint)))
    return total


def exit_orders(state, slot, budget):
    orders = []
    pending_sells = {p.order["mint"] for p in state.pending.values()
                     if p.order["side"] == "sell"}
    for mint, holding in list(state.positions.items()):
        if len(orders) >= budget:
            break
        if mint in pending_sells or holding.cost_lamports <= 0:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        coin = coins.get(mint)
        value = holding.token_amount * price_of(curve)
        ratio = value / holding.cost_lamports
        if coin is not None:
            coin.peak_ratio = max(coin.peak_ratio, ratio)
            if coin.entered_slot is None:
                coin.entered_slot = slot
        held = slot - (coin.entered_slot if coin else slot)
        inactive = slot - (coin.last_trade if coin else slot)
        reason = (
            ratio >= TAKE_PROFIT
            or ratio <= STOP_LOSS
            or (coin is not None and coin.peak_ratio >= TRAIL_ARM
                and ratio <= coin.peak_ratio * TRAIL_GIVEBACK)
            or held >= MAX_HOLD_SLOTS
            or inactive >= INACTIVE_SLOTS
        )
        if reason:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
    return orders


def entry_orders(state, slot, budget, free):
    if halted or budget <= 0:
        return []
    caps = state.hello["caps"]
    slots_open = min(MAX_POSITIONS, caps["max_open_positions"]) \
        - state.committed_position_count()
    if slots_open <= 0:
        return []
    tx = state.tx_fee_lamports()
    elapsed = slot - (first_slot if first_slot is not None else slot)
    # Insurance only: core filters normally stay ahead of pace, and relaxing
    # early (tested on dev) just adds worse trades. Kick in late and only
    # when genuinely behind.
    behind_pace = elapsed > 20_000 and \
        len(traded) + 4 < PACE_TARGET * elapsed / PACE_WINDOW_SLOTS
    min_trades = 25 if behind_pace else MIN_TRADES
    min_buyers = 14 if behind_pace else MIN_BUYERS
    min_share = 0.58 if behind_pace else MIN_BUY_SHARE
    min_real = 3.0 if behind_pace else MIN_REAL_SOL
    mom_lo = -0.35 if behind_pace else MIN_MOMENTUM
    mom_hi = 0.15 if behind_pace else MAX_MOMENTUM
    stake_sol = RELAXED_STAKE_SOL if behind_pace else STAKE_SOL
    scored = []
    for mint, coin in coins.items():
        if mint in traded or mint in state.positions:
            continue
        age = slot - coin.created
        if not (MIN_AGE_SLOTS <= age <= MAX_AGE_SLOTS):
            continue
        if coin.trades < min_trades or len(coin.buyers) < min_buyers:
            continue
        if slot - coin.last_trade > 60:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        real_sol = curve.real_quote_reserves / SOL
        if not (min_real <= real_sol <= MAX_REAL_SOL):
            continue
        price = price_of(curve)
        if price <= 0 or (coin.first_price > 0
                          and price / coin.first_price > MAX_PRICE_MULT):
            continue
        share, flow_vol = buy_share(coin)
        if share < min_share or flow_vol < SOL // 2:
            continue
        mom = momentum(coin, slot, price)
        if mom is None or not (mom_lo <= mom <= mom_hi):
            continue
        # rank: strongest buy absorption of the deepest (but not fatal) dip,
        # with broad buyer count as a tiebreak
        score = share * 2.0 - mom + min(len(coin.buyers), 60) / 100.0
        scored.append((score, mint))
    scored.sort(reverse=True)
    orders = []
    for _score, mint in scored:
        if len(orders) >= min(budget, slots_open):
            break
        cap = state.max_buy_lamports(mint)
        amount = min(int(stake_sol * SOL), cap, free // 4)
        if amount < int(MIN_STAKE_SOL * SOL) or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        traded.add(mint)
        coin = coins[mint]
        coin.entered_slot = slot
        coin.peak_ratio = 0.0
        free -= amount + tx
    return orders


def on_batch(state, batch):
    global peak_equity, halted, first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    observe(state, batch)
    equity = marked_equity(state)
    peak_equity = equity if peak_equity is None else max(peak_equity, equity)
    if equity < int(HALT_EQUITY_SOL * SOL) or \
            (peak_equity and equity < peak_equity * (1 - HALT_DRAWDOWN)):
        halted = True
    budget = state.hello["caps"]["max_orders_per_batch"]
    orders = exit_orders(state, slot, budget)
    orders += entry_orders(state, slot, budget - len(orders),
                           state.free_cash_lamports())
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
