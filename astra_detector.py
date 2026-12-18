"""Astra Part 1+2 detector — reconstruction note (17 Dec 2026).

The browser handoff summary reached this workspace without the verbatim
code text, so this module implements the described Part 1 (candles, ATR,
pivots, structure BOS/CHoCH, btc_regime) and Part 2 (triangles/wedges,
flags, double top/bottom, head & shoulders, liquidity sweeps,
breakout+retest with volume) from the handoff spec. Replace with the
verbatim Astra source when it is pasted in; the test/comparison harness
in scripts/astra_compare.py works against either.

Causality rules (the bugs this module is checked for):
- Pivots are only known `wing` bars after they print: every pivot and
  pattern carries confirmed_at = the bar where it became knowable.
- Breakouts use closed candles only; callers must drop the forming bar.
- Candle is a frozen dataclass; detectors never mutate inputs and never
  assign labels onto candles.
Analysis only — never places trades, never guarantees profit.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Candle:
    open_time: int
    open: float
    high: float
    low: float
    close: float
    volume: float


def to_candles(rows):
    return [Candle(int(r["open_time"]), float(r["open"]), float(r["high"]),
                   float(r["low"]), float(r["close"]), float(r["volume"]))
            for r in rows]


def atr(candles, period=14):
    if len(candles) <= period:
        return None
    trs = []
    for i in range(1, len(candles)):
        pc = candles[i - 1].close
        trs.append(max(candles[i].high - candles[i].low,
                       abs(candles[i].high - pc), abs(candles[i].low - pc)))
    return sum(trs[-period:]) / period


def pivots(candles, wing=2):
    """Fractal pivots with confirmation index (no lookahead)."""
    highs, lows = [], []
    for i in range(wing, len(candles) - wing):
        h, l = candles[i].high, candles[i].low
        if all(h > candles[j].high for j in range(i - wing, i + wing + 1) if j != i):
            highs.append({"index": i, "price": h, "confirmed_at": i + wing})
        if all(l < candles[j].low for j in range(i - wing, i + wing + 1) if j != i):
            lows.append({"index": i, "price": l, "confirmed_at": i + wing})
    return highs, lows


def structure(candles, wing=2):
    """HH/HL vs LH/LL trend, last BOS and CHoCH on body closes."""
    highs, lows = pivots(candles, wing)
    trend = "range"
    if len(highs) >= 2 and len(lows) >= 2:
        hh = highs[-1]["price"] > highs[-2]["price"]
        hl = lows[-1]["price"] > lows[-2]["price"]
        lh = highs[-1]["price"] < highs[-2]["price"]
        ll = lows[-1]["price"] < lows[-2]["price"]
        trend = "bullish" if hh and hl else "bearish" if lh and ll else "range"
    bos = choch = None
    last_close = candles[-1].close if candles else None
    if highs and last_close is not None and last_close > highs[-1]["price"]:
        bos = {"direction": "up", "level": highs[-1]["price"],
               "confirmed_at": len(candles) - 1}
        if trend == "bearish":
            choch = dict(bos)
    if lows and last_close is not None and last_close < lows[-1]["price"]:
        bos = {"direction": "down", "level": lows[-1]["price"],
               "confirmed_at": len(candles) - 1}
        if trend == "bullish":
            choch = dict(bos)
    return {"trend": trend, "bos": bos, "choch": choch,
            "last_high": highs[-1] if highs else None,
            "last_low": lows[-1] if lows else None}


def btc_regime(daily_candles, ma_period=100):
    """Regime gate: BTC daily close vs its 100-day average."""
    if len(daily_candles) < ma_period:
        return {"regime": "unknown", "close": None, "ma100": None,
                "distance_pct": None}
    closes = [c.close for c in daily_candles]
    ma = sum(closes[-ma_period:]) / ma_period
    close = closes[-1]
    return {"regime": "above_ma100" if close > ma else "below_ma100",
            "close": close, "ma100": ma,
            "distance_pct": (close / ma - 1) * 100}


def _slope(points):
    if len(points) < 2:
        return 0.0
    (x1, y1), (x2, y2) = points[0], points[-1]
    return (y2 - y1) / max(1, x2 - x1)


def _det(name, direction, status, entry, invalidation, target, confirmed_at):
    return {"name": name, "direction": direction, "status": status,
            "entry": entry, "invalidation": invalidation,
            "target": target, "confirmed_at": confirmed_at,
            "core_signal": False}


def detect_triangles_wedges(candles, lookback=60):
    out = []
    seg = candles[-lookback:]
    highs, lows = pivots(seg)
    if len(highs) < 2 or len(lows) < 2:
        return out
    a = atr(seg) or 1.0
    hs = _slope([(p["index"], p["price"]) for p in highs[-3:]])
    ls = _slope([(p["index"], p["price"]) for p in lows[-3:]])
    flat = 0.02 * a
    height = max(p["price"] for p in highs) - min(p["price"] for p in lows)
    last = seg[-1].close
    conf = len(candles) - 1
    if abs(hs) <= flat and ls > flat:
        out.append(_det("ascending_triangle", "LONG", "forming",
                        highs[-1]["price"], lows[-1]["price"],
                        highs[-1]["price"] + height, conf))
    elif abs(ls) <= flat and hs < -flat:
        out.append(_det("descending_triangle", "SHORT", "forming",
                        lows[-1]["price"], highs[-1]["price"],
                        lows[-1]["price"] - height, conf))
    elif hs < -flat and ls > flat:
        out.append(_det("symmetrical_triangle", "LONG" if last > seg[len(seg)//2].close else "SHORT",
                        "forming", highs[-1]["price"], lows[-1]["price"],
                        highs[-1]["price"] + height, conf))
    elif hs > flat and ls > flat and hs < ls:
        out.append(_det("rising_wedge", "SHORT", "forming",
                        lows[-1]["price"], highs[-1]["price"],
                        lows[-1]["price"] - height, conf))
    elif hs < -flat and ls < -flat and ls > hs:
        out.append(_det("falling_wedge", "LONG", "forming",
                        highs[-1]["price"], lows[-1]["price"],
                        highs[-1]["price"] + height, conf))
    return out


def detect_double(candles, lookback=80):
    out = []
    seg = candles[-lookback:]
    highs, lows = pivots(seg)
    a = atr(seg)
    if not a:
        return out
    tol = 0.5 * a
    conf = len(candles) - 1
    if len(highs) >= 2:
        h1, h2 = highs[-2], highs[-1]
        between = [p for p in lows if h1["index"] < p["index"] < h2["index"]]
        if abs(h1["price"] - h2["price"]) <= tol and between:
            neck = min(p["price"] for p in between)
            out.append(_det("double_top", "SHORT",
                            "confirmed" if seg[-1].close < neck else "forming",
                            neck, max(h1["price"], h2["price"]),
                            neck - (max(h1["price"], h2["price"]) - neck), conf))
    if len(lows) >= 2:
        l1, l2 = lows[-2], lows[-1]
        between = [p for p in highs if l1["index"] < p["index"] < l2["index"]]
        if abs(l1["price"] - l2["price"]) <= tol and between:
            neck = max(p["price"] for p in between)
            out.append(_det("double_bottom", "LONG",
                            "confirmed" if seg[-1].close > neck else "forming",
                            neck, min(l1["price"], l2["price"]),
                            neck + (neck - min(l1["price"], l2["price"])), conf))
    return out


def detect_head_shoulders(candles, lookback=100):
    out = []
    seg = candles[-lookback:]
    highs, lows = pivots(seg)
    a = atr(seg)
    if not a:
        return out
    conf = len(candles) - 1
    if len(highs) >= 3:
        ls_, head, rs = highs[-3], highs[-2], highs[-1]
        if head["price"] > ls_["price"] + 0.5 * a and head["price"] > rs["price"] + 0.5 * a \
                and abs(ls_["price"] - rs["price"]) <= a:
            neck = min((p["price"] for p in lows
                        if ls_["index"] < p["index"] < rs["index"]), default=None)
            if neck:
                out.append(_det("head_and_shoulders", "SHORT",
                                "confirmed" if seg[-1].close < neck else "forming",
                                neck, head["price"], neck - (head["price"] - neck), conf))
    if len(lows) >= 3:
        ls_, head, rs = lows[-3], lows[-2], lows[-1]
        if head["price"] < ls_["price"] - 0.5 * a and head["price"] < rs["price"] - 0.5 * a \
                and abs(ls_["price"] - rs["price"]) <= a:
            neck = max((p["price"] for p in highs
                        if ls_["index"] < p["index"] < rs["index"]), default=None)
            if neck:
                out.append(_det("inverse_head_and_shoulders", "LONG",
                                "confirmed" if seg[-1].close > neck else "forming",
                                neck, head["price"], neck + (neck - head["price"]), conf))
    return out


def detect_flag(candles):
    out = []
    if len(candles) < 30:
        return out
    a = atr(candles)
    if not a:
        return out
    pole = candles[-20:-8]
    flag = candles[-8:]
    move = pole[-1].close - pole[0].close
    conf = len(candles) - 1
    if move > 3 * a and flag[-1].close < max(c.high for c in flag) \
            and min(c.low for c in flag) > pole[-1].close - 1.5 * a:
        out.append(_det("bull_flag", "LONG", "forming",
                        max(c.high for c in flag), min(c.low for c in flag),
                        max(c.high for c in flag) + move, conf))
    if move < -3 * a and max(c.high for c in flag) < pole[-1].close + 1.5 * a:
        out.append(_det("bear_flag", "SHORT", "forming",
                        min(c.low for c in flag), max(c.high for c in flag),
                        min(c.low for c in flag) + move, conf))
    return out


def detect_liquidity_sweep(candles, lookback=40):
    """Wick beyond a prior swing that closes back inside = sweep."""
    out = []
    if len(candles) < lookback:
        return out
    prior, last = candles[-lookback:-1], candles[-1]
    hi = max(c.high for c in prior)
    lo = min(c.low for c in prior)
    conf = len(candles) - 1
    if last.high > hi and last.close < hi:
        out.append(_det("liquidity_sweep_high", "SHORT", "confirmed",
                        last.close, last.high, lo, conf))
    if last.low < lo and last.close > lo:
        out.append(_det("liquidity_sweep_low", "LONG", "confirmed",
                        last.close, last.low, hi, conf))
    return out


def detect_breakout_retest(candles, lookback=40, vol_mult=1.5):
    """Close beyond prior range on >=vol_mult volume, then retest holds."""
    out = []
    if len(candles) < lookback + 5:
        return out
    base = candles[-lookback - 5:-5]
    hi = max(c.high for c in base)
    lo = min(c.low for c in base)
    avg_vol = sum(c.volume for c in base) / len(base)
    conf = len(candles) - 1
    for i, c in enumerate(candles[-5:]):
        if c.close > hi and c.volume >= vol_mult * avg_vol:
            after = candles[-5 + i + 1:]
            if after and min(x.low for x in after) >= hi * 0.998 \
                    and candles[-1].close > hi:
                out.append(_det("breakout_retest_long", "LONG", "confirmed",
                                hi, lo, hi + (hi - lo), conf))
            break
        if c.close < lo and c.volume >= vol_mult * avg_vol:
            after = candles[-5 + i + 1:]
            if after and max(x.high for x in after) <= lo * 1.002 \
                    and candles[-1].close < lo:
                out.append(_det("breakout_retest_short", "SHORT", "confirmed",
                                lo, hi, lo - (hi - lo), conf))
            break
    return out


def detect_all(candles):
    """candles: list[Candle], closed bars only (drop the forming bar)."""
    out = []
    for fn in (detect_triangles_wedges, detect_double,
               detect_head_shoulders, detect_flag,
               detect_liquidity_sweep, detect_breakout_retest):
        out.extend(fn(candles))
    return out
