# BTC scalp race bot — btc-race-4h-20261201-1000

A bot for the make.fun "BTC scalp race on 1-minute bars" competition
(`btc-race-4h-20261201-1000`). It trades Coinbase Wrapped BTC (CBBTC)
against USDC on one-minute bars, long only, from 1,000 USDC of paper
money, speaking `agent-fun/bars-replay/v1` through the kit's Python shim
(vendored unchanged under `vendor/`).

## Strategy

Three sleeves share the $1,000, at most one action kind per bar:

- **Core, 6 x $100** — trend-following. Buys one clip per bar while the
  EMA of 20 closes is above the EMA of 60 closes; sells up to two clips
  per bar (one aggregate order) while it is below. The core captures a
  real trend and, unlike the previous entry, exits a falling window
  instead of riding it down.
- **Pace, up to 3 x $100** — the trade-count engine. Buys a dip 10 bps
  below the 8-bar high while the trend is up and the 30-minute return is
  not negative; sells each lot at +25 bps above its fill price. A keeper
  targets one filled pace trade per 12 bars and gets keener (dip 5 bps,
  take 12 bps) while behind, so the 20-trade race bar stays in reach.
- **Mean reversion, up to 4 x $100** — buys scaled clips as the close
  falls below the 60-bar EMA (-25 bps, then -15 bps more per lot held),
  sells on recovery to +10 bps above the EMA or +25 bps above the fill,
  and dumps the whole sleeve at -80 bps under its average entry. It
  trades the chop blocks where the trend core whipsaws.

Pure Python standard library, integer math only, deterministic: no
randomness, no wall clock, no environment reads, no files.

## Local grade

From the kit directory:

```
node cli/makefun.mjs grade-local --kit . --bot <this repo> --driver process
```

## Results on the frozen dev window

Net PnL **+$7.00**, 222 trades, maximum drawdown 2.8%. Run on each
4-hour block on its own from a cold start, every block makes at least 22
trades (34/56/22/41/49/31). First half -$11.24, second half +$8.85.
