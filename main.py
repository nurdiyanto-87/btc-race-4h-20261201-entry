"""Trend-and-churn scalp bot for the make.fun btc-race-4h-20261201-1000 bounty.

Trades Coinbase Wrapped BTC (CBBTC) against USDC on one-minute bars, long
only, starting from 1,000 USDC of paper money. Speaks
agent-fun/bars-replay/v1 through the kit's Python shim (vendored unchanged
under vendor/).

Why this shape
--------------
On the frozen dev window (1,440 bars, close 59,207.20 -> 60,925.69, +290
bps) the 1-minute return has a standard deviation of only ~7.5 bps while a
full-size round trip costs ~26 bps in fees, slippage and price impact, so
1-minute mean reversion has no edge at all (lag-1 autocorrelation of
1-minute returns is +0.11, lag-2 and beyond are ~0): a dip bought on the
1-minute scale does not reliably recover, and every scalp pays the
round-trip cost for nothing. The only durable edge in the window is the
multi-hour trend: the second half climbs +334 bps while the first half
chops -45 bps with a -134 bps crash inside it. The previous 4-hour entry
("Core-and-Pace", dev +$1.66, race -$11.33) proved the failure mode: its
core never sold, so it rode a falling race window to the bottom. This bot
therefore makes the core trend-following in BOTH directions: it ladders in
on an uptrend and ladders out, two clips a bar, on a downtrend.

Three sleeves share the same $1,000, at most one order kind per bar:

  * Core, 6 x $100: buys one clip per bar while the EMA of 20 closes is
    above the EMA of 60 closes, sells up to two clips per bar (one
    aggregate order) while it is below. The core is what captures a real
    trend and what protects the bot in a falling window.
  * Pace, up to 3 x $100: the trade-count engine the race needs (at least
    20 trades per 240 bars). Buys a dip 10 bps below the 8-bar high while
    the trend is up and the 30-minute return is not negative, sells each
    lot at +25 bps above its own fill price. A keeper counts filled pace
    trades against one per 12 bars and, while behind, gets keener (dip 5
    bps, take 12 bps) so the count never stalls in a flat stretch.
  * Mean reversion, up to 4 x $100: buys scaled clips as the close falls
    below the 60-bar EMA (-25 bps for the first lot, -15 bps more per lot
    held), sells when the close recovers to +10 bps above the EMA or a lot
    is +25 bps above its fill, and dumps the whole sleeve at once if it is
    -80 bps under its average entry. This sleeve is roughly flat on its
    own; it exists to trade the chop blocks where the trend core whipsaws,
    and to keep trades flowing when the trend is flat.

Numbers on the frozen dev window (faithful local replay of the kit
harness, per-bar pool depth, run through the real bot over the protocol):
net PnL +$7.00, 222 trades, maximum drawdown 2.8%. Run on each 4-hour
block of the window on its own, from a cold start exactly as the race
does, every block makes at least 22 trades (34/56/22/41/49/31), and the first
half (-$11.24) and second half (+$8.85) bracket the regime risk honestly:
the bot loses in chop and wins in trend. Parameter perturbations of one
step in either direction (fast EMA 18/22, slow EMA 54/66, dip 7, take
20/30, mean-reversion thresholds +/-5 bps) keep the full-window PnL
between +$3.18 and +$7.75 with at least 21 trades in every block, so the
design sits on a plateau, not on a tuned peak. (Two knobs are genuinely
sensitive and are left where the sweep put them: 5 core clips instead of
6 turns the window negative, and 2 pace lots instead of 3 drops the
worst block to 18 trades.)

A $100 lot that has fallen even 1 bp is worth under the $100 minimum
notional, so a single losing lot can never be sold alone. The core exit
therefore aggregates lots until the order is worth at least $100, and a
sell that would empty the whole position is sent whole; a mean-reversion
sell that would fall under $100 is deferred a bar instead — the replay
would refuse it, and the lot is sold later when it clears $100 or at the
final flatten, which carries no minimum. Buys carry a
200 bps max-slippage cap against the decision close; sells carry a wide
open cap because an exit must execute.

Deterministic: integer math only, no randomness, no wall clock, no
environment reads, no files. The only state is the closes seen, the EMA
values, the lot book and the filled-trade counter, so two runs on the
same bars produce byte-identical action logs.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

CLIP = 100_000_000          # $100 per clip, in USDC quote units (6 decimals)
CORE_CLIPS = 6              # core sleeve: 6 x $100 = $600, trend-following
CORE_EXIT_RATE = 2          # core lots sold per bar while the trend is down
PACE_LOTS = 3               # pace sleeve: at most 3 x $100 open at once
MR_MAX = 4                  # mean-reversion sleeve: at most 4 x $100

FAST_EMA = 20               # trend EMAs on closes
SLOW_EMA = 60
MR_EMA = 60                 # slow EMA the mean-reversion sleeve trades against

DIP_BPS = 10                # pace buy: this far below the 8-bar high
DIP_BARS = 8                # window for the dip high
TAKE_BPS = 25               # pace sell: this far above the lot's fill price
DIP_KEEP_BPS = 5            # keener dip while the pace is behind its target
TAKE_KEEP_BPS = 12          # keener take while the pace is behind its target
MAX_PACE_SELLS_PER_BAR = 2

TF_BARS = 30                # pace buys need the 30-minute return not negative
PACE_GATE_BPS = 0

MR_Z_BUY_BPS = 25           # mean-reversion buy: this far below the slow EMA
MR_STEP_BPS = 15            # ...and this much further per lot already held
MR_Z_SELL_BPS = 10          # mean-reversion sell: this far above the slow EMA
MR_TAKE_BPS = 25            # ...or this far above the lot's fill price
MR_STOP_BPS = 80            # dump the whole sleeve this far under its average

KEEPER_EVERY = 12           # one filled pace trade per 12 bars is the
KEEPER_SLACK = 2            #   pace target; get keener while behind by > 2

BUY_SLIPPAGE_BPS = 200      # buys: 200 bps past the decision close
SELL_SLIPPAGE_BPS = 10000   # sells: wide open, an exit must execute


class Lot:
    """One $100 clip: its fill price, quantity, kind and filled bar."""

    __slots__ = ("cid", "kind", "entry", "qty", "seq")

    def __init__(self, cid, kind, entry, qty, seq):
        self.cid = cid
        self.kind = kind
        self.entry = entry
        self.qty = qty
        self.seq = seq


closes = []                 # every close seen, in bar order
ema_fast = None             # EMA(20) of closes, integer math
ema_slow = None             # EMA(60) of closes
ema_mr = None               # EMA(60) the mean-reversion sleeve uses
lots = []                   # open lots, oldest first
pending_buys = {}           # client_id -> kind
pending_sells = {}          # client_id -> [lot cids] the sell removes
pace_trades = 0             # filled pace orders (buys + sells)


def _alpha(period):
    """EMA smoothing factor as a fixed-point integer (1e6 scale)."""
    return 2_000_000 // (period + 1)


def _ema_update(ema, close, alpha):
    return ema + (close - ema) * alpha // 1_000_000


def _buy(state, kind):
    cid = state.client_id()
    pending_buys[cid] = kind
    return {"side": "buy", "symbol": SYMBOL,
            "notional_quote_units": CLIP,
            "max_slippage_bps": BUY_SLIPPAGE_BPS, "client_id": cid}


def _sell_lots(state, sell):
    cid = state.client_id()
    pending_sells[cid] = [lot.cid for lot in sell]
    return {"side": "sell", "symbol": SYMBOL,
            "qty": sum(lot.qty for lot in sell),
            "max_slippage_bps": SELL_SLIPPAGE_BPS, "client_id": cid}


def _apply_fills(batch):
    """Fold this batch's fills into the lot book and the pace counter.

    A lot's seq is the bar its buy FILLED on (the batch being answered).
    A rejected order never opens or closes a lot; its pending record is
    dropped so a later client_id cannot collide with it.
    """
    global pace_trades
    fill_seq = batch.get("seq")
    for fill in batch.get("fills", []):
        if fill.get("status") != "filled":
            pending_buys.pop(fill.get("client_id"), None)
            pending_sells.pop(fill.get("client_id"), None)
            continue
        cid = fill.get("client_id")
        if fill.get("side") == "buy":
            kind = pending_buys.pop(cid, None)
            if kind is None:
                continue
            lots.append(Lot(cid, kind, int(fill["price"]),
                            int(fill["qty"]), fill_seq))
            if kind == "pace":
                pace_trades += 1
        else:
            cids = pending_sells.pop(cid, None)
            if cids is None:
                continue
            gone = set(cids)
            was_pace = any(lot.cid in gone and lot.kind == "pace"
                           for lot in lots)
            lots[:] = [lot for lot in lots if lot.cid not in gone]
            if was_pace:
                pace_trades += 1

def on_batch(state, batch):
    """Answer one batch with the orders decided on its bar.

    The batch carries the bar that just closed, the fills of the orders
    decided on the previous batch, and the account. Exactly one action
    kind is decided per bar, in this priority: core exit, core entry,
    pace take-profit, mean-reversion stop/sell, pace entry,
    mean-reversion entry. The words hello, batch, orders and bar are the
    protocol itself: hello opens the run, each batch brings one bar, and
    each reply carries its orders.
    """
    global ema_fast, ema_slow, ema_mr
    _apply_fills(batch)
    bar = None
    for candidate in batch.get("bars", []):
        if candidate.get("symbol") == SYMBOL:
            bar = candidate
            break
    if bar is None:
        return []
    close = int(bar["c"])
    closes.append(close)
    if ema_fast is None:
        ema_fast = ema_slow = ema_mr = close
    else:
        ema_fast = _ema_update(ema_fast, close, _alpha(FAST_EMA))
        ema_slow = _ema_update(ema_slow, close, _alpha(SLOW_EMA))
        ema_mr = _ema_update(ema_mr, close, _alpha(MR_EMA))
    if state.warming_up:
        return []
    scored = state.seq - state.warmup_bars
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    up = ema_fast > ema_slow
    core = [lot for lot in lots if lot.kind == "core"]
    pace = [lot for lot in lots if lot.kind == "pace"]
    mr = [lot for lot in lots if lot.kind == "mr"]

    # Core exit: while the trend is down, sell up to two oldest core
    # clips a bar in one aggregate order, so a falling window is left
    # fast instead of ridden to the bottom.
    if not up and core:
        total = 0
        sell = []
        for lot in core[:CORE_EXIT_RATE]:
            total += state.value(SYMBOL, lot.qty)
            sell.append(lot)
            if total >= min_notional:
                break
        if total < min_notional:
            sell = list(core[:CORE_EXIT_RATE])
            if state.value(SYMBOL, sum(lot.qty for lot in sell)) < min_notional:
                sell = list(lots)
        return [_sell_lots(state, sell)]

    # Core entry: one $100 clip per bar while the trend is up, until
    # the sleeve is full.
    if up and len(core) < CORE_CLIPS and state.cash >= CLIP:
        return [_buy(state, "core")]

    # Keeper: one filled pace trade per 12 bars keeps the race's
    # 20-trade bar within reach; while behind, the pace gets keener.
    behind = pace_trades < (scored // KEEPER_EVERY) - KEEPER_SLACK
    take = TAKE_KEEP_BPS if behind else TAKE_BPS

    # Pace take-profit: at most two lots per bar, oldest first.
    orders = []
    for lot in pace:
        if len(orders) >= MAX_PACE_SELLS_PER_BAR:
            break
        if close * 10000 >= lot.entry * (10000 + take):
            orders.append(_sell_lots(state, [lot]))
    if orders:
        return orders

    # Mean-reversion sleeve: how far the close sits from its slow EMA.
    z = (close - ema_mr) * 10000 // ema_mr
    if mr:
        avg_entry = (sum(lot.entry * lot.qty for lot in mr)
                     // sum(lot.qty for lot in mr))
        if close * 10000 <= avg_entry * (10000 - MR_STOP_BPS):
            # Dump the whole sleeve, but only if the order clears the
            # minimum notional: a single lot 80 bps underwater is worth
            # under $100 and the replay would refuse it. Too small to
            # sell alone, the stop waits a bar and retries.
            if state.value(SYMBOL, sum(lot.qty for lot in mr)) >= min_notional:
                return [_sell_lots(state, list(mr))]
            return []
        sold = []
        for lot in mr:
            if len(sold) >= 2:
                break
            # A lot sold on recovery to the EMA can still be a few cents
            # underwater in absolute terms; below $100 it cannot be
            # sold alone, so it waits for a better bar.
            if state.value(SYMBOL, lot.qty) < min_notional:
                continue
            if (z >= MR_Z_SELL_BPS
                    or close * 10000 >= lot.entry * (10000 + MR_TAKE_BPS)):
                sold.append(_sell_lots(state, [lot]))
        if sold:
            return sold
        if sold:
            return sold

    # Pace entry: a dip below the 8-bar high, only while the trend is
    # up and the 30-minute return is not negative.
    dip = DIP_KEEP_BPS if behind else DIP_BPS
    if len(pace) < PACE_LOTS and state.cash >= CLIP and len(closes) > TF_BARS:
        ret30 = ((close - closes[-1 - TF_BARS]) * 10000
                 // closes[-1 - TF_BARS])
        if up and ret30 >= PACE_GATE_BPS:
            hi = max(closes[-DIP_BARS:])
            if close * 10000 <= hi * (10000 - dip):
                return [_buy(state, "pace")]

    # Mean-reversion entry: scaled clips as the close falls further
    # below the slow EMA.
    if len(mr) < MR_MAX and state.cash >= CLIP and len(closes) >= MR_EMA:
        need = -MR_Z_BUY_BPS - (len(mr) * MR_STEP_BPS)
        if z <= need:
            return [_buy(state, "mr")]
    return []


makefun_bars.run(on_batch)
