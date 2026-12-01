"""Core-and-heartbeat bot for the make.fun tokenized-stocks 24h race.

Design (learned from grading the kit baselines and several earlier
drafts on the dev window: every extra round trip pays ~30-42 bps of
fee, slippage and impact, so churn is the main enemy; exits timed by
trailing returns sell the bottoms; and the low-volatility names can
never outrun their trading costs):

- Core sleeve: after a warm-up, rank the four xStocks by trailing
  120-bar return and buy the top two positive names at core size.
  Then hold: the core leaves only on a deep hard stop from its entry
  reference or on the equity circuit breaker. This is the PnL engine.
- Heartbeat sleeves: the race's guardrail needs at least 20 filled
  trades, which a quiet hold never reaches. Two small fixed-notional
  sleeves cycle in the two most volatile names: buy a dip under the
  recent high (only while that name is not in a downtrend), sell the
  bounce or after a time stop. A cycle costs cents at this size, and
  a pacing rule that counts the fills reported back in each batch
  forces extra cycles late in the window if the count projects short
  of the bar. This is the eligibility engine.
- An equity circuit breaker flattens everything and sits out after a
  deep drawdown, keeping the book far from the 25% drawdown bar.

Deterministic: pure functions of the bars and fills seen; no clock,
no network, no randomness. Standard library only.

Tuning history (official dev grades, see NOTES.md): concentrated
momentum rotation -$33.45, equal-weight rebalancing -$21.34, a single
heartbeat sleeve -$6.77, removing the trend-break exit +$5.61, and
this two-sleeve version +$6.88 with 43 trades.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- core tunables ---------------------------------------------------------
WARMUP = 120             # bars of history before anything trades
RET_L = 120              # trailing-return lookback for ranking (bars)
RET_FLOOR_BPS = 5.0      # a core name's trailing return must beat this
CORE_W = 0.48            # equity weight per core name (two names => 0.96)
CORE_MAX = 2             # core names held at once
HARD_STOP_BPS = 600.0    # per-name hard stop from the entry reference
BLACKOUT = 240           # bars a stopped name sits out
RECHECK = 30             # bars between core re-evaluations while flat

# --- heartbeat tunables ----------------------------------------------------
VOL_L = 120               # realized-vol lookback (bars)
HB_NOTIONAL = 20_000_000  # 20 USDC in quote units, per sleeve
HB_DIP_BPS = 40.0         # buy when this far under the 30-bar high
HB_HIGH_L = 30            # lookback for the dip reference high
HB_BOUNCE_BPS = 45.0      # sell when this far above the sleeve's entry
HB_MAX_HOLD = 90          # bars after which a sleeve sells anyway
HB_TREND_BPS = -30.0      # no dip-buying while the name falls faster than this
HB_COOLDOWN = 45          # bars before a sleeve may cycle a name again
TARGET_FILLS = 30         # fills to bank over the window (bar is 20)
WINDOW_BARS = 1440
PACE_SPAN = 200           # latest spacing between forced cycles

# --- shared ----------------------------------------------------------------
BREAKER_DD = 0.10         # equity drawdown that trips the circuit breaker
BREAKER_SIT = 180         # bars to sit out after the breaker trips
MAX_SLIP = 300            # max_slippage_bps sent on every order
MIN_NOTIONAL = 1_000_000  # 1 USDC in quote units

SYMS = []
closes = {}               # symbol -> list of int closes
fills_seen = 0            # my filled orders so far (from batch fills)
core = {}                 # symbol -> entry reference close
core_out_until = {}       # symbol -> seq until which it is blacked out
last_core_check = -10**9
peak_equity = 0
sit_out = 0
slots = [None, None]      # heartbeat sleeves: dicts or None
hb_cool_until = {}        # symbol -> seq before which no new cycle starts


def _ret(hist, n):
    if len(hist) <= n:
        return None
    a, b = hist[-n - 1], hist[-1]
    if a <= 0:
        return None
    return (b / a - 1.0) * 10_000.0


def _vol(hist, n):
    if len(hist) <= n:
        return None
    seg = hist[-n - 1:]
    rets = [math.log(seg[i] / seg[i - 1]) for i in range(1, len(seg)) if seg[i - 1] > 0]
    if len(rets) < 10:
        return None
    m = sum(rets) / len(rets)
    return math.sqrt(sum((r - m) ** 2 for r in rets) / len(rets))


def _qty_for_value(state, sym, value_units):
    s = state.symbols[sym]
    price = state.close(sym)
    if not price:
        return 0
    num = value_units * 10 ** (s["qty_scale"] + s["price_scale"])
    den = price * 10 ** state.hello["capital"]["quote_scale"]
    return num // den


def _sell_all(state, sym, orders):
    h = state.positions.get(sym)
    if h and h.qty > 0:
        orders.append({"side": "sell", "symbol": sym, "qty": h.qty,
                       "max_slippage_bps": MAX_SLIP})


def _hb_qty(sym):
    """Total heartbeat qty riding on sym across both sleeves."""
    return sum(s["qty"] for s in slots if s and s["sym"] == sym)


def on_hello(state):
    global SYMS, peak_equity
    SYMS = [s["symbol"] for s in state.hello["symbols"]]
    for sym in SYMS:
        closes[sym] = []
    peak_equity = state.equity


def on_batch(state, batch):
    global fills_seen, peak_equity, sit_out, last_core_check
    seq = state.seq
    for bar in batch["bars"]:
        sym = bar["symbol"]
        if sym in closes:
            closes[sym].append(int(bar["c"]))
    for f in batch.get("fills", []):
        if f.get("status") == "filled" and not str(f.get("client_id", "")).startswith("_"):
            fills_seen += 1
    if state.equity > peak_equity:
        peak_equity = state.equity

    orders = []

    # --- circuit breaker ---------------------------------------------------
    if sit_out <= 0 and peak_equity > 0 and state.equity < peak_equity * (1.0 - BREAKER_DD):
        sit_out = BREAKER_SIT
        core.clear()
        for i in range(len(slots)):
            slots[i] = None
    if sit_out > 0:
        sit_out -= 1
        for sym in SYMS:
            _sell_all(state, sym, orders)
        return orders

    # --- core exits: hard stop only -----------------------------------------
    for sym in list(core):
        h = state.positions.get(sym)
        c = state.close(sym)
        if h is None or h.qty <= 0:
            core.pop(sym, None)
            continue
        if c is not None and c < core[sym] * (1.0 - HARD_STOP_BPS / 10_000.0):
            # Sell only the core part: heartbeat qty on the same name stays.
            qty = h.qty - _hb_qty(sym)
            if qty > 0:
                orders.append({"side": "sell", "symbol": sym, "qty": qty,
                               "max_slippage_bps": MAX_SLIP})
            core.pop(sym, None)
            core_out_until[sym] = seq + BLACKOUT

    # --- core entries --------------------------------------------------------
    if not core and seq >= WARMUP and seq - last_core_check >= RECHECK:
        last_core_check = seq
        ranked = []
        for sym in SYMS:
            if seq < core_out_until.get(sym, -1):
                continue
            r = _ret(closes[sym], RET_L)
            if r is not None and r > RET_FLOOR_BPS:
                ranked.append((sym, r))
        ranked.sort(key=lambda x: -x[1])
        cash_avail = state.cash
        for sym, _r in ranked[:CORE_MAX]:
            room = state.weight_room(sym)
            spend = min(int(CORE_W * state.equity), room, cash_avail)
            if spend >= MIN_NOTIONAL:
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": int(spend),
                               "max_slippage_bps": MAX_SLIP})
                cash_avail -= int(spend)
                core[sym] = state.close(sym)

    # --- heartbeat sleeves ---------------------------------------------------
    if seq >= WARMUP:
        # Rank names by realized vol; sleeve i takes the i-th name.
        by_vol = []
        for sym in SYMS:
            v = _vol(closes[sym], VOL_L)
            if v is not None:
                by_vol.append((sym, v))
        by_vol.sort(key=lambda x: -x[1])
        names = [s for s, _v in by_vol]
        bars_left = WINDOW_BARS - seq
        cycles_needed = max(0, (TARGET_FILLS - fills_seen + 1) // 2)
        forced = bars_left < cycles_needed * PACE_SPAN
        for i in range(len(slots)):
            s = slots[i]
            if s is not None and state.positions.get(s["sym"]) is None:
                slots[i] = None  # it is gone (flattened at the end/breaker)
                s = None
            if s is None:
                if i >= len(names):
                    continue
                sym = names[i]
                if any(o and o["sym"] == sym for o in slots):
                    continue
                if seq < hb_cool_until.get(sym, -1):
                    continue
                hist = closes[sym]
                c = state.close(sym)
                if not c or len(hist) <= HB_HIGH_L:
                    continue
                hi = max(hist[-HB_HIGH_L - 1:-1])
                dip = (c / hi - 1.0) * 10_000.0 if hi > 0 else None
                trend = _ret(hist, 240)
                calm = trend is None or trend > HB_TREND_BPS
                if (dip is not None and dip <= -HB_DIP_BPS and calm) or forced:
                    spend = min(HB_NOTIONAL, state.cash, state.weight_room(sym))
                    if spend >= MIN_NOTIONAL:
                        qty = _qty_for_value(state, sym, spend)
                        orders.append({"side": "buy", "symbol": sym,
                                       "notional_quote_units": int(spend),
                                       "max_slippage_bps": MAX_SLIP})
                        slots[i] = {"sym": sym, "qty": qty, "entry_px": c, "since": seq}
            else:
                c = state.close(s["sym"])
                hold_limit = HB_MAX_HOLD if bars_left > 240 else 45
                if c and (c >= s["entry_px"] * (1.0 + HB_BOUNCE_BPS / 10_000.0)
                          or seq - s["since"] >= hold_limit):
                    h = state.positions.get(s["sym"])
                    qty = min(s["qty"], h.qty) if h else 0
                    if qty > 0 and (state.value(s["sym"], qty) >= MIN_NOTIONAL or qty == h.qty):
                        orders.append({"side": "sell", "symbol": s["sym"], "qty": qty,
                                       "max_slippage_bps": MAX_SLIP})
                    hb_cool_until[s["sym"]] = seq + HB_COOLDOWN
                    slots[i] = None

    return orders[:16]


if __name__ == "__main__":
    makefun_bars.run(on_batch, on_hello=on_hello)
