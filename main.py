"""btc-race 4h scalper: dip-bounce core + 23-bar pace-keeper churn.

Strategy, all integer math in micro-USDC on the bar closes:
- Open long once on the first bar: buy all cash, target +75 bps.
- Core dip-bounce on the last 61 closes: a close within 0.1% of the
  61-bar low marks low_bar; while long, exit on target, on a 1% pullback
  from the peak, or on a stale trade (older than 60 bars and under
  +30 bps); while flat, re-enter on a bounce (close >= low * 1.003
  within 5 bars of the low, 61-bar range >= 1%).
- Pace-keeper churn: one $110 pair every 23 bars, sell-first when the
  position is worth >= $105, buy-first otherwise; each pair is closed
  on the next batch. At most one pair is open at a time.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
SLICE_QUOTE = 110_000_000          # $110 per churn leg
MAX_SLIPPAGE_BPS = 10_000
CHURN_EVERY_BARS = 23
MIN_CASH = 100_000_000             # $100: smallest buy the market takes
SELL_MIN_VALUE = 105_000_000       # $105: position value that allows a sell-first pair
LOOKBACK = 61
LAST_BAR_NO_PAIR = 1430

closes = []
bars_seen = 0
core_long = False
entry = 0
entry_bar = 0
peak = 0
low_bar = -10 ** 9
exit_bar = -10 ** 9
cur_target = 75
pairs_started = 0
open_pair_no = 0
need_buyback = False
need_sellback = False
slice_qty = 0
pending = {}
filled_legs = 0
core_seq = 0


def qty_for(state, notional, price):
    sym = state.symbols[SYMBOL]
    quote_scale = state.hello["capital"]["quote_scale"]
    return (notional * 10 ** (sym["qty_scale"] + sym["price_scale"])
            // (price * 10 ** quote_scale))


def position_qty(state):
    pos = state.positions.get(SYMBOL)
    return pos.qty if pos is not None else 0


def on_batch(state, batch):
    global bars_seen, core_long, entry, entry_bar, peak, low_bar, exit_bar
    global cur_target, pairs_started, open_pair_no
    global need_buyback, need_sellback, slice_qty, filled_legs, core_seq

    # Fills for last batch's orders: clear pending legs, count churn fills.
    for fill in batch.get("fills", []):
        kind = pending.pop(fill.get("client_id", ""), None)
        if kind is not None and fill.get("status") == "filled":
            filled_legs += 1

    bar = None
    for b in batch.get("bars", []):
        if b.get("symbol") == SYMBOL:
            bar = b
            break
    if bar is None:
        return []
    close = int(bar["c"])
    closes.append(close)
    if state.warming_up:
        return []

    bars_seen += 1
    orders = []

    def buy(notional, cid):
        orders.append({"side": "buy", "client_id": cid, "symbol": SYMBOL,
                       "notional_quote_units": notional,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS})

    def sell(qty, cid):
        orders.append({"side": "sell", "client_id": cid, "symbol": SYMBOL,
                       "qty": qty, "max_slippage_bps": MAX_SLIPPAGE_BPS})

    # 1. Close the open churn pair.
    if need_buyback:
        need_buyback = False
        if core_long and state.cash >= MIN_CASH:
            buy(min(SLICE_QUOTE, state.cash), "cb%d" % open_pair_no)
            pending["cb%d" % open_pair_no] = "cb"
    if need_sellback:
        need_sellback = False
        qty = position_qty(state)
        if qty > 0:
            if qty * 100 <= slice_qty * 102:
                sell(qty, "cv%d" % open_pair_no)
            else:
                sell(min(slice_qty, qty), "cv%d" % open_pair_no)
            pending["cv%d" % open_pair_no] = "cv"

    # 2. Open long once, on the first bar.
    if bars_seen == 1 and not core_long and state.cash >= MIN_CASH:
        core_seq += 1
        buy(state.cash, "core%d" % core_seq)
        core_long = True
        entry = close
        entry_bar = bars_seen
        peak = close
        cur_target = 75

    # 3. Core dip-bounce on the last 61 closes.
    if len(closes) >= LOOKBACK:
        window = closes[-LOOKBACK:]
        lo = min(window)
        hi = max(window)
        if close <= lo * 1001 // 1000:
            low_bar = bars_seen
        if core_long:
            if close > peak:
                peak = close
            target_price = entry * (10000 + cur_target) // 10000
            stale = (bars_seen - entry_bar > 60
                     and close < entry * 1003 // 1000)
            if close >= target_price or close <= peak * 99 // 100 or stale:
                qty = position_qty(state)
                if qty > 0:
                    core_seq += 1
                    sell(qty, "core%d" % core_seq)
                core_long = False
                exit_bar = bars_seen
        elif (bars_seen - exit_bar >= 15 and bars_seen - low_bar <= 5
                and close >= lo * 1003 // 1000 and hi >= lo * 101 // 100
                and state.cash >= MIN_CASH):
            core_seq += 1
            buy(state.cash, "core%d" % core_seq)
            core_long = True
            entry = close
            entry_bar = bars_seen
            peak = close
            cur_target = 100

    # 4. Pace-keeper churn: one $110 pair every 23 bars.
    want_pairs = bars_seen // CHURN_EVERY_BARS
    if (bars_seen <= LAST_BAR_NO_PAIR and pairs_started < want_pairs
            and filled_legs + len(pending) < 2 * want_pairs
            and not need_buyback and not need_sellback):
        qty = position_qty(state)
        pval = state.value(SYMBOL, qty) if qty > 0 else 0
        if pval >= SELL_MIN_VALUE:
            leg = min(qty_for(state, SLICE_QUOTE, close), qty)
            if leg > 0:
                pairs_started += 1
                open_pair_no = pairs_started
                sell(leg, "cs%d" % open_pair_no)
                pending["cs%d" % open_pair_no] = "cs"
                need_buyback = True
                slice_qty = leg
        elif state.cash >= SLICE_QUOTE:
            pairs_started += 1
            open_pair_no = pairs_started
            buy(SLICE_QUOTE, "cu%d" % open_pair_no)
            pending["cu%d" % open_pair_no] = "cu"
            need_sellback = True
            slice_qty = qty_for(state, SLICE_QUOTE, close)

    return orders


makefun_bars.run(on_batch)
