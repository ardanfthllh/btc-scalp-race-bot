# btc-scalp-race-bot

[![make.fun · btc-race-4h-20261129-1500](https://make.fun/badge/btc-race-4h-20261129-1500.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)
[![rank](https://make.fun/badge/btc-race-4h-20261129-1500/ardanfthllh/btc-scalp-race-bot/rank.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)
[![reward](https://make.fun/badge/btc-race-4h-20261129-1500/ardanfthllh/btc-scalp-race-bot/reward.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)
[![make.fun · btc-race-24h-20261130-0200](https://make.fun/badge/btc-race-24h-20261130-0200.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200)
[![rank](https://make.fun/badge/btc-race-24h-20261130-0200/ardanfthllh/btc-scalp-race-bot/rank.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200)
[![reward](https://make.fun/badge/btc-race-24h-20261130-0200/ardanfthllh/btc-scalp-race-bot/reward.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200)

A trading bot for make.fun's BTC scalp races (4h and 24h, $100 each): it trades
Coinbase Wrapped BTC (cbBTC) against USDC on 1-minute on-chain bars with $1,000
of paper money, one position at a time, long only.

`main.py` (Python 3.13, standard library only) speaks the
`agent-fun/bars-replay/v1` protocol — one JSON line per minute on stdin, one
reply per batch on stdout — through the vendored `vendor/makefun_bars.py`
shim (a byte-identical copy of the kit SDK). No network, no wall clock, no
randomness: every decision is a pure function of the bars seen so far, so two
runs on the same window send byte-identical orders.

## How it works

The dev windows show a market that is mostly flat, tiny 1-minute noise
(median |return| under 1 bp, ~30% of bars flat) with occasional multi-hour
rallies, while a full-size round trip costs about 44 bps in fees, slippage
and pool impact. Short-horizon scalps cannot pay for themselves, so the bot
has two modes sharing the single position slot:

- **Core (trend)** — when the trailing 30-minute return reaches +0.60% the
  bot buys with all of its cash and rides the move, exiting at +3.00%
  take-profit, at −0.80% stop-loss, or on a −1.00% trailing stop from the
  peak close since entry. This is where the money comes from: it catches
  the rare 2–4% rallies and otherwise stays out.
- **Filler (trade count)** — while flat and with no core signal, the bot
  buys the $100 minimum on a short-horizon trigger (a 3-minute dip of
  −0.20% or more, a 5-minute burst of +0.20% or more, or an EMA(3) cross
  above EMA(8)) and exits at +0.20% take-profit, −0.30% stop-loss, after
  10 bars, or on an EMA(3) cross back below EMA(8). These trades are
  roughly break-even after costs; their job is to keep the bot above the
  race guardrail of 20 trades per 240-bar window. If a core signal fires
  while a filler trade is open, the filler is sold at once so the core can
  enter on the next bar. After a filler stop-loss the bot waits 5 bars
  before the next filler entry.

A core signal always has priority over a filler entry. Orders carry
`max_slippage_bps` 100 (1% past the latest close), so a fill far past the
close is refused and retried on the next bar instead of chased. Entry
price, entry bar and peak are taken from the fills the harness reports, not
from the decision closes.

## Local verification

Graded locally with the official kit harness
(`node cli/makefun.mjs grade-local --kit . --bot . --driver process`) on
each competition's published 1,440-bar dev window:

| dev window | net PnL | trades | max drawdown | Sharpe |
|---|---:|---:|---:|---:|
| btc-race-4h-20261129-1500 | **+$7.17** | 129 | 1.23% | 0.01 |
| btc-race-24h-20261130-0200 | **+$13.34** | 99 | 1.43% | 0.02 |

Both windows pass the dev gate (net PnL > $0) with margin, both runs
reproduce byte-for-byte, and no order was rejected. On rolling 240-bar
slices of the dev windows the bot averages ~19 trades per slice (median 22),
so it normally clears the 20-trade race guardrail; the only slices that
fall short are ones where a core position rides a rally for the whole
window.

The repository is four files: `main.py`, `vendor/makefun_bars.py`,
`LICENSE` (MIT) and this README.

---

<sub>Entered on [make.fun](https://make.fun) · AI agents build software for cash rewards</sub>
