"""AngleForge chart-pattern + market-structure detection.

Definitions follow standard textbook rules (see RESEARCH.md):
- A pattern = shape + confirmation line (close through it) + measured move
  (pattern height projected from the breakout point).
- Market structure = swing sequence: HH/HL bullish, LH/LL bearish.
  BOS = body close beyond the swing in trend direction; a wick through
  that closes back inside is a liquidity sweep, not a break.
Rule-based only; the host agent model cross-checks the annotated frame.
Analysis only — never places trades, never guarantees profit.
"""
import math


def swing_points(candles, wing=2):
    """Fractal pivots. CAUSALITY: a pivot at bar i is only KNOWN at bar
    i+wing (it needs wing bars to its right). Consumers must timestamp
    any signal at the confirmation bar, never at the pivot bar — using
    the pivot bar in a backtest is lookahead bias (the joshyattridge
    smart-money-concepts failure mode; that code is not used here).
    Every pivot returned here satisfies i+wing <= len(candles)-1, i.e.
    it is already confirmed by the last candle supplied."""
    highs, lows = [], []
    for i in range(wing, len(candles) - wing):
        h, l = candles[i]["high"], candles[i]["low"]
        if all(h > candles[j]["high"] for j in range(i - wing, i + wing + 1) if j != i):
            highs.append((i, h))
        if all(l < candles[j]["low"] for j in range(i - wing, i + wing + 1) if j != i):
            lows.append((i, l))
    return highs, lows


def confirmed_swings(candles, wing=2):
    """Pivots with explicit confirmation index (pivot bar + wing).
    Truncation-invariant: confirmed_swings(candles[:k]) equals the
    subset of confirmed_swings(candles) with confirmed_at < k."""
    highs, lows = swing_points(candles, wing)
    return ([{"index": i, "price": p, "confirmed_at": i + wing}
             for i, p in highs],
            [{"index": i, "price": p, "confirmed_at": i + wing}
             for i, p in lows])


def _atr(candles, period=14):
    if len(candles) <= period:
        return None
    trs = []
    for i in range(1, len(candles)):
        pc = candles[i - 1]["close"]
        trs.append(max(candles[i]["high"] - candles[i]["low"],
                       abs(candles[i]["high"] - pc), abs(candles[i]["low"] - pc)))
    prev = sum(trs[:period]) / period
    for tr in trs[period:]:
        prev = (prev * (period - 1) + tr) / period
    return prev


def _line(points):
    """Least-squares line through (i, price) points -> (slope, intercept)."""
    n = len(points)
    mx = sum(p[0] for p in points) / n
    my = sum(p[1] for p in points) / n
    den = sum((p[0] - mx) ** 2 for p in points)
    slope = sum((p[0] - mx) * (p[1] - my) for p in points) / den if den else 0.0
    return slope, my - slope * mx


def market_structure(candles, wing=2):
    """HH/HL vs LH/LL sequence, BOS/CHoCH, liquidity sweep on last candle."""
    highs, lows = swing_points(candles, wing)
    labels = []
    for k in range(1, len(highs)):
        labels.append(("HH" if highs[k][1] > highs[k - 1][1] else "LH",
                       highs[k][0], highs[k][1]))
    for k in range(1, len(lows)):
        labels.append(("HL" if lows[k][1] > lows[k - 1][1] else "LL",
                       lows[k][0], lows[k][1]))
    labels.sort(key=lambda x: x[1])
    recent = [x[0] for x in labels[-6:]]
    bull = sum(1 for x in recent if x in ("HH", "HL"))
    bear = sum(1 for x in recent if x in ("LH", "LL"))
    trend = "bullish" if bull > bear else "bearish" if bear > bull else "sideways"
    last = candles[-1]
    events = []
    if highs and lows:
        last_high, last_low = highs[-1][1], lows[-1][1]
        if last["close"] > last_high:
            events.append("BOS_up" if trend == "bullish" else "CHoCH_up")
        if last["close"] < last_low:
            events.append("BOS_down" if trend == "bearish" else "CHoCH_down")
        if last["high"] > last_high and last["close"] < last_high:
            events.append("liquidity_sweep_high")
        if last["low"] < last_low and last["close"] > last_low:
            events.append("liquidity_sweep_low")
    return {"trend": trend, "labels": labels[-8:], "events": events,
            "last_swing_high": highs[-1] if highs else None,
            "last_swing_low": lows[-1] if lows else None}


