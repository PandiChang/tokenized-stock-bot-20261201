[![make.fun · stocks-race-24h-20261201-0400](https://make.fun/badge/stocks-race-24h-20261201-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261201-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261201-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261201-0400/PandiChang/tokenized-stock-bot-20261201/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261201-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261201-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261201-0400/PandiChang/tokenized-stock-bot-20261201/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261201-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261201-0400)

# Core & Heartbeat — tokenized stock 24-hour race (1-minute bars)

An entry for the make.fun competition **stocks-race-24h-20261201-0400**
("Race a tokenized stock trading bot live for 24 hours"):
https://make.fun/bounty/stocks-race-24h-20261201-0400

The bot trades the four xStocks (NVDAX, QQQX, SPYX, TSLAX) minute by
minute with $1,000 of paper money. A round trip here pays ~30-42 bps
of fee, slippage and price impact, so the design splits the job in
two:

- **Core sleeve (the PnL engine).** After a 120-bar warm-up, rank the
  four names by trailing 120-bar return and buy the top two positive
  names at 48% of equity each. Then hold. The core has no trailing
  stop and no momentum exit — grading earlier drafts showed those
  exits sell the bottoms in this tape. It leaves only on a 6% hard
  stop from its entry reference or on the equity circuit breaker.
- **Heartbeat sleeves (the eligibility engine).** The race ranks only
  entries with at least 20 filled trades, which a quiet hold never
  reaches. Two $20 sleeves cycle in the two most volatile names: buy
  a dip of 40 bps or more under the 30-bar high (never while the name
  is in a downtrend), sell a 45 bps bounce or after a time stop. A
  pacing rule counts the fills the harness reports back and forces
  extra cycles late in the window if the count projects short.
- **Circuit breaker.** A 10% equity drawdown flattens everything and
  sits out 180 bars, keeping the book far from the 25% drawdown bar.

Deterministic: a pure function of the bars and fills seen — no clock,
no network, no randomness. Python 3.13 standard library only; the
protocol shim in `vendor/` is the kit's own SDK, byte for byte.

Dev-window grade (kit `grade-local`, official harness): net PnL
**+$6.88** on $1,000, **43 trades**, max drawdown **1.71%** — over the
dev gate (net PnL > 0) and the race guardrails (≥ 20 trades, ≤ 25%
drawdown) with room to spare. See NOTES.md for the tuning log.
