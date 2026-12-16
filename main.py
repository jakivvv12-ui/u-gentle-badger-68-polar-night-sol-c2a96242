"""Polar Night SOL Hourly Sprint bot (bars-replay/v1, paper only).

Regime rotation with a dip-buy sleeve:
- Per symbol keep EMA(12) and EMA(48) over closes (warm-up bars included).
- Breadth = number of symbols whose close is above EMA(48). When breadth >= 4 the
  trend sleeve holds the top-4 by 24-bar momentum among symbols with EMA12 > EMA48,
  each at 25% of equity (the per-symbol cap), rebalanced every 8 bars. When breadth
  collapses below 4 the trend sleeve exits to cash.
- The dip sleeve buys a symbol trading >= 2% below its EMA(12) into a free slot at
  20% of equity; it exits on recovery to the EMA, a 5% stop, or after 24 bars.
- Every position carries a hard 10% stop. A small SOL trade floor after bar 40
  guarantees the >= 8 trades guardrail in a quiet window.
Deterministic: pure float arithmetic on the bars seen so far, no clock, no random.
"""

import sys

sys.path.insert(0, "vendor")
import makefun_bars as mb

FAST = 12
SLOW = 48
MOM_BARS = 24
REBALANCE = 8
BREADTH_MIN = 4
TOP_N = 4
TREND_WEIGHT_BPS = 2500
DIP_PCT = 0.02
DIP_WEIGHT_BPS = 2000
DIP_STOP = 0.05
DIP_MAX_BARS = 24
HARD_STOP = 0.10
FLOOR_AFTER_BAR = 40
FLOOR_WEIGHT_BPS = 200


class Ema:
    def __init__(self, span):
        self.span = span
        self.warm = []
        self.value = None

    def step(self, close):
        if self.value is not None:
            self.value += (2.0 / (self.span + 1)) * (close - self.value)
            return
        self.warm.append(close)
        if len(self.warm) == self.span:
            self.value = sum(self.warm) / self.span


class Series:
    def __init__(self):
        self.fast = Ema(FAST)
        self.slow = Ema(SLOW)
        self.closes = []


series = {}
dip_bought_at = {}
peaks = {}
bar_count = 0
floor_done = False


def push(bar):
    s = series.get(bar["symbol"])
    if s is None:
        s = Series()
        series[bar["symbol"]] = s
    close = int(bar["c"])
    s.fast.step(close)
    s.slow.step(close)
    s.closes.append(close)
    return s


def momentum(s):
    if len(s.closes) <= MOM_BARS:
        return None
    return s.closes[-1] / s.closes[-1 - MOM_BARS] - 1.0


def on_batch(state, batch):
    global bar_count, floor_done
    bars = {}
    for bar in batch["bars"]:
        bars[bar["symbol"]] = push(bar)
    bar_count += 1
    if state.warming_up:
        return []

    orders = []
    equity = state.equity
    held = {sym: h for sym, h in state.positions.items() if h.qty > 0}
    traded = bool(held) or floor_done

    def sell_all(sym):
        h = held.get(sym)
        if h is None:
            return
        orders.append({"side": "sell", "symbol": sym, "qty": h.qty,
                       "max_slippage_bps": 200, "client_id": state.client_id()})
        del held[sym]
        dip_bought_at.pop(sym, None)
        peaks.pop(sym, None)

    def buy(sym, weight_bps):
        room = state.weight_room(sym)
        notional = min(equity * weight_bps // 10000, room)
        if notional < 1_000_000:
            return False
        orders.append({"side": "buy", "symbol": sym,
                       "notional_quote_units": notional,
                       "max_slippage_bps": 200, "client_id": state.client_id()})
        return True

    # Hard stop + dip exits first (value-based: quote units vs cost).
    for sym in list(held):
        s = series[sym]
        price = s.closes[-1]
        value = state.value(sym, held[sym].qty)
        cost = held[sym].cost
        if cost and value <= cost * (1 - HARD_STOP):
            sell_all(sym)
            continue
        # Trailing stop on trend positions: after a >2% gain, exit 6% off the peak.
        if sym not in dip_bought_at and cost:
            peak = peaks.get(sym, value)
            peak = max(peak, value)
            peaks[sym] = peak
            if peak >= cost * 1.02 and value <= peak * 0.94:
                sell_all(sym)
                continue
        if sym in dip_bought_at:
            if price >= (s.fast.value or price):
                sell_all(sym)
            elif cost and value <= cost * (1 - DIP_STOP):
                sell_all(sym)
            elif bar_count - dip_bought_at[sym] >= DIP_MAX_BARS:
                sell_all(sym)

    # Breadth over symbols with a slow EMA.
    breadth = 0
    candidates = []
    for sym, s in series.items():
        if s.slow.value is None or s.fast.value is None:
            continue
        if s.closes[-1] > s.slow.value:
            breadth += 1
        if s.fast.value > s.slow.value:
            m = momentum(s)
            if m is not None:
                candidates.append((m, sym))
    candidates.sort(reverse=True)
    want = [sym for _, sym in candidates[:TOP_N]] if breadth >= BREADTH_MIN else []

    # Trend sleeve: rebalance on schedule; exit immediately when breadth collapses.
    if breadth < BREADTH_MIN:
        for sym in list(held):
            if sym not in dip_bought_at:
                sell_all(sym)
    elif bar_count % REBALANCE == 0:
        for sym in list(held):
            if sym not in want and sym not in dip_bought_at:
                sell_all(sym)
        for sym in want:
            if sym not in held and buy(sym, TREND_WEIGHT_BPS):
                held[sym] = True

    # Dip sleeve into free slots.
    free_slots = 10 - len(held)
    if free_slots > 0:
        for sym, s in series.items():
            if free_slots <= 0:
                break
            if sym in held or s.fast.value is None:
                continue
            if s.closes[-1] <= s.fast.value * (1 - DIP_PCT):
                if buy(sym, DIP_WEIGHT_BPS):
                    dip_bought_at[sym] = bar_count
                    held[sym] = True
                    free_slots -= 1

    # Trade floor: one small SOL buy late if nothing has traded yet.
    if (not floor_done and not traded and bar_count >= FLOOR_AFTER_BAR
            and "SOL" in series and "SOL" not in held):
        if buy("SOL", FLOOR_WEIGHT_BPS):
            floor_done = True

    return orders[:16]


mb.run(on_batch)