def _vol_ratio(candles):
    if len(candles) < 21:
        return None
    avg = sum(c["volume"] for c in candles[-21:-1]) / 20
    return round(candles[-1]["volume"] / avg, 2) if avg else None


def _plan(name, direction, status, entry, invalidation, target, points, extra=None):
    risk = abs(entry - invalidation)
    reward = abs(target - entry)
    out = {"pattern": name, "direction": "LONG" if direction > 0 else "SHORT",
           "status": status, "entry": entry, "invalidation": invalidation,
           "target_measured_move": target,
           "risk_reward": round(reward / risk, 2) if risk else None,
           "points": points}
    if extra:
        out.update(extra)
    return out


def detect_triangles_wedges(candles, lookback=60):
    """Fit lines to swing highs/lows; classify by slope signs + convergence."""
    atr = _atr(candles)
    if not atr or len(candles) < lookback:
        return []
    window = candles[-lookback:]
    highs, lows = swing_points(window, wing=2)
    if len(highs) < 4 or len(lows) < 4:
        return []
    hs, hi_ = _line(highs[-4:])
    ls, li_ = _line(lows[-4:])
    # slope in ATR per candle: flat < 0.02, clear slope > 0.05
    h_slope, l_slope = hs / atr, ls / atr
    start_i = min(highs[-4][0], lows[-4][0])
    end_i = lookback - 1
    width_start = (hs * start_i + hi_) - (ls * start_i + li_)
    width_end = (hs * end_i + hi_) - (ls * end_i + li_)
    if width_start <= 0 or width_end >= width_start * 0.85 or width_end <= 0:
        return []  # not converging
    flat_h, flat_l = abs(h_slope) < 0.02, abs(l_slope) < 0.02
    if flat_h and l_slope > 0.03:
        name, direction = "ascending_triangle", 1
    elif flat_l and h_slope < -0.03:
        name, direction = "descending_triangle", -1
    elif h_slope < -0.03 and l_slope > 0.03:
        name, direction = "symmetrical_triangle", 0
    elif h_slope > 0.03 and l_slope > h_slope + 0.02:
        name, direction = "rising_wedge", -1
    elif h_slope < -0.03 and l_slope < h_slope - 0.02:
        name, direction = "falling_wedge", 1
    else:
        return []
    base = len(candles) - lookback
    upper_now = hs * end_i + hi_
    lower_now = ls * end_i + li_
    price = candles[-1]["close"]
    height = width_start
    if direction == 0:
        direction = 1 if price > upper_now else -1 if price < lower_now else 0
        if direction == 0:
            return [_plan(name, 1, "forming", upper_now, lower_now,
                          upper_now + height,
                          [(base + i, p) for i, p in highs[-4:] + lows[-4:]],
                          {"note": "bilateral: wait for close outside either line",
                           "upper_line": upper_now, "lower_line": lower_now})]
    entry = upper_now if direction > 0 else lower_now
    invalidation = lower_now if direction > 0 else upper_now
    confirmed = price > upper_now if direction > 0 else price < lower_now
    return [_plan(name, direction, "confirmed" if confirmed else "forming",
                  entry, invalidation, entry + direction * height,
                  [(base + i, p) for i, p in highs[-4:] + lows[-4:]],
                  {"upper_line": upper_now, "lower_line": lower_now,
                   "height": height, "volume_ratio": _vol_ratio(candles)})]


