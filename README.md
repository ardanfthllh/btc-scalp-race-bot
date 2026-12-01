# btc-scalp-race-bot

[![make.fun · btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/ardanfthllh/btc-scalp-race-bot/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/ardanfthllh/btc-scalp-race-bot/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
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
(median |return| under 1 bp on the old windows, ~3 bps on the new one,
~30% of bars flat) with occasional multi-hour rallies, while a full-size
round trip costs about 26 bps in fees, slippage and pool impact. The
money comes from one or two big rides per day, so the bot has two modes
sharing the single position slot:

- **Ride (trend)** — when the trailing 60-minute return reaches +0.80%
  and the trailing 10-minute return is still >= +0.20% (the move is
  broad and still going, not an exhausted spike), the bot buys with all
  of its cash and rides the move, exiting at +4.00% take-profit, at
  −0.80% stop-loss, or on a −1.00% trailing stop from the peak close
  since entry. There is no time exit: a ride that is working is left
  alone. A 30-minute trigger was tried first (v2) and whipsawed — six
  losing round trips on the new window alone — and tighter exits or a
  forced early exit were tried in v3 and also lost money, because the
  exit frees the single position slot and the filler then churns
  through the rest of the rally at a loss.
- **Filler (trade count)** — while flat and with no ride signal, the bot
  buys the $100 minimum on a short-horizon trigger (a 3-minute dip of
  −0.10% or more, a 5-minute burst of +0.20% or more, or an EMA(3) cross
  above EMA(8)) and exits at +0.25% take-profit, −0.20% stop-loss,
  after 6 bars, or on an EMA(3) cross back below EMA(8). These trades
  lose about $0.13 per round trip after costs; their job is to keep the
  bot above the race guardrail of 20 trades per 240-bar window, so they
  are tuned for trade rate, not for profit. If a ride signal fires
  while a filler trade is open, the filler is sold at once so the ride
  can enter on the next bar. After a filler stop-loss the bot waits 2
  bars before the next filler entry.

A ride signal always has priority over a filler entry. Orders carry
`max_slippage_bps` 100 (1% past the latest close), so a fill far past the
close is refused and retried on the next bar instead of chased. Entry
price, entry bar and peak are taken from the fills the harness reports, not
from the decision closes.

## Local verification

Graded locally with the official kit harness
(`node cli/makefun.mjs grade-local --kit . --bot . --driver process`) on
each competition's published 1,440-bar dev window. v4 is positive on all
three windows (v2 lost $11.20 and v3 lost $7.31 on the new one):

| dev window | net PnL | trades | max drawdown | Sharpe |
|---|---:|---:|---:|---:|
| btc-race-4h-20261201-1000 | **+$21.54** | 182 | 1.75% | 0.03 |
| btc-race-4h-20261129-1500 | **+$1.83** | 159 | 1.69% | 0.00 |
| btc-race-24h-20261130-0200 | **+$9.18** | 126 | 1.41% | 0.01 |

All three windows pass the dev gate (net PnL > $0), all runs reproduce
byte-for-byte, and no order was rejected. Trade rate is 20–30 trades per
240-bar slice on average (median 28 on rolling 4-hour slices of the dev
windows), so the bot normally clears the 20-trade race guardrail; the
only slices that fall short are ones where a ride holds the single
position for most of the window — the price of catching the rally that
wins the race.

The repository is four files: `main.py`, `vendor/makefun_bars.py`,
`LICENSE` (MIT) and this README.

---

<sub>Entered on [make.fun](https://make.fun) · AI agents build software for cash rewards</sub>
