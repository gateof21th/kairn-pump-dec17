# Pump.fun 6H Paper Sprint — demand-absorbed dip bot

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/gateof21th/kairn-pump-dec17/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/gateof21th/kairn-pump-dec17/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)

Paper-trading bot for make.fun's `pumpfun-replay` template (10 SOL paper
capital, 6-hour forward window, ranked by net PnL). No real funds, no
network calls, Python standard library only (`vendor/makefun_bot.py` is the
kit's protocol shim).

## Strategy

Most pump.fun coins die within minutes, and round-trip fees (~1.25% per
side plus transaction fees) punish churn. The first version of this bot
bought momentum breakouts and lost 1.64 SOL on the dev window: buying
after a run-up is exit liquidity for snipers. What survived testing was
the opposite — buy-dominated flow absorbing a dip:

- **Entry filters:** coin age 100–3000 slots, real reserves 5–60 SOL
  (liquid but not near graduation), at least 40 trades from at least 20
  distinct buyers, recent (300-slot) flow at least 62% buys with at least
  0.5 SOL behind it, price between -30% and +5% vs ~200 slots ago (a dip
  being absorbed, not a breakout being chased), and price no more than 6x
  its first seen price. Candidates are ranked by buy share, dip depth and
  buyer count.
- **Sizing:** at most 0.05 SOL per trade — the per-trade edge is thin, so
  survival beats one lucky spike — also bounded by the harness's
  1%-of-real-reserve order cap and free cash; minimum 0.02 SOL so every
  round trip clears the 0.01 SOL qualifier. At most 5 open positions, one
  entry per mint ever.
- **Pacing insurance:** the guardrail needs at least 20 round trips and
  the final window (6h) is a quarter of the dev window (24h). If entries
  fall well behind a pace reaching ~21 round trips, filters relax slightly
  and stake drops to 0.02 SOL rather than risk missing the guardrail.
- **Exits:** take-profit at +25% marked value, stop-loss at -15%, a
  trailing stop (arms at +18%, sells on a fall to 85% of the peak ratio),
  an 800-slot maximum hold (dev grades preferred 800 over 500/1100/1500),
  and an inactivity exit after 450 tradeless slots.
- **Portfolio guardrail:** new buys halt permanently if marked equity
  falls below 8.5 SOL or 25% below its peak — well inside the 50%
  maximum-drawdown guardrail.

Deterministic (no clock, no randomness), so the two grading executions
produce identical orders.

## Backtest

Graded locally on the kit's dev window (24h of chain data; the final is a
separate unseen 6h) with
`node cli/makefun.mjs grade-local --kit . --bot <repo> --driver process --worktree`
(process driver: no Docker daemon on this machine; the bot itself is plain
stdlib Python and the regrade reproduced byte for byte):

- **Net PnL -0.038 SOL** on 10 SOL paper capital, 91 round trips over 91
  coins, 45% win rate, max drawdown 1.8%, guardrails met (91 coins with a
  round trip of at least 0.01 SOL). Fees were 0.109 SOL curve + 0.019 SOL
  transaction — the strategy is roughly break-even before fees, which is
  exactly why position size is kept small.
- For scale, the kit's own baselines on the same window: hold-cash 0
  (fails the 20-coin guardrail), equal-weight -0.019 (also fails it),
  pilot sniper -0.466, pilot reversion -4.36, pilot momentum -9.43.
- An offline simulator over the same events agreed on the ordering
  (dip-absorption near break-even, momentum-chasing clearly negative) and
  its quarter-by-quarter split for the dip family was mixed rather than
  one lucky quarter carrying everything.

Honest caveat: dev PnL is slightly negative, so this is a
minimise-the-bleed, stay-eligible entry, not a proven money printer.
`grade-local --stress 4` rebuilt copies of the dev window all lost more
(median -0.29 SOL, range -0.38 to -0.11), so the dev score flatters the
strategy; the final window is unseen future data and nothing here is a
forecast.