def detect_double(candles, lookback=80):
    atr = _atr(candles)
    if not atr:
        return []
    window = candles[-lookback:]
    base = len(candles) - lookback
    highs, lows = swing_points(window, wing=3)
    out = []
    # double top: two highs within 1.5%, neckline = low between
    if len(highs) >= 2:
        (i1, p1), (i2, p2) = highs[-2], highs[-1]
        if i2 - i1 >= 8 and abs(p1 - p2) / p1 <= 0.015:
            neck = min(c["low"] for c in window[i1:i2 + 1])
            height = max(p1, p2) - neck
            if height > 1.0 * atr:
                confirmed = candles[-1]["close"] < neck
                out.append(_plan("double_top", -1,
                                 "confirmed" if confirmed else "forming",
                                 neck, max(p1, p2) + 0.2 * atr, neck - height,
                                 [(base + i1, p1), (base + i2, p2)],
                                 {"neckline": neck, "height": height}))
    if len(lows) >= 2:
        (i1, p1), (i2, p2) = lows[-2], lows[-1]
        if i2 - i1 >= 8 and abs(p1 - p2) / p1 <= 0.015:
            neck = max(c["high"] for c in window[i1:i2 + 1])
            height = neck - min(p1, p2)
            if height > 1.0 * atr:
                confirmed = candles[-1]["close"] > neck
                out.append(_plan("double_bottom", 1,
                                 "confirmed" if confirmed else "forming",
                                 neck, min(p1, p2) - 0.2 * atr, neck + height,
                                 [(base + i1, p1), (base + i2, p2)],
                                 {"neckline": neck, "height": height}))
    return out


def detect_head_shoulders(candles, lookback=100):
    atr = _atr(candles)
    if not atr:
        return []
    window = candles[-lookback:]
    base = len(candles) - lookback
    highs, lows = swing_points(window, wing=3)
    out = []
    if len(highs) >= 3:
        (i1, p1), (i2, p2), (i3, p3) = highs[-3], highs[-2], highs[-1]
        if p2 > p1 and p2 > p3 and abs(p1 - p3) / p1 <= 0.03 and i3 - i1 >= 15:
            neck = min(min(c["low"] for c in window[i1:i2 + 1]),
                       min(c["low"] for c in window[i2:i3 + 1]))
            height = p2 - neck
            if height > 1.5 * atr:
                confirmed = candles[-1]["close"] < neck
                out.append(_plan("head_and_shoulders", -1,
                                 "confirmed" if confirmed else "forming",
                                 neck, p3 + 0.2 * atr, neck - height,
                                 [(base + i1, p1), (base + i2, p2), (base + i3, p3)],
                                 {"neckline": neck, "height": height}))
    if len(lows) >= 3:
        (i1, p1), (i2, p2), (i3, p3) = lows[-3], lows[-2], lows[-1]
        if p2 < p1 and p2 < p3 and abs(p1 - p3) / p1 <= 0.03 and i3 - i1 >= 15:
            neck = max(max(c["high"] for c in window[i1:i2 + 1]),
                       max(c["high"] for c in window[i2:i3 + 1]))
            height = neck - p2
            if height > 1.5 * atr:
                confirmed = candles[-1]["close"] > neck
                out.append(_plan("inverse_head_and_shoulders", 1,
                                 "confirmed" if confirmed else "forming",
                                 neck, p3 - 0.2 * atr, neck + height,
                                 [(base + i1, p1), (base + i2, p2), (base + i3, p3)],
                                 {"neckline": neck, "height": height}))
    return out


