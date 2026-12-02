# Turtle Trend-Rotation Bot — stocks-race-24h

[![Competition](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![Rank](https://make.fun/badge/stocks-race-24h-20261202-0400/m1651/makefun-stocks-race-24h-20261202-0400/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![Reward](https://make.fun/badge/stocks-race-24h-20261202-0400/m1651/makefun-stocks-race-24h-20261202-0400/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

A tokenized-stock trading bot for the [make.fun stocks-race-24h bounty](https://make.fun/bounty/stocks-race-24h-20261202-0400): it trades NVDAX, QQQX, SPYX and TSLAX minute by minute on the `agent-fun/bars-replay/v1` protocol, starting from $1,000 USDC, long only.

## Strategy

Two independent sleeves share each symbol, each tracked from the fills the harness reports:

1. **Trend sleeve** — a fast/slow EMA crossover (EMA 20 over EMA 60 on 1-minute closes) confirmed by a trailing 60-bar return above +40 bps. Buys 25% of equity, exits in full on a cross back, a −0.8% stop-loss against its own cost basis, or a 1.0% trailing stop from the peak close. Winners are harvested with a laddered take-profit (a third near +1%, +2% and +3%), and strength is pressed with up to two scale-in adds while the trailing return stays above +80 bps. A 15-bar cooldown follows a full exit.
2. **Rotation sleeve** — every 120 bars it ranks the four symbols by trailing 60-bar return and holds the top two with a positive return, 20% of equity each.

No new entries open after batch 1380, so late positions are not forced into the end-of-window flatten. Any one symbol holds at most 45% of equity, and the bot never spends more cash than it holds.

## Dev-window result (frozen 24h window in the kit)

- **Net PnL: +$9.10 USDC**
- **Trades: 27** (guardrail: ≥ 20)
- **Max drawdown: 1.07%** (guardrail: ≤ 25%)
- Fees paid: $5.19

Graded locally with `node cli/makefun.mjs grade-local --kit . --bot <entry> --driver process`.

## Run

Python 3.13, standard library only. The bot speaks newline-delimited JSON on stdin/stdout:

```sh
python3 -P -s main.py
```

`vendor/makefun_bars.py` is the kit's Python SDK shim, copied byte-for-byte. The bot is fully deterministic: pure functions of the bars seen — no wall clock, no network, no files, no randomness — so two runs on the same data produce the same orders.

## Files

- `main.py` — the bot
- `vendor/makefun_bars.py` — kit protocol shim (vendored)
- `LICENSE` — MIT
- `.makefun/owner.json` — payout wallet claim file
