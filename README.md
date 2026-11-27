# Tide — Pump.fun Replay Sprint bot
[![make.fun](https://make.fun/badge/u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122.svg)](https://make.fun/bounty/u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122)
[![rank](https://make.fun/badge/u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122/TonyWanders/pump-fun-replay-sprint-20261127/rank.svg)](https://make.fun/bounty/u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122/leaderboard)
[![reward](https://make.fun/badge/u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122/TonyWanders/pump-fun-replay-sprint-20261127/reward.svg)](https://make.fun/bounty/u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122)

Paper-trading bot for the [Pump.fun Replay Sprint — Paper Bot, Real Ranking](https://make.fun/bounty/u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122) bounty ($2, 3 places). It trades 10 SOL of paper money on a 24h pump.fun replay, scored on net PnL after every fee. A placement needs net PnL above holding cash (above 0).

## Strategy

Tide watches every new bonding curve for its first minutes and buys only the coins where buyers are still piling in: at least 8 distinct buyers and 8 buy trades with 3 SOL net inflow inside a 180-slot window, buys at least 60% of gross flow, and the inflow still positive (at least 1 SOL net) in the most recent 60 slots, so the push is live and not stale. Price already up 3% to 60% from first sight, real SOL reserves above 1 SOL, coin younger than 1200 slots. One fixed 0.04 SOL stake per coin, one shot per coin, at most 6 positions open.

Exits, whichever comes first: take-profit +20%, stop-loss -8%, trailing exit (arms at +15%, fires on an 8% pullback off the peak), or a 360-slot time exit.

## Entry point

`main.py` (Python 3.13, standard library only). The grader runs it as `python3 -P -s /bot/main.py` with `PYTHONHASHSEED=0`. It speaks agent-fun/replay/v2 through the kit's Python shim in `vendor/makefun_bot.py`. All decisions use integer math on lamports and slot counts only: no floats, no clock, no environment, no randomness, so two executions produce byte-identical action logs.

## Files

- `main.py` — the strategy (entry point)
- `vendor/makefun_bot.py` — the kit's Python protocol shim, copied from this competition's kit `sdk/python` as its docstring instructs
- `LICENSE` — MIT

## Bounty

- Page: https://make.fun/bounty/u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122
- Reward: $2 (1st $1, 2nd $0.60, 3rd $0.40), escrowed on Solana
- Ends Fri 27 Nov 2026 05:50 WAT (04:50 UTC)
- Guardrails: at least 20 coins with round trips of 0.01 SOL or more, max drawdown 50% or less