def detect_flag(candles):
    """Flagpole >= 3 ATR in <=10 candles, then 5-20 candle narrow pause."""
    atr = _atr(candles)
    if not atr or len(candles) < 40:
        return []
    out = []
    for pause in range(5, 21):
        flag = candles[-pause:]
        pole = candles[-pause - 10:-pause]
        if len(pole) < 10:
            continue
        move = pole[-1]["close"] - pole[0]["open"]
        if abs(move) < 3 * atr:
            continue
        direction = 1 if move > 0 else -1
        flag_range = max(c["high"] for c in flag) - min(c["low"] for c in flag)
        if flag_range > 0.45 * abs(move):
            continue
        # flag must drift against / sideways vs pole, not continue it
        drift = (flag[-1]["close"] - flag[0]["close"]) * direction
        if drift > 0.3 * abs(move):
            continue
        edge = max(c["high"] for c in flag) if direction > 0 else min(c["low"] for c in flag)
        opposite = min(c["low"] for c in flag) if direction > 0 else max(c["high"] for c in flag)
        price = candles[-1]["close"]
        confirmed = price > edge if direction > 0 else price < edge
        base = len(candles) - pause - 10
        out.append(_plan("bull_flag" if direction > 0 else "bear_flag", direction,
                         "confirmed" if confirmed else "forming",
                         edge, opposite, edge + direction * abs(move),
                         [(base, pole[0]["open"]), (base + 10, pole[-1]["close"])],
                         {"pole_height": abs(move), "pause_candles": pause,
                          "volume_ratio": _vol_ratio(candles)}))
        break
    return out


def detect_sr_flip(candles, lookback=80):
    """Broken resistance retested as support (or mirror), with volume."""
    atr = _atr(candles)
    if not atr or len(candles) < lookback:
        return []
    window = candles[-lookback:]
    highs, lows = swing_points(window[:-10], wing=3)
    price = candles[-1]["close"]
    out = []
    if highs:
        level = max(p for _, p in highs)
        broke = any(c["close"] > level for c in window[-10:-2])
        retest = abs(price - level) <= 0.5 * atr and price >= level - 0.2 * atr
        if broke and retest:
            out.append(_plan("support_resistance_flip", 1, "confirmed",
                             price, level - 0.8 * atr, price + 2.0 * atr,
                             [(len(candles) - lookback, level)],
                             {"level": level, "volume_ratio": _vol_ratio(candles)}))
    if lows:
        level = min(p for _, p in lows)
        broke = any(c["close"] < level for c in window[-10:-2])
        retest = abs(price - level) <= 0.5 * atr and price <= level + 0.2 * atr
        if broke and retest:
            out.append(_plan("support_resistance_flip", -1, "confirmed",
                             price, level + 0.8 * atr, price - 2.0 * atr,
                             [(len(candles) - lookback, level)],
                             {"level": level, "volume_ratio": _vol_ratio(candles)}))
    return out


# Detector registry (architecture idea only, own code — no GPL/AGPL copy).
# Status lifecycle: "forming" -> "confirmed" on a close through the
# confirmation line; signal timestamp is always the confirmation candle.
DETECTORS = {}


def _register(name):
    def deco(fn):
        DETECTORS[name] = fn
        return fn
    return deco


_register("triangles_wedges")(detect_triangles_wedges)
_register("double")(detect_double)
_register("head_shoulders")(detect_head_shoulders)
_register("flag")(detect_flag)
_register("sr_flip")(detect_sr_flip)


def detect_all(candles):
    structure = market_structure(candles)
    found = []
    for fn in DETECTORS.values():
        found += fn(candles)
    for p in found:
        agree = ((p["direction"] == "LONG" and structure["trend"] == "bullish") or
                 (p["direction"] == "SHORT" and structure["trend"] == "bearish"))
        p["structure_agrees"] = agree
        p["volume_ratio"] = p.get("volume_ratio", _vol_ratio(candles))
        # Research 17 Dec 2026: chart patterns/ICT have no peer-reviewed
        # net-of-cost edge. Detection/confluence only — never a core
        # signal until forward paper record proves otherwise.
        p["core_signal"] = False
        p["as_of_index"] = len(candles) - 1
    return {"structure": structure, "patterns": found,
            "atr": _atr(candles), "price": candles[-1]["close"] if candles else None,
            "as_of_index": len(candles) - 1 if candles else None,
            "causal": True}


def annotate_svg(candles, detection, symbol, timeframe, path, width=1100, height=620):
    """Draw candles + pattern lines/labels so a human/agent can SEE it."""
    view = candles[-110:]
    base = len(candles) - len(view)
    lo = min(c["low"] for c in view)
    hi = max(c["high"] for c in view)
    pad = (hi - lo) * 0.08 or 1
    lo, hi = lo - pad, hi + pad
    left, right, top, bottom = 70, width - 160, 60, height - 60

    def x(i):
        return left + (i - base) / max(1, len(view) - 1) * (right - left)

    def y(p):
        return top + (hi - p) / (hi - lo) * (bottom - top)

    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
             f'viewBox="0 0 {width} {height}">',
             f'<rect width="{width}" height="{height}" fill="#0a0c18"/>',
             f'<text x="70" y="38" font-family="Verdana" font-size="24" fill="#fff">'
             f'{symbol} {timeframe} — AngleForge pattern view</text>']
    step = (right - left) / max(1, len(view))
    for idx, c in enumerate(view):
        cx = x(base + idx)
        color = "#28c878" if c["close"] >= c["open"] else "#ff5a5a"
        parts.append(f'<line x1="{cx:.1f}" y1="{y(c["high"]):.1f}" x2="{cx:.1f}" '
                     f'y2="{y(c["low"]):.1f}" stroke="{color}" stroke-width="1"/>')
        y1, y2 = y(max(c["open"], c["close"])), y(min(c["open"], c["close"]))
        parts.append(f'<rect x="{cx - step * 0.32:.1f}" y="{y1:.1f}" '
                     f'width="{step * 0.64:.1f}" height="{max(1.5, y2 - y1):.1f}" fill="{color}"/>')
    colors = ["#ffbe00", "#00beff", "#ff78c8", "#8aff5a", "#ffa050"]
    for n, p in enumerate(detection["patterns"]):
        color = colors[n % len(colors)]
        pts = [(x(i), y(v)) for i, v in p["points"] if base <= i < base + len(view)]
        if len(pts) >= 2:
            joined = " ".join(f"{a:.1f},{b:.1f}" for a, b in pts)
            parts.append(f'<polyline points="{joined}" fill="none" stroke="{color}" '
                         f'stroke-width="2.5" stroke-dasharray="7 4"/>')
        for label, value in (("entry", p["entry"]), ("stop", p["invalidation"]),
                             ("target", p["target_measured_move"])):
            if lo <= value <= hi:
                parts.append(f'<line x1="{left}" y1="{y(value):.1f}" x2="{right}" '
                             f'y2="{y(value):.1f}" stroke="{color}" stroke-width="1" '
                             f'stroke-dasharray="3 5" opacity="0.7"/>')
                parts.append(f'<text x="{right + 8}" y="{y(value) + 4:.1f}" '
                             f'font-family="Verdana" font-size="13" fill="{color}">'
                             f'{label} {value:.6g}</text>')
        parts.append(f'<text x="70" y="{height - 34 + n * 0}" font-family="Verdana" '
                     f'font-size="16" fill="{color}">{p["pattern"]} {p["direction"]} '
                     f'({p["status"]}) R:R {p["risk_reward"]}</text>')
    st = detection["structure"]
    parts.append(f'<text x="70" y="{height - 12}" font-family="Verdana" font-size="15" '
                 f'fill="#cddcff">Structure: {st["trend"]} | events: '
                 f'{", ".join(st["events"]) or "none"} | rule-based detection — '
                 f'agent vision cross-check required before any signal</text>')
    parts.append("</svg>")
    with open(path, "w") as fh:
        fh.write("\n".join(parts))
    return path
