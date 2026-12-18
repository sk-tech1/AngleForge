#!/usr/bin/env python3
"""AngleForge — live market-angle analysis for AI agents (MCP, stdio).

Zero dependencies. Analysis only: this tool never places trades.
"""
import hashlib
import json
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

VERSION = "1.0.0"
DEFAULT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT"]
BINANCE_HOSTS = ["https://data-api.binance.vision", "https://api.binance.com"]
INTERVAL_MINUTES = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30,
                    "1h": 60, "2h": 120, "4h": 240, "6h": 360, "12h": 720, "1d": 1440}
HIGHER = {"1m": "15m", "3m": "15m", "5m": "15m", "15m": "1h", "30m": "4h",
          "1h": "4h", "2h": "1d", "4h": "1d", "6h": "1d", "12h": "1d", "1d": "1d"}


def home_dir():
    return Path(os.environ.get("ANGLEFORGE_HOME", Path.home() / ".angleforge"))


# ------------------------------------------------------- reliability helpers
def atomic_write_text(path, text):
    """Write via temp file + rename so a crash/power cut mid-write can
    never leave a half-written record file behind."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    tmp.write_text(text)
    with tmp.open("r+b") as fh:
        os.fsync(fh.fileno())
    tmp.replace(path)


class _FileLock:
    """Best-effort inter-process lock (cron scan vs dashboard vs agent).
    Falls back to no-op where fcntl is unavailable (Windows)."""

    def __init__(self, path):
        self.lock_path = Path(str(path) + ".lock")
        self.fh = None

    def __enter__(self):
        try:
            import fcntl
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            self.fh = self.lock_path.open("a+")
            fcntl.flock(self.fh, fcntl.LOCK_EX)
        except Exception:
            self.fh = None
        return self

    def __exit__(self, *exc):
        if self.fh is not None:
            try:
                import fcntl
                fcntl.flock(self.fh, fcntl.LOCK_UN)
            except Exception:
                pass
            self.fh.close()
            self.fh = None
        return False


def load_jsonl(path):
    """Returns (rows, corrupt_lines). One bad line (crash mid-append,
    manual edit) must never kill the whole journal/scan — corrupt lines
    are preserved verbatim on rewrite, never silently dropped."""
    path = Path(path)
    if not path.exists():
        return [], []
    rows, corrupt = [], []
    for line in path.read_text(errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("not an object")
            rows.append(row)
        except Exception:
            corrupt.append(line)
    return rows, corrupt


def save_jsonl(path, rows, corrupt=()):
    lines = [json.dumps(r) for r in rows] + list(corrupt)
    atomic_write_text(path, "\n".join(lines) + ("\n" if lines else ""))


# ---------------------------------------------------------------- data
def normalize_symbol(symbol):
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("Symbol is required, for example BTCUSDT")
    cleaned = symbol.upper().replace("/", "").replace("-", "").replace("_", "").strip()
    if not re.fullmatch(r"[A-Z0-9]{5,20}", cleaned):
        raise ValueError(f"Invalid symbol {symbol!r}. Use a Binance spot symbol such as BTCUSDT")
    return cleaned


def _parse_candles(raw, symbol, interval):
    """Validate exchange rows; drop a few bad ones, refuse a bad feed."""
    if isinstance(raw, dict):
        raise ValueError(raw.get("msg") or str(raw))
    if not isinstance(raw, list):
        raise ValueError("unexpected response shape from exchange")
    candles, bad = [], 0
    for r in raw:
        try:
            c = {"open_time": int(r[0]), "open": float(r[1]), "high": float(r[2]),
                 "low": float(r[3]), "close": float(r[4]), "volume": float(r[5]),
                 "close_time": int(r[6])}
            vals = (c["open"], c["high"], c["low"], c["close"], c["volume"])
            if (not all(math.isfinite(v) for v in vals)
                    or min(c["open"], c["high"], c["low"], c["close"]) <= 0
                    or c["volume"] < 0
                    or c["high"] < max(c["open"], c["close"])
                    or c["low"] > min(c["open"], c["close"])):
                raise ValueError("implausible OHLC")
            candles.append(c)
        except Exception:
            bad += 1
    if bad and bad > max(2, len(raw) // 10):
        raise ValueError(f"{bad}/{len(raw)} malformed candles for {symbol} "
                         f"{interval} — feed looks broken, refusing to analyse")
    by_time = {c["open_time"]: c for c in candles}
    return [by_time[t] for t in sorted(by_time)]


def fetch_klines(symbol="BTCUSDT", interval="15m", limit=200, end_time=None, min_candles=60):
    symbol = normalize_symbol(symbol)
    if interval not in INTERVAL_MINUTES:
        raise ValueError(f"Unsupported timeframe {interval!r}. Use one of {sorted(INTERVAL_MINUTES)}")
    if not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise ValueError("limit must be an integer between 1 and 1000")
    params = {"symbol": symbol, "interval": interval, "limit": limit}
    if end_time is not None:
        params["endTime"] = int(end_time)
    query = urllib.parse.urlencode(params)
    errors = []
    for host in BINANCE_HOSTS:
        for attempt in range(3):  # transient timeout/5xx: retry with backoff
            try:
                req = urllib.request.Request(f"{host}/api/v3/klines?{query}",
                                             headers={"User-Agent": "AngleForge/1.0"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    raw = json.loads(resp.read().decode())
                candles = _parse_candles(raw, symbol, interval)
                if len(candles) < min_candles:
                    raise ValueError(
                        f"Only {len(candles)} candles returned for {symbol} {interval}; "
                        "the symbol may be invalid or too new")
                return candles
            except urllib.error.HTTPError as exc:
                detail = f"HTTP {exc.code}"
                try:
                    payload = json.loads(exc.read().decode())
                    detail = payload.get("msg") or detail
                except Exception:
                    pass
                if exc.code == 429:
                    wait = exc.headers.get("Retry-After") if exc.headers else None
                    raise RuntimeError(
                        f"Exchange rate limit hit for {symbol} {interval}. "
                        f"Wait {wait or 'a minute'}s and retry — hammering "
                        "the API will extend the limit. No analysis was made "
                        "on missing data.")
                if "Invalid symbol" in detail:
                    raise RuntimeError(f"Live data fetch failed for {symbol} "
                                       f"{interval}: {detail}. Check the symbol "
                                       "spelling, e.g. BTCUSDT.")
                errors.append(f"{host}: {detail}")
                if exc.code < 500:
                    break  # client error will not fix itself by retrying
            except (urllib.error.URLError, TimeoutError, ConnectionError,
                    json.JSONDecodeError) as exc:
                errors.append(f"{host}: network {exc}")
            except ValueError as exc:
                # Definitive answer from the exchange (bad symbol, too few
                # candles, malformed feed): other host will say the same.
                raise RuntimeError(f"Live data fetch failed for {symbol} "
                                   f"{interval}: {exc}")
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(
        f"Live data fetch failed for {symbol} {interval}: " + "; ".join(errors)
        + ". Check your internet connection and retry; no analysis was "
          "made on missing data.")


def fetch_history(symbol="BTCUSDT", interval="15m", total=1000):
    """Fetch up to several thousand candles by paging backwards. Fixed, no keys."""
    if not isinstance(total, int) or not 120 <= total <= 5000:
        raise ValueError("total candles must be an integer between 120 and 5000")
    batches, end_time = [], None
    while sum(len(b) for b in batches) < total:
        try:
            batch = fetch_klines(symbol, interval, min(1000, total),
                                 end_time=end_time, min_candles=1)
        except RuntimeError:
            if batches:
                break  # reached the start of this symbol's history
            raise
        if not batch:
            break
        batches.append(batch)
        oldest = batch[0]["open_time"]
        if end_time is not None and oldest >= end_time:
            break
        end_time = oldest - 1
        if len(batch) < 10:
            break
    by_time = {c["open_time"]: c for batch in batches for c in batch}
    candles = [by_time[t] for t in sorted(by_time)]
    return candles[-total:]

# ---------------------------------------------------------------- indicators
def ema(values, period):
    if len(values) < period:
        return None
    k = 2 / (period + 1)
    out = sum(values[:period]) / period
    for v in values[period:]:
        out = v * k + out * (1 - k)
    return out


def rsi(closes, period=14):
    if len(closes) <= period:
        return None
    gains, losses = [], []
    for a, b in zip(closes, closes[1:]):
        d = b - a
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for g, l in zip(gains[period:], losses[period:]):
        avg_gain = (avg_gain * (period - 1) + g) / period
        avg_loss = (avg_loss * (period - 1) + l) / period
    if avg_loss == 0:
        return 100.0
    return 100 - 100 / (1 + avg_gain / avg_loss)


def atr(candles, period=14):
    if len(candles) <= period:
        return None
    trs = []
    for prev, cur in zip(candles, candles[1:]):
        trs.append(max(cur["high"] - cur["low"],
                       abs(cur["high"] - prev["close"]),
                       abs(cur["low"] - prev["close"])))
    out = sum(trs[:period]) / period
    for tr in trs[period:]:
        out = (out * (period - 1) + tr) / period
    return out


def vwap(candles):
    num = den = 0.0
    for c in candles:
        typical = (c["high"] + c["low"] + c["close"]) / 3
        num += typical * c["volume"]
        den += c["volume"]
    return num / den if den else None


def slope_pct_per_candle(closes, window=20):
    ys = closes[-window:]
    n = len(ys)
    xs = list(range(n))
    mx, my = sum(xs) / n, sum(ys) / n
    denom = sum((x - mx) ** 2 for x in xs)
    if not denom or not my:
        return 0.0
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom
    return slope / my * 100


def swing_levels(candles, lookback=80, wing=3):
    recent = candles[-lookback:]
    highs, lows = [], []
    for i in range(wing, len(recent) - wing):
        window = recent[i - wing:i + wing + 1]
        if recent[i]["high"] == max(c["high"] for c in window):
            highs.append(recent[i]["high"])
        if recent[i]["low"] == min(c["low"] for c in window):
            lows.append(recent[i]["low"])
    price = candles[-1]["close"]
    resistance = min([h for h in highs if h > price], default=max(c["high"] for c in recent))
    support = max([l for l in lows if l < price], default=min(c["low"] for c in recent))
    return support, resistance


def rsi_series(closes, period=14):
    """RSI value aligned to each close (None until enough data)."""
    out = [None] * len(closes)
    if len(closes) <= period:
        return out
    gains, losses = [], []
    for a, b in zip(closes, closes[1:]):
        d = b - a
        gains.append(max(d, 0.0)); losses.append(max(-d, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    def value(g, l):
        return 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    out[period] = value(avg_gain, avg_loss)
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        out[i + 1] = value(avg_gain, avg_loss)
    return out


def candlestick_patterns(candles):
    """Detect a small, auditable set of patterns on the last closed candles."""
    found = []
    if len(candles) < 2:
        return found
    prev, cur = candles[-2], candles[-1]
    body = abs(cur["close"] - cur["open"])
    rng = max(cur["high"] - cur["low"], 1e-12)
    upper = cur["high"] - max(cur["open"], cur["close"])
    lower = min(cur["open"], cur["close"]) - cur["low"]
    if body <= rng * 0.1:
        found.append({"name": "doji", "direction": "neutral", "points": 0,
                      "detail": "last candle body is tiny versus its range; indecision"})
    if lower >= body * 2 and upper <= max(body, rng * 0.15) and body > 0:
        found.append({"name": "hammer/pin bar", "direction": "bullish", "points": 6,
                      "detail": "long lower wick rejected lower prices"})
    if upper >= body * 2 and lower <= max(body, rng * 0.15) and body > 0:
        found.append({"name": "shooting star/pin bar", "direction": "bearish", "points": -6,
                      "detail": "long upper wick rejected higher prices"})
    prev_body = abs(prev["close"] - prev["open"])
    if (prev["close"] < prev["open"] and cur["close"] > cur["open"]
            and cur["close"] >= prev["open"] and cur["open"] <= prev["close"]
            and body > prev_body):
        found.append({"name": "bullish engulfing", "direction": "bullish", "points": 8,
                      "detail": "green candle fully engulfed the prior red body"})
    if (prev["close"] > prev["open"] and cur["close"] < cur["open"]
            and cur["close"] <= prev["open"] and cur["open"] >= prev["close"]
            and body > prev_body):
        found.append({"name": "bearish engulfing", "direction": "bearish", "points": -8,
                      "detail": "red candle fully engulfed the prior green body"})
    # Cap pattern influence so one candle cannot overrule the whole trend.
    total = sum(x["points"] for x in found)
    if abs(total) > 10:
        scale = 10 / abs(total)
        for x in found:
            x["points"] = round(x["points"] * scale, 1)
    return found


def rsi_divergence(candles, lookback=40):
    closes = [c["close"] for c in candles]
    rsis = rsi_series(closes)
    start = max(15, len(candles) - lookback)
    points = [(i, closes[i], rsis[i]) for i in range(start, len(candles)) if rsis[i] is not None]
    if len(points) < 12:
        return {"type": None, "points": 0, "detail": "not enough RSI history"}
    split = len(points) // 2
    first, second = points[:split], points[split:]
    # Bullish: price makes a lower low while RSI makes a higher low.
    p1 = min(first, key=lambda x: x[1]); p2 = min(second, key=lambda x: x[1])
    if p2[1] < p1[1] and p2[2] > p1[2] + 3:
        return {"type": "bullish", "points": 7,
                "detail": f"price lower low but RSI {p1[2]:.1f} -> {p2[2]:.1f}"}
    p1 = max(first, key=lambda x: x[1]); p2 = max(second, key=lambda x: x[1])
    if p2[1] > p1[1] and p2[2] < p1[2] - 3:
        return {"type": "bearish", "points": -7,
                "detail": f"price higher high but RSI {p1[2]:.1f} -> {p2[2]:.1f}"}
    return {"type": None, "points": 0, "detail": "no clear RSI divergence"}


def volume_profile(candles, bins=24):
    """Approximate volume-by-price. Each candle's volume is spread over its range."""
    view = candles[-120:]
    lo = min(c["low"] for c in view); hi = max(c["high"] for c in view)
    if hi <= lo:
        return {"poc": view[-1]["close"], "value_area_low": lo, "value_area_high": hi,
                "price_vs_poc_pct": 0.0}
    width = (hi - lo) / bins
    buckets = [0.0] * bins
    for c in view:
        first = max(0, min(bins - 1, int((c["low"] - lo) / width)))
        last = max(0, min(bins - 1, int((c["high"] - lo) / width)))
        share = c["volume"] / (last - first + 1)
        for i in range(first, last + 1):
            buckets[i] += share
    poc_i = max(range(bins), key=lambda i: buckets[i])
    total = sum(buckets) or 1
    chosen, acc = {poc_i}, buckets[poc_i]
    left = right = poc_i
    while acc / total < 0.70 and (left > 0 or right < bins - 1):
        next_left = buckets[left - 1] if left > 0 else -1
        next_right = buckets[right + 1] if right < bins - 1 else -1
        if next_right >= next_left:
            right += 1; chosen.add(right); acc += buckets[right]
        else:
            left -= 1; chosen.add(left); acc += buckets[left]
    poc = lo + (poc_i + 0.5) * width
    price = view[-1]["close"]
    return {"poc": poc, "value_area_low": lo + min(chosen) * width,
            "value_area_high": lo + (max(chosen) + 1) * width,
            "price_vs_poc_pct": round((price - poc) / poc * 100, 3) if poc else 0.0}


def fmt(x, digits=2):
    if x is None:
        return "n/a"
    if abs(x) >= 1000:
        return f"{x:,.2f}"
    if abs(x) >= 1:
        return f"{x:,.{digits}f}"
    return f"{x:.6f}"


# ---------------------------------------------------------------- analysis
def data_quality(candles, timeframe, live=False, now_ms=None):
    """Stale feed / missing candles must never silently become a signal."""
    step_ms = INTERVAL_MINUTES.get(timeframe, 15) * 60000
    missing = 0
    recent_missing = 0
    for i in range(1, len(candles)):
        gap = candles[i]["open_time"] - candles[i - 1]["open_time"]
        if gap > step_ms * 1.5:
            n = round(gap / step_ms) - 1
            missing += n
            if i >= len(candles) - 20:
                recent_missing += n
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    last_open_age_min = (now_ms - candles[-1]["open_time"]) / 60000
    stale = bool(live and last_open_age_min > INTERVAL_MINUTES.get(timeframe, 15) * 2.5)
    warnings = []
    if stale:
        warnings.append(
            f"STALE DATA: latest {timeframe} candle opened "
            f"{last_open_age_min:.0f} minutes ago — feed may be halted; "
            "observation only, no signal. Check connection/exchange status.")
    if recent_missing:
        warnings.append(f"{recent_missing} missing candle(s) in the last 20 — "
                        "indicators may be distorted; no signal.")
    elif missing:
        warnings.append(f"{missing} missing candle(s) in history (gap in feed).")
    return {"stale": stale, "missing_candles": missing,
            "recent_missing_candles": recent_missing,
            "last_candle_age_minutes": round(last_open_age_min, 1),
            "warnings": warnings,
            "ok": not stale and not recent_missing}


def analyze_candles(candles, symbol, timeframe, higher_candles=None,
                    live=False, now_ms=None):
    closes = [c["close"] for c in candles]
    price = closes[-1]
    e9, e21, e50 = ema(closes, 9), ema(closes, 21), ema(closes, 50)
    r = rsi(closes)
    a = atr(candles)
    vw = vwap(candles[-96:])  # rolling session proxy
    slope = slope_pct_per_candle(closes, 20)
    angle_deg = math.degrees(math.atan(slope * 8))  # visual steepness proxy
    support, resistance = swing_levels(candles)
    volumes = [c["volume"] for c in candles]
    vol_avg = sum(volumes[-21:-1]) / 20 if len(volumes) > 21 else volumes[-1]
    vol_ratio = volumes[-1] / vol_avg if vol_avg else 1.0
    up_vol = sum(c["volume"] for c in candles[-10:] if c["close"] >= c["open"])
    down_vol = sum(c["volume"] for c in candles[-10:] if c["close"] < c["open"])
    vol_bias = (up_vol - down_vol) / (up_vol + down_vol) if (up_vol + down_vol) else 0.0

    score, reasons, reason_details = 0.0, [], []
    def add(points, why):
        nonlocal score
        points = round(float(points), 1)
        score += points
        reasons.append(f"{why} ({points:+.0f})")
        reason_details.append({"reason": why, "points": points})

    if e9 and e21:
        add(18 if e9 > e21 else -18, f"EMA9 {'>' if e9 > e21 else '<'} EMA21")
    if e21 and e50:
        add(14 if e21 > e50 else -14, f"EMA21 {'>' if e21 > e50 else '<'} EMA50")
    if e50:
        add(10 if price > e50 else -10, f"Price {'>' if price > e50 else '<'} EMA50")
    if vw:
        add(8 if price > vw else -8, f"Price {'>' if price > vw else '<'} VWAP")
    add(max(-20, min(20, slope * 60)), f"Candle slope {slope:+.3f}%/candle")
    if r is not None:
        if 55 <= r <= 70:
            add(10, f"RSI {r:.1f} bullish zone")
        elif 30 <= r <= 45:
            add(-10, f"RSI {r:.1f} bearish zone")
        elif r > 75:
            add(-6, f"RSI {r:.1f} overbought, chase risk")
        elif r < 25:
            add(6, f"RSI {r:.1f} oversold, bounce risk for shorts")
        else:
            reasons.append(f"RSI {r:.1f} neutral (+0)")
    add(max(-10, min(10, vol_bias * 14)), f"Volume bias {vol_bias:+.2f} (last 10 candles)")
    if vol_ratio >= 1.8:
        reasons.append(f"Volume spike {vol_ratio:.1f}x average — move has participation")
    elif vol_ratio <= 0.6:
        reasons.append(f"Volume thin {vol_ratio:.1f}x average — move is weak")

    patterns = candlestick_patterns(candles)
    for pattern in patterns:
        if pattern["points"]:
            add(pattern["points"], f"Pattern {pattern['name']}: {pattern['detail']}")
        else:
            reasons.append(f"Pattern {pattern['name']}: {pattern['detail']} (+0)")
            reason_details.append({"reason": f"Pattern {pattern['name']}", "points": 0})
    divergence = rsi_divergence(candles)
    if divergence["points"]:
        add(divergence["points"], f"RSI {divergence['type']} divergence: {divergence['detail']}")
    profile = volume_profile(candles)
    if profile["price_vs_poc_pct"] > 0.15:
        add(5, f"Price above volume-profile POC {fmt(profile['poc'])}")
    elif profile["price_vs_poc_pct"] < -0.15:
        add(-5, f"Price below volume-profile POC {fmt(profile['poc'])}")
    else:
        reasons.append(f"Price at volume-profile POC {fmt(profile['poc'])} (+0)")
        reason_details.append({"reason": "Price at volume-profile POC", "points": 0})

    higher_note = None
    if higher_candles:
        hc = [c["close"] for c in higher_candles]
        he21, he50 = ema(hc, 21), ema(hc, 50)
        if he21 and he50:
            agree = (he21 > he50) == (score > 0)
            add((10 if agree else -10) * (1 if score >= 0 else -1),
                f"Higher timeframe {HIGHER.get(timeframe, '')} trend {'agrees' if agree else 'disagrees'}")
            higher_note = "bullish" if he21 > he50 else "bearish"

    score = max(-100.0, min(100.0, score))
    if score >= 30:
        bias = "LONG"
    elif score <= -30:
        bias = "SHORT"
    else:
        bias = "WAIT"

    minutes = INTERVAL_MINUTES.get(timeframe, 15)
    extension = abs(price - e9) / a if (e9 and a) else 0
    overextended = extension > 1.2 or (r is not None and (r > 75 or r < 25))
    if bias == "WAIT":
        entry_window = f"No entry now. Re-check in {minutes}-{minutes * 2} minutes or on a break of {fmt(resistance)} / {fmt(support)}."
        entry_zone = None
    elif overextended:
        entry_window = (f"Do not chase. Wait {minutes}-{minutes * 3} minutes for a pullback "
                        f"toward EMA9 {fmt(e9)}, then re-check.")
        entry_zone = e9
    else:
        entry_window = f"Entry window: next {minutes} minutes, ideally on the next candle close holding the angle."
        entry_zone = price

    # Invalidation must sit beyond the level with an ATR buffer, and never so
    # close that normal noise/fees dwarf the risk. Fixed rule: stop distance
    # is clamped between 0.8 and 1.5 ATR.
    atr_value = a or price * 0.01
    if bias == "SHORT":
        raw_stop = max(resistance + 0.25 * atr_value, price + 0.8 * atr_value)
        stop = min(raw_stop, price + 1.5 * atr_value)
        risk = stop - price
        target = max(support, price - 1.8 * risk) if risk > 0 else support
    else:
        raw_stop = min(support - 0.25 * atr_value, price - 0.8 * atr_value)
        stop = max(raw_stop, price - 1.5 * atr_value)
        risk = price - stop
        target = min(resistance, price + 1.8 * risk) if risk > 0 else resistance
    rr = abs(target - price) / risk if risk > 0 else None
    # Cost-aware gate (see FIXLOG.md): round-trip fees+slippage ~0.30% of
    # price must not eat more than 0.25R, and reward:risk must be >= 1.5.
    cost_r_estimate = (0.003 * price / risk) if risk > 0 else None
    tradeable = (bias != "WAIT" and not overextended and bool(rr and rr >= 1.5)
                 and bool(cost_r_estimate is not None and cost_r_estimate <= 0.25))
    if bias != "WAIT" and not tradeable:
        why_not = []
        if rr is not None and rr < 1.5:
            why_not.append(f"reward:risk is only {rr:.2f} (need 1.5+)")
        if cost_r_estimate is not None and cost_r_estimate > 0.25:
            why_not.append(f"fees/slippage would eat about {cost_r_estimate:.2f}R (max 0.25R)")
        if overextended:
            why_not.append("price is overextended from EMA9/RSI")
        entry_window = (f"No trade at this price: {'; '.join(why_not)}. "
                        f"Wait {minutes}-{minutes * 3} minutes for a pullback or a level break, then re-check.")
    confidence = "HIGH" if abs(score) >= 60 else "MEDIUM" if abs(score) >= 35 else "LOW"
    if bias == "WAIT":
        confidence = "LOW — no clear angle"
    # Astra confluence score: 0.35 angle + 0.30 volume + 0.20 structure
    # + 0.15 timing. Signal ONLY at 70+ with every other gate passed;
    # 50-70 is watch-only; below that, no trade. This is a probability
    # ranking, never a profit guarantee.
    angle_component = min(100.0, abs(score) * 1.2)
    volume_component = min(100.0, max(0.0, (vol_ratio / 2.0) * 70 + abs(vol_bias) * 30))
    structure_component = 80.0 if higher_note and (
        (higher_note == "bullish") == (score > 0)) else 45.0
    timing_component = 25.0 if overextended else 80.0
    confluence_score = round(0.35 * angle_component + 0.30 * volume_component
                             + 0.20 * structure_component + 0.15 * timing_component, 1)
    if tradeable and confluence_score >= 70 and abs(score) >= 60:
        signal_tier = "SIGNAL"
    elif bias != "WAIT" and confluence_score >= 50:
        signal_tier = "WATCH"
        tradeable = False
    else:
        signal_tier = "NO_TRADE"
        tradeable = False

    quality = data_quality(candles, timeframe, live=live, now_ms=now_ms)
    if not quality["ok"]:
        # Observation stays visible; a signal on stale/gapped data does not.
        tradeable = False
        signal_tier = "NO_TRADE"
        entry_window = " ".join(quality["warnings"]) + " " + entry_window

    result = {
        "symbol": symbol.upper(), "timeframe": timeframe, "price": price,
        "angle": {"slope_pct_per_candle": round(slope, 4), "visual_degrees": round(angle_deg, 1),
                  "label": ("steep up" if slope > 0.08 else "rising" if slope > 0.02 else
                            "steep down" if slope < -0.08 else "falling" if slope < -0.02 else "flat")},
        "trend_score": round(score, 1), "bias": bias, "confidence": confidence,
        "indicators": {"ema9": e9, "ema21": e21, "ema50": e50, "rsi14": r, "atr14": a,
                       "vwap": vw, "volume_ratio": round(vol_ratio, 2),
                       "volume_bias": round(vol_bias, 3),
                       "support": support, "resistance": resistance,
                       "higher_timeframe_trend": higher_note,
                       "patterns": patterns, "rsi_divergence": divergence,
                       "volume_profile": profile},
        "entry_window": entry_window, "entry_zone": entry_zone, "tradeable": tradeable,
        "confluence_score": confluence_score, "signal_tier": signal_tier,
        "confluence_breakdown": {"angle": round(angle_component,1), "volume": round(volume_component,1), "structure": structure_component, "timing": timing_component},
        "stop_invalidation": stop, "target": target,
        "risk_reward": round(rr, 2) if rr else None,
        "cost_r_estimate": round(cost_r_estimate, 3) if cost_r_estimate else None,
        "reasons": reasons, "reason_details": reason_details,
        "risk_note": "Analysis only, not financial advice. No tool can guarantee profit; "
                     "size small, honour the invalidation level, and expect losing trades.",
        "data_time_utc": datetime.fromtimestamp(candles[-1]["close_time"] / 1000,
                                                tz=timezone.utc).isoformat(),
        "data_quality": quality,
    }
    result["card"] = render_card(result)
    return result


def render_card(r):
    i = r["indicators"]
    lines = [
        f"ANGLEFORGE — {r['symbol']} {r['timeframe']}  |  Price {fmt(r['price'])}",
        f"Angle: {r['angle']['label']} ({r['angle']['slope_pct_per_candle']:+.3f}%/candle, "
        f"~{r['angle']['visual_degrees']:+.0f} deg visual)",
        f"Trend score: {r['trend_score']:+.0f}/100  |  Bias: {r['bias']}  |  Confidence: {r['confidence']}",
        f"Signal tier: {r.get('signal_tier','NO_TRADE')}  |  Confluence {r.get('confluence_score','n/a')}/100 "
        f"(70+ with all gates = signal, 50-70 = watch only, below = no trade). "
        f"Probability ranking only — never a profit guarantee.",
        f"EMA 9/21/50: {fmt(i['ema9'])} / {fmt(i['ema21'])} / {fmt(i['ema50'])}  |  "
        f"RSI {i['rsi14']:.1f}  |  ATR {fmt(i['atr14'])}  |  VWAP {fmt(i['vwap'])}",
        f"Volume: {i['volume_ratio']:.1f}x average, bias {i['volume_bias']:+.2f}  |  "
        f"Support {fmt(i['support'])}  |  Resistance {fmt(i['resistance'])}",
        f"Entry: {r['entry_window']}",
        *([f"Data warning: {' '.join(r['data_quality']['warnings'])}"]
          if r.get("data_quality", {}).get("warnings") else []),
        f"Invalidation/stop: {fmt(r['stop_invalidation'])}  |  Target: {fmt(r['target'])}  |  "
        f"R:R {r['risk_reward'] if r['risk_reward'] else 'n/a'}",
        ("Patterns: " + (", ".join(x["name"] for x in i.get("patterns", [])) or "none")
         + f"  |  Volume POC {fmt(i.get('volume_profile', {}).get('poc'))}"
         + f"  |  Divergence {i.get('rsi_divergence', {}).get('type') or 'none'}"),
        "Why: " + "; ".join(r["reasons"]),
        f"Risk: {r['risk_note']}",
    ]
    return "\n".join(lines)


def analyze_market(symbol="BTCUSDT", timeframe="15m"):
    candles = fetch_klines(symbol, timeframe, 200)
    higher = None
    try:
        higher = fetch_klines(symbol, HIGHER.get(timeframe, "1h"), 120)
    except Exception:
        higher = None
    return analyze_candles(candles, symbol, timeframe, higher, live=True)


def trade_plan(symbol="BTCUSDT", timeframe="15m", account_size=1000, risk_pct=0.5):
    if not isinstance(account_size, (int, float)) or not math.isfinite(account_size) \
            or account_size <= 0:
        raise ValueError("account_size must be a positive number")
    if not isinstance(risk_pct, (int, float)) or not 0 < risk_pct <= 10:
        raise ValueError("risk_pct must be above 0 and at most 10")
    a = analyze_market(symbol, timeframe)
    risk_amount = account_size * risk_pct / 100
    per_unit = abs(a["price"] - a["stop_invalidation"])
    size = risk_amount / per_unit if per_unit else 0
    a["plan"] = {
        "account_size": account_size, "risk_pct": risk_pct,
        "max_loss_amount": round(risk_amount, 2),
        "position_size_units": round(size, 6),
        "position_value": round(size * a["price"], 2),
        "rule": "If price hits invalidation, the idea is wrong — exit, journal it, do not average down.",
    }
    a["card"] += (f"\nPlan: risk {risk_pct}% of {fmt(account_size)} = {fmt(risk_amount)} max loss; "
                  f"size {size:.6f} units (~{fmt(size * a['price'])} value).")
    return a


# ---------------------------------------------------------------- scanner / confluence
def confluence(symbol="BTCUSDT", timeframes=None):
    """Weighted agreement across timeframes. Weights are fixed in advance."""
    timeframes = timeframes or ["5m", "15m", "1h", "4h"]
    weights = {"5m": 0.20, "15m": 0.30, "1h": 0.30, "4h": 0.20}
    rows, weighted, used_weight, errors = [], 0.0, 0.0, []
    for tf in timeframes:
        if tf not in INTERVAL_MINUTES:
            raise ValueError(f"Unsupported timeframe {tf!r}")
        try:
            a = analyze_market(symbol, tf)
        except Exception as exc:
            # One dead timeframe must not kill the whole confluence read;
            # it is reported as missing evidence, never invented.
            errors.append({"timeframe": tf, "error": str(exc)})
            continue
        w = weights.get(tf, 0.25)
        weighted += a["trend_score"] * w
        used_weight += w
        rows.append({"timeframe": tf, "price": a["price"], "trend_score": a["trend_score"],
                     "bias": a["bias"], "angle": a["angle"]["label"],
                     "volume_ratio": a["indicators"]["volume_ratio"],
                     "tradeable": a["tradeable"]})
    score = weighted / used_weight if used_weight else 0
    longs = sum(1 for r in rows if r["bias"] == "LONG")
    shorts = sum(1 for r in rows if r["bias"] == "SHORT")
    agreement = max(longs, shorts) / len(rows) if rows else 0
    if not rows:
        raise RuntimeError("Confluence failed on every timeframe: "
                           + "; ".join(f"{e['timeframe']}: {e['error']}"
                                       for e in errors)
                           + ". Check connection/symbol and retry.")
    bias = "LONG" if score >= 30 else "SHORT" if score <= -30 else "WAIT"
    result = {"symbol": normalize_symbol(symbol), "confluence_score": round(score, 1),
              "bias": bias, "agreement_pct": round(agreement * 100),
              "timeframes": rows, "errors": errors,
              "note": "Fixed weights 5m 20%, 15m 30%, 1h 30%, 4h 20%. Analysis only."}
    lines = [f"ANGLEFORGE CONFLUENCE — {result['symbol']}  |  Score {score:+.0f}/100  |  "
             f"Bias {bias}  |  Agreement {result['agreement_pct']}%"]
    for r in rows:
        lines.append(f"  {r['timeframe']:>3}  score {r['trend_score']:+6.0f}  {r['bias']:<5}  "
                     f"angle {r['angle']:<10} volume {r['volume_ratio']:.1f}x  "
                     f"tradeable {'yes' if r['tradeable'] else 'no'}")
    for e in errors:
        lines.append(f"  ! {e['timeframe']} missing: {e['error']}")
    lines.append(result["note"])
    result["card"] = "\n".join(lines)
    return result


def scan_market(symbols=None, timeframe="15m"):
    symbols = symbols or DEFAULT_SYMBOLS
    if not isinstance(symbols, list) or not 1 <= len(symbols) <= 20:
        raise ValueError("symbols must be a list of 1 to 20 Binance symbols")
    rows, errors = [], []
    for symbol in symbols:
        try:
            a = analyze_market(symbol, timeframe)
            quality = abs(a["trend_score"])
            if a["bias"] == "WAIT":
                quality *= 0.35
            if not a["tradeable"]:
                quality *= 0.65
            if a["risk_reward"]:
                quality += min(a["risk_reward"], 3) * 4
            rows.append({"symbol": a["symbol"], "price": a["price"], "bias": a["bias"],
                             "trend_score": a["trend_score"], "angle": a["angle"]["label"],
                         "volume_ratio": a["indicators"]["volume_ratio"],
                         "risk_reward": a["risk_reward"], "tradeable": a["tradeable"],
                         "entry_window": a["entry_window"], "rank_score": round(quality, 1)})
        except Exception as exc:
            errors.append({"symbol": str(symbol), "error": str(exc)})
    rows.sort(key=lambda r: r["rank_score"], reverse=True)
    for i, row in enumerate(rows, 1):
        row["rank"] = i
    lines = [f"ANGLEFORGE SCAN — {timeframe}  |  {len(rows)} symbols ranked by angle quality"]
    for r in rows:
        lines.append(f"  #{r['rank']} {r['symbol']:<10} {r['bias']:<5} score {r['trend_score']:+6.0f}  "
                     f"angle {r['angle']:<10} vol {r['volume_ratio']:.1f}x  "
                     f"R:R {r['risk_reward'] if r['risk_reward'] else 'n/a'}  "
                     f"{'TRADEABLE' if r['tradeable'] else 'wait'}")
    for e in errors:
        lines.append(f"  ! {e['symbol']}: {e['error']}")
    lines.append("Ranking is not a buy/sell order. Check the full card and risk before any decision.")
    return {"timeframe": timeframe, "ranked": rows, "errors": errors, "card": "\n".join(lines)}


# ---------------------------------------------------------------- backtester
def backtest_candles(candles, symbol="BTCUSDT", timeframe="15m", horizon=48,
                     fee_pct=0.10, slippage_pct=0.05):
    """Fixed-rule backtest. Signal on a closed candle, entry next candle open.

    Costs are charged on both sides. If stop and target are both touched in
    one candle, the stop is assumed first (conservative). Parameters are
    fixed by the caller before seeing results; nothing is optimised here.
    """
    if len(candles) < 260:
        raise ValueError("Backtest needs at least 260 candles")
    if not 4 <= horizon <= 500:
        raise ValueError("horizon must be between 4 and 500 candles")
    trades, i = [], 200
    cost_pct = (fee_pct + slippage_pct) * 2 / 100
    while i < len(candles) - 1:
        signal = analyze_candles(candles[:i + 1], symbol, timeframe)
        if not signal["tradeable"]:
            i += 1
            continue
        entry_candle = candles[i + 1]
        entry = entry_candle["open"]
        direction = 1 if signal["bias"] == "LONG" else -1
        # Re-anchor stop/target distances to the actual next-open fill.
        risk = abs(signal["price"] - signal["stop_invalidation"])
        reward = abs(signal["target"] - signal["price"])
        if risk <= 0 or reward <= 0:
            i += 1
            continue
        stop = entry - direction * risk
        target = entry + direction * reward
        exit_price, exit_i, outcome = None, min(i + horizon, len(candles) - 1), "timeout"
        for j in range(i + 1, min(i + 1 + horizon, len(candles))):
            c = candles[j]
            hit_stop = c["low"] <= stop if direction > 0 else c["high"] >= stop
            hit_target = c["high"] >= target if direction > 0 else c["low"] <= target
            if hit_stop:  # conservative: stop first if both in one candle
                exit_price, exit_i, outcome = stop, j, "stop"
                break
            if hit_target:
                exit_price, exit_i, outcome = target, j, "target"
                break
        if exit_price is None:
            exit_price = candles[exit_i]["close"]
        held = candles[fill_start:exit_i + 1] if False else candles[i + 1:exit_i + 1]
        mfe_r = max([direction * ((c["high"] if direction > 0 else c["low"]) - entry) / risk for c in held] or [0])
        mae_r = min([direction * ((c["low"] if direction > 0 else c["high"]) - entry) / risk for c in held] or [0])
        gross_r = direction * (exit_price - entry) / risk
        cost_r = cost_pct * entry / risk
        net_r = gross_r - cost_r
        trades.append({"signal_time": candles[i]["close_time"], "bias": signal["bias"],
                       "score": signal["trend_score"], "entry": entry, "stop": stop,
                       "target": target, "exit": exit_price, "outcome": outcome,
                       "gross_r": round(gross_r, 3), "cost_r": round(cost_r, 3),
                       "net_r": round(net_r, 3), "candles_held": exit_i - i,
                       "mfe_r": round(mfe_r, 3), "mae_r": round(mae_r, 3),
                       "confluence_score": signal.get("confluence_score"),
                       "signal_tier": signal.get("signal_tier"),
                       "reasons": signal["reason_details"]})
        i = exit_i + 1  # non-overlapping trades only
    wins = [t for t in trades if t["net_r"] > 0]
    losses = [t for t in trades if t["net_r"] <= 0]
    equity = peak = max_dd = 0.0
    for t in trades:
        equity += t["net_r"]
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    gross_win = sum(t["net_r"] for t in wins)
    gross_loss = abs(sum(t["net_r"] for t in losses))
    result = {
        "symbol": normalize_symbol(symbol), "timeframe": timeframe,
        "candles": len(candles), "signals": len(trades),
        "wins": len(wins), "losses": len(losses),
        "win_rate_pct": round(len(wins) / len(trades) * 100, 1) if trades else None,
        "average_r": round(sum(t["net_r"] for t in trades) / len(trades), 3) if trades else None,
        "total_r": round(sum(t["net_r"] for t in trades), 3),
        "max_drawdown_r": round(max_dd, 3),
        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss else None,
        "longs": sum(1 for t in trades if t["bias"] == "LONG"),
        "shorts": sum(1 for t in trades if t["bias"] == "SHORT"),
        "assumptions": {"entry": "next candle open after signal close",
                        "fee_pct_per_side": fee_pct, "slippage_pct_per_side": slippage_pct,
                        "horizon_candles": horizon, "same_candle_stop_target": "stop first",
                        "parameters": "fixed AngleForge defaults, not optimised on this data",
                        "higher_timeframe": "omitted in backtest to avoid alignment lookahead"},
        "trades": trades,
        "warning": "Past performance does not guarantee future results. A losing backtest "
                   "is useful information, not a reason to tune parameters until it looks good.",
    }
    result["card"] = (
        f"ANGLEFORGE BACKTEST — {result['symbol']} {timeframe}  |  {len(candles)} candles\n"
        f"Signals {len(trades)}  |  Wins {len(wins)}  |  Losses {len(losses)}  |  "
        f"Win rate {result['win_rate_pct'] if result['win_rate_pct'] is not None else 'n/a'}%\n"
        f"Average {result['average_r']}R  |  Total {result['total_r']}R  |  "
        f"Max drawdown {result['max_drawdown_r']}R  |  Profit factor {result['profit_factor']}\n"
        f"Costs included: {fee_pct}% fee + {slippage_pct}% slippage per side. "
        f"Entry next candle open; stop assumed first if both levels hit.\n"
        f"Warning: {result['warning']}")
    return result


def backtest(symbol="BTCUSDT", timeframe="15m", total_candles=1000):
    candles = fetch_history(symbol, timeframe, total_candles)
    return backtest_candles(candles, symbol, timeframe)


# ---------------------------------------------------------------- risk
def risk_check(entry, stop, target=None, account_size=1000, risk_pct=0.5,
               leverage=1, side="LONG"):
    entry, stop = float(entry), float(stop)
    side = str(side).upper()
    if not isinstance(account_size, (int, float)) \
            or not math.isfinite(account_size) or account_size <= 0:
        raise ValueError("account_size must be a positive number")
    if not all(math.isfinite(v) for v in (entry, stop)):
        raise ValueError("entry and stop must be finite numbers")
    if entry <= 0 or stop <= 0 or entry == stop:
        raise ValueError("entry and stop must be positive and different")
    if side not in ("LONG", "SHORT"):
        raise ValueError("side must be LONG or SHORT")
    if side == "LONG" and stop >= entry:
        raise ValueError("For LONG, stop must be below entry")
    if side == "SHORT" and stop <= entry:
        raise ValueError("For SHORT, stop must be above entry")
    if not 0 < risk_pct <= 10:
        raise ValueError("risk_pct must be above 0 and at most 10")
    if not 1 <= leverage <= 125:
        raise ValueError("leverage must be between 1 and 125")
    risk_amount = account_size * risk_pct / 100
    per_unit = abs(entry - stop)
    size = risk_amount / per_unit
    notional = size * entry
    margin = notional / leverage
    maintenance = 0.005  # rough isolated-margin estimate only
    if leverage > 1:
        liquidation = (entry * (1 - 1 / leverage + maintenance) if side == "LONG"
                       else entry * (1 + 1 / leverage - maintenance))
        liq_distance_pct = abs(entry - liquidation) / entry * 100
    else:
        liquidation, liq_distance_pct = None, None
    warnings = []
    if risk_pct > 2:
        warnings.append("Risk above 2% per trade can damage an account quickly after a losing streak.")
    if leverage >= 10:
        warnings.append("Leverage 10x or more: small moves can liquidate the position.")
    elif leverage > 3:
        warnings.append("Leverage above 3x needs extra caution; funding and liquidation rules vary by exchange.")
    if liquidation is not None:
        stop_hit_first = stop > liquidation if side == "LONG" else stop < liquidation
        if not stop_hit_first:
            warnings.append("Estimated liquidation is before your stop — reduce leverage or move the stop closer.")
    rr = abs(float(target) - entry) / per_unit if target else None
    if rr is not None and rr < 1:
        warnings.append("Reward:risk is below 1 — the plan needs to win too often to break even after costs.")
    result = {"side": side, "entry": entry, "stop": stop, "target": target,
              "account_size": account_size, "risk_pct": risk_pct,
              "max_loss_amount": round(risk_amount, 2),
              "position_size_units": round(size, 8), "notional_value": round(notional, 2),
              "margin_estimate": round(margin, 2), "leverage": leverage,
              "liquidation_estimate": round(liquidation, 6) if liquidation else None,
              "liquidation_distance_pct": round(liq_distance_pct, 3) if liq_distance_pct else None,
              "risk_reward": round(rr, 2) if rr else None,
        "cost_r_estimate": round(0.003 * entry / per_unit, 3), "warnings": warnings,
              "note": "Estimates only. AngleForge never places trades; exchange liquidation "
                      "formulas, funding and fees differ."}
    result["card"] = (
        f"ANGLEFORGE RISK CHECK — {side} entry {fmt(entry)} stop {fmt(stop)}\n"
        f"Max loss {fmt(risk_amount)} ({risk_pct}% of {fmt(account_size)})  |  "
        f"Size {size:.6f} units  |  Notional {fmt(notional)}  |  Margin est. {fmt(margin)}\n"
        f"Leverage {leverage}x  |  Liquidation est. "
        f"{fmt(liquidation) if liquidation else 'n/a (spot/no leverage)'}  |  R:R {result['risk_reward']}\n"
        + ("Warnings: " + " ".join(warnings) if warnings else "Warnings: none from these checks.")
        + f"\n{result['note']}")
    return result


# ---------------------------------------------------------------- alerts
def _alert_state_path():
    return home_dir() / "alert-state.json"


def watch_alerts(symbol="BTCUSDT", timeframe="15m", interval_seconds=60, checks=1):
    if not 1 <= checks <= 1000:
        raise ValueError("checks must be between 1 and 1000")
    if not 0 <= interval_seconds <= 3600:
        raise ValueError("interval_seconds must be between 0 and 3600")
    symbol = normalize_symbol(symbol)
    path = _alert_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    state = {}
    if path.exists():
        try:
            state = json.loads(path.read_text())
            if not isinstance(state, dict):
                raise ValueError("state is not an object")
        except Exception:
            # Preserve the corrupt state for inspection instead of
            # silently resetting (which re-fires old alerts).
            try:
                path.replace(path.with_suffix(".corrupt.json"))
            except Exception:
                pass
            state = {}
    key = f"{symbol}:{timeframe}"
    previous = state.get(key, {})
    events = []
    latest = None
    errors = []
    for check in range(checks):
        try:
            latest = analyze_market(symbol, timeframe)
        except Exception as exc:
            errors.append({"check": check + 1, "error": str(exc)})
            if check + 1 < checks and interval_seconds:
                time.sleep(interval_seconds)
            continue
        alerts = []
        if previous.get("bias") and previous["bias"] != latest["bias"]:
            alerts.append(f"Bias changed {previous['bias']} -> {latest['bias']}")
        if abs(latest["trend_score"]) >= 60 and abs(previous.get("trend_score", 0)) < 60:
            alerts.append(f"Strong angle formed: score {latest['trend_score']:+.0f}")
        atr_value = latest["indicators"].get("atr14") or 0
        if (latest["entry_zone"] and atr_value
                and abs(latest["price"] - latest["entry_zone"]) <= atr_value * 0.25
                and latest["bias"] != "WAIT"):
            alerts.append(f"Price is in the entry zone near {fmt(latest['entry_zone'])}")
        if latest["indicators"]["volume_ratio"] >= 2:
            alerts.append(f"Volume spike {latest['indicators']['volume_ratio']:.1f}x average")
        event = {"check": check + 1, "time_utc": datetime.now(timezone.utc).isoformat(),
                 "symbol": symbol, "timeframe": timeframe, "price": latest["price"],
                 "bias": latest["bias"], "trend_score": latest["trend_score"],
                 "tradeable": latest["tradeable"], "alerts": alerts}
        events.append(event)
        # Journal each alert kind once until it clears — a volume spike
        # lasting 10 checks is one alert, not ten duplicate records.
        kinds = [a.split(":")[0].split(" near")[0] for a in alerts]
        new_kinds = [k for k in kinds if k not in previous.get("alert_kinds", [])]
        if new_kinds:
            journal("record", {"kind": "alert", **event,
                               "entry_window": latest["entry_window"]})
        previous = {"bias": latest["bias"], "trend_score": latest["trend_score"],
                    "price": latest["price"], "alert_kinds": kinds}
        state[key] = previous
        atomic_write_text(path, json.dumps(state, indent=2))
        if check + 1 < checks and interval_seconds:
            time.sleep(interval_seconds)
    lines = [f"ANGLEFORGE ALERTS — {symbol} {timeframe}  |  {checks} check(s)"]
    for e in events:
        lines.append(f"  {e['time_utc']} price {fmt(e['price'])} {e['bias']} "
                     f"score {e['trend_score']:+.0f}"
                     + ("  ALERT: " + "; ".join(e["alerts"]) if e["alerts"] else "  no alert"))
    for e in errors:
        lines.append(f"  ! check {e['check']} failed: {e['error']} (kept watching)")
    if latest is None and errors:
        lines.append("All checks failed — check connection/symbol and retry.")
    lines.append("Alerts are journaled locally. Analysis only — no orders are placed.")
    return {"events": events, "latest": latest, "errors": errors,
            "card": "\n".join(lines)}


# ---------------------------------------------------------------- screen
def render_chart_svg(candles, symbol, timeframe, path):
    width, height, pad = 960, 540, 40
    view = candles[-60:]
    lo = min(c["low"] for c in view)
    hi = max(c["high"] for c in view)
    span = (hi - lo) or 1
    vmax = max(c["volume"] for c in view) or 1
    step = (width - 2 * pad) / len(view)
    body = max(2.0, step * 0.6)
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
             f'viewBox="0 0 {width} {height}">',
             '<rect width="100%" height="100%" fill="#0b0e17"/>',
             f'<text x="{pad}" y="28" fill="#fff" font-family="Verdana" font-size="20" '
             f'font-weight="bold">{symbol} {timeframe} — live frame</text>']
    for idx, c in enumerate(view):
        x = pad + idx * step
        def y(p):
            return 50 + (hi - p) / span * 360
        color = "#16c784" if c["close"] >= c["open"] else "#ea3943"
        parts.append(f'<line x1="{x + body/2:.1f}" y1="{y(c["high"]):.1f}" x2="{x + body/2:.1f}" '
                     f'y2="{y(c["low"]):.1f}" stroke="{color}"/>')
        top, bottom = y(max(c["open"], c["close"])), y(min(c["open"], c["close"]))
        parts.append(f'<rect x="{x:.1f}" y="{top:.1f}" width="{body:.1f}" '
                     f'height="{max(1.5, bottom - top):.1f}" fill="{color}"/>')
        vh = c["volume"] / vmax * 70
        parts.append(f'<rect x="{x:.1f}" y="{500 - vh:.1f}" width="{body:.1f}" '
                     f'height="{vh:.1f}" fill="{color}" opacity="0.55"/>')
    parts.append(f'<text x="{pad}" y="530" fill="#8fa3cc" font-family="Verdana" font-size="14">'
                 f'Last {fmt(view[-1]["close"])} · AngleForge frame · analysis only</text></svg>')
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text("\n".join(parts))
    return str(path)


def capture_screen(path, region=None):
    """Try a real OS screen capture. Returns (ok, method_or_error)."""
    system = platform.system()
    attempts = []
    if system == "Darwin" and shutil.which("screencapture"):
        cmd = ["screencapture", "-x"]
        if region:
            cmd += ["-R", ",".join(str(int(v)) for v in region)]
        attempts.append(cmd + [str(path)])
    elif system == "Linux":
        linux_cmds = []
        if region:
            x, y, w, h = [int(v) for v in region]
            linux_cmds += [["grim", "-g", f"{x},{y} {w}x{h}", str(path)],
                           ["scrot", "-a", f"{x},{y},{w},{h}", str(path)]]
        linux_cmds += [["grim", str(path)], ["scrot", str(path)],
                       ["import", "-window", "root", str(path)]]
        for cmd in linux_cmds:
            if shutil.which(cmd[0]):
                attempts.append(cmd)
    elif system == "Windows":
        script = ("Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
                  "$b=[System.Windows.Forms.Screen]::PrimaryScreen.Bounds; "
                  "$i=New-Object System.Drawing.Bitmap $b.Width,$b.Height; "
                  "$g=[System.Drawing.Graphics]::FromImage($i); "
                  "$g.CopyFromScreen($b.Location,[System.Drawing.Point]::Empty,$b.Size); "
                  f"$i.Save('{path}')")
        attempts.append(["powershell", "-NoProfile", "-Command", script])
    # Pillow ImageGrab works on X11 (including Xvfb) and Windows, and needs
    # no external capture binary. Try it before giving up on Linux.
    if system in ("Linux", "Windows") and (system == "Windows" or os.environ.get("DISPLAY")):
        try:
            from PIL import ImageGrab
            bbox = None
            if region:
                x, y, w, h = [int(v) for v in region]
                bbox = (x, y, x + w, y + h)
            image = ImageGrab.grab(bbox=bbox)
            image.save(str(path))
            if Path(path).exists() and Path(path).stat().st_size > 0:
                return True, "PIL ImageGrab"
        except Exception as exc:
            attempts.append(["PIL ImageGrab", str(exc)])
    if not attempts:
        return False, f"No screen-capture tool available on {system} (no display or tool missing)"
    errors = []
    for cmd in attempts:
        if cmd[0] == "PIL ImageGrab":
            errors.append(f"PIL ImageGrab: {cmd[1][:200]}")
            continue
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            if proc.returncode == 0 and Path(path).exists() and Path(path).stat().st_size > 0:
                return True, cmd[0]
            errors.append(f"{cmd[0]}: {(proc.stderr or proc.stdout).strip()[:200]}")
        except Exception as exc:
            errors.append(f"{cmd[0]}: {exc}")
    return False, "; ".join(errors)


def frame_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def parse_ocr_market(text):
    """Best-effort symbol/price extraction from OCR text. Never invents values."""
    if not text:
        return {"symbol": None, "prices": []}
    upper = text.upper()
    symbol = None
    match = re.search(r"\b([A-Z]{2,10})\s*/?\s*(USDT|USDC|USD|BTC|ETH)\b", upper)
    if match:
        symbol = match.group(1) + match.group(2)
    prices = []
    for raw in re.findall(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d{2,8}", text):
        try:
            value = float(raw.replace(",", ""))
        except ValueError:
            continue
        if value > 0:
            prices.append(value)
    return {"symbol": symbol, "prices": prices[:10]}


def crop_frame(path, region):
    """Crop with Pillow if available. Returns (ok, detail)."""
    if not region:
        return True, "no crop requested"
    try:
        from PIL import Image
    except Exception:
        return False, "Pillow is not installed, so post-capture crop was skipped"
    x, y, w, h = [int(v) for v in region]
    with Image.open(path) as image:
        image.crop((x, y, x + w, y + h)).save(path)
    return True, "cropped with Pillow"


def watch_screen(symbol="BTCUSDT", timeframe="15m", region=None):
    frames = home_dir() / "frames"
    frames.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    shot = frames / f"screen-{stamp}.png"
    ok, detail = capture_screen(shot, region=region)
    analysis = analyze_market(symbol, timeframe)
    if ok:
        ocr = None
        if shutil.which("tesseract"):
            try:
                proc = subprocess.run(["tesseract", str(shot), "stdout"],
                                      capture_output=True, text=True, timeout=30)
                ocr = proc.stdout.strip()[:2000] or None
            except Exception:
                ocr = None
        crop_ok, crop_detail = (True, "region captured directly") if region else (True, "full screen")
        # Some capture tools ignore region; Pillow crop is a safe second pass only
        # when the image is larger than the requested region.
        return {"captured": True, "method": detail, "frame_path": str(shot),
                "frame_hash": frame_hash(shot), "region": region,
                "crop": {"ok": crop_ok, "detail": crop_detail},
                "frame_bytes": shot.stat().st_size, "ocr_text": ocr,
                "ocr_market": parse_ocr_market(ocr),
                "note": "Real screen frame captured. The host agent model should view the "
                        "frame and combine it with the live-data analysis below.",
                "analysis": analysis}
    candles = fetch_klines(symbol, timeframe, 200)
    frame = render_chart_svg(candles, symbol.upper(), timeframe,
                             frames / f"chart-frame-{stamp}.svg")
    return {"captured": False, "capture_error": detail, "fallback_frame_path": frame,
            "frame_hash": frame_hash(frame), "region": region,
            "note": "No display available here, so AngleForge rendered a live chart frame "
                    "from market data and ran the same analysis pipeline. On a desktop "
                    "with a display, watch_screen captures the real screen.",
            "analysis": analysis}


def watch_screen_loop(symbol="BTCUSDT", timeframe="15m", interval_seconds=5,
                      checks=3, region=None):
    """Capture repeated frames and report which ones actually changed."""
    if not 1 <= checks <= 100:
        raise ValueError("checks must be between 1 and 100")
    if not 0 <= interval_seconds <= 3600:
        raise ValueError("interval_seconds must be between 0 and 3600")
    frames, previous_hash = [], None
    for check in range(checks):
        out = watch_screen(symbol, timeframe, region=region)
        digest = out.get("frame_hash")
        frames.append({"check": check + 1, "captured": out["captured"],
                       "frame_hash": digest, "changed": digest != previous_hash,
                       "frame_path": out.get("frame_path") or out.get("fallback_frame_path"),
                       "ocr_market": out.get("ocr_market"),
                       "bias": out["analysis"]["bias"],
                           "trend_score": out["analysis"]["trend_score"]})
        previous_hash = digest
        if check + 1 < checks and interval_seconds:
            time.sleep(interval_seconds)
    lines = [f"ANGLEFORGE SCREEN WATCH — {normalize_symbol(symbol)} {timeframe}"]
    for f in frames:
        lines.append(f"  check {f['check']}: {'real screen' if f['captured'] else 'fallback frame'}  "
                     f"changed={'yes' if f['changed'] else 'no'}  {f['bias']} score {f['trend_score']:+.0f}")
    lines.append("Changed frames are detected by SHA-256 hash. The host agent model views the frame; "
                 "AngleForge supplies live-data analysis beside it.")
    return {"frames": frames, "card": "\n".join(lines)}


# ---------------------------------------------------------------- executor (Skydive/Freefall style)
# The executor drives the chart UI only: click, type, scroll, zoom, keys.
# It NEVER places trades. Dry-run is the default; live action needs explicit
# confirmation, and trade-placement language is blocked at the safety gate.
BLOCKED_WORDS = ("buy", "sell", "place order", "market order", "limit order",
                 "open long", "open short", "close position", "leverage trade")
TIMEFRAME_CYCLE = ["5m", "15m", "1h", "4h", "1d"]


def parse_command(text):
    """Instant command grammar — no model call for these. Returns action or None."""
    if not text or not isinstance(text, str):
        return None
    raw = text.strip()
    low = raw.lower()
    if any(word in low for word in BLOCKED_WORDS):
        return {"action": "blocked", "reason": "Trade placement is never executed by AngleForge"}
    if low in ("stop", "esc", "escape", "pause"):
        return {"action": "stop"}
    if "scroll down" in low:
        return {"action": "scroll", "direction": "down", "amount": 5}
    if "scroll up" in low:
        return {"action": "scroll", "direction": "up", "amount": 5}
    if "zoom in" in low:
        return {"action": "key", "key": "plus", "label": "zoom in"}
    if "zoom out" in low:
        return {"action": "key", "key": "minus", "label": "zoom out"}
    if "next timeframe" in low:
        return {"action": "next_timeframe"}
    m = re.search(r"timeframe\s+(1m|3m|5m|15m|30m|1h|2h|4h|6h|12h|1d)", low)
    if m:
        return {"action": "set_timeframe", "timeframe": m.group(1)}
    m = re.search(r"\b(?:open|symbol|show|chart)\s+([a-z]{2,10}(?:usdt|usdc|usd)?)\b", low)
    if m:
        symbol = m.group(1).upper()
        if not symbol.endswith(("USDT", "USDC", "USD")):
            symbol += "USDT"
        return {"action": "set_symbol", "symbol": normalize_symbol(symbol)}
    m = re.search(r"click\s+(\d+)[ ,]+(\d+)", low)
    if m:
        return {"action": "click", "x": int(m.group(1)), "y": int(m.group(2))}
    m = re.match(r"type\s+(.+)", raw, flags=re.IGNORECASE)
    if m:
        return {"action": "type", "text": m.group(1)}
    m = re.search(r"press\s+([a-z0-9_+-]+)", low)
    if m:
        return {"action": "key", "key": m.group(1)}
    if "analyze" in low or "analyse" in low or "angle" in low:
        symbol_match = re.search(r"\b([A-Z]{2,10}USDT)\b", raw.upper())
        tf_match = re.search(r"\b(1m|3m|5m|15m|30m|1h|2h|4h|6h|12h|1d)\b", low)
        return {"action": "analyze",
                "symbol": symbol_match.group(1) if symbol_match else "BTCUSDT",
                "timeframe": tf_match.group(1) if tf_match else "15m"}
    return None


def _xtest():
    """Minimal X11 XTest driver via ctypes (Linux/Xvfb, no extra packages)."""
    import ctypes
    x11 = ctypes.CDLL("libX11.so.6")
    xtst = ctypes.CDLL("libXtst.so.6")
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    display = x11.XOpenDisplay(None)
    if not display:
        raise RuntimeError("Cannot open X11 display (DISPLAY not set or no X server)")
    return ctypes, x11, xtst, display


def _x11_action(action):
    ctypes, x11, xtst, display = _xtest()
    try:
        kind = action["action"]
        if kind in ("click", "scroll"):
            x = int(action.get("x", 640)); y = int(action.get("y", 400))
            xtst.XTestFakeMotionEvent(ctypes.c_void_p(display), -1, x, y, 0)
            x11.XFlush(ctypes.c_void_p(display))
            time.sleep(0.05)
            if kind == "click":
                xtst.XTestFakeButtonEvent(ctypes.c_void_p(display), 1, True, 0)
                xtst.XTestFakeButtonEvent(ctypes.c_void_p(display), 1, False, 50)
            else:
                button = 5 if action.get("direction") == "down" else 4
                for _ in range(int(action.get("amount", 5))):
                    xtst.XTestFakeButtonEvent(ctypes.c_void_p(display), button, True, 0)
                    xtst.XTestFakeButtonEvent(ctypes.c_void_p(display), button, False, 30)
                    time.sleep(0.03)
        elif kind in ("key", "type"):
            x11.XStringToKeysym.restype = ctypes.c_ulong
            x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
            x11.XKeysymToKeycode.restype = ctypes.c_ubyte
            x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            keys = []
            if kind == "key":
                name = {"esc": "Escape", "escape": "Escape", "enter": "Return",
                        "plus": "plus", "minus": "minus", "space": "space"}.get(
                            str(action["key"]).lower(), str(action["key"]))
                keys = [name]
            else:
                for ch in str(action["text"]):
                    keys.append("space" if ch == " " else ch)
            for name in keys:
                keysym = x11.XStringToKeysym(name.encode())
                if not keysym:
                    continue
                keycode = x11.XKeysymToKeycode(ctypes.c_void_p(display), keysym)
                xtst.XTestFakeKeyEvent(ctypes.c_void_p(display), keycode, True, 0)
                xtst.XTestFakeKeyEvent(ctypes.c_void_p(display), keycode, False, 30)
                time.sleep(0.02)
        else:
            raise ValueError(f"Executor cannot perform action {kind!r} directly")
        x11.XFlush(ctypes.c_void_p(display))
        time.sleep(0.15)
        return "XTest (libXtst)"
    finally:
        x11.XCloseDisplay(ctypes.c_void_p(display))


def _os_action(action):
    system = platform.system()
    if system == "Linux":
        return _x11_action(action)
    if system == "Darwin":
        # Best effort on macOS via AppleScript keystrokes; clicks need cliclick.
        if action["action"] in ("key", "type"):
            text = action.get("text") or action.get("key")
            script = f'tell application "System Events" to keystroke "{text}"'
            subprocess.run(["osascript", "-e", script], check=True, timeout=10)
            return "osascript"
        if shutil.which("cliclick") and action["action"] == "click":
            subprocess.run(["cliclick", f"c:{action['x']},{action['y']}"], check=True, timeout=10)
            return "cliclick"
        raise RuntimeError("macOS click/scroll needs cliclick installed; key/type use osascript")
    if system == "Windows":
        import ctypes
        user32 = ctypes.windll.user32
        if action["action"] in ("click", "scroll"):
            user32.SetCursorPos(int(action.get("x", 640)), int(action.get("y", 400)))
            if action["action"] == "click":
                user32.mouse_event(0x0002, 0, 0, 0, 0)
                user32.mouse_event(0x0004, 0, 0, 0, 0)
            else:
                delta = -120 * int(action.get("amount", 5)) if action.get("direction") == "down" else 120 * int(action.get("amount", 5))
                user32.mouse_event(0x0800, 0, 0, delta, 0)
            return "Win32 user32"
        raise RuntimeError("Windows key/type executor is not implemented in this version")
    raise RuntimeError(f"No executor backend for {system}")


def execute_action(action, dry_run=True, confirm=False):
    """Safety gate: dry-run by default, live needs confirm=True, trades blocked."""
    if not action or not isinstance(action, dict):
        raise ValueError("action must be a dict from parse_command")
    if action.get("action") == "blocked":
        return {"executed": False, "blocked": True, "action": action,
                "reason": action.get("reason", "Blocked by safety gate")}
    if action.get("action") == "type" and any(
            w in str(action.get("text", "")).lower() for w in BLOCKED_WORDS):
        return {"executed": False, "blocked": True, "action": action,
                "reason": "Trade placement text is never typed by AngleForge"}
    if dry_run or not confirm:
        return {"executed": False, "dry_run": True, "action": action,
                "note": "Dry-run: nothing was clicked or typed. Pass dry_run=False and "
                        "confirm=True to act on the real screen."}
    method = _os_action(action)
    return {"executed": True, "dry_run": False, "action": action, "method": method}


def execute_command(text, dry_run=True, confirm=False, symbol="BTCUSDT", timeframe="15m"):
    """Parse a voice/text command and act (or dry-run) through the safety gate.

    Analysis commands start immediately, even mid-sentence style requests like
    'analyze BTC 15m angle'. Chart actions change symbol/timeframe state and,
    when confirmed live, also send the matching key/click to the chart window.
    """
    action = parse_command(text)
    if action is None:
        return {"parsed": False, "command": text,
                "note": "No instant grammar match. The host agent model should interpret "
                        "this and call analyze_market / watch_screen / execute_action."}
    result = {"parsed": True, "command": text, "action": action}
    kind = action["action"]
    if kind == "analyze":
        result["analysis"] = analyze_market(action["symbol"], action["timeframe"])
        result["card"] = result["analysis"]["card"]
        return result
    if kind == "next_timeframe":
        idx = TIMEFRAME_CYCLE.index(timeframe) if timeframe in TIMEFRAME_CYCLE else 1
        new_tf = TIMEFRAME_CYCLE[(idx + 1) % len(TIMEFRAME_CYCLE)]
        result["new_timeframe"] = new_tf
        result["execution"] = execute_action(
            {"action": "key", "key": str(TIMEFRAME_CYCLE.index(new_tf) + 1)},
            dry_run=dry_run, confirm=confirm)
        result["analysis"] = analyze_market(symbol, new_tf)
        result["card"] = result["analysis"]["card"]
        return result
    if kind == "set_timeframe":
        result["new_timeframe"] = action["timeframe"]
        key = str(TIMEFRAME_CYCLE.index(action["timeframe"]) + 1) \
            if action["timeframe"] in TIMEFRAME_CYCLE else None
        result["execution"] = (execute_action({"action": "key", "key": key},
                                              dry_run=dry_run, confirm=confirm)
                               if key else {"executed": False, "dry_run": True,
                                            "note": "No chart hotkey for this timeframe"})
        result["analysis"] = analyze_market(symbol, action["timeframe"])
        result["card"] = result["analysis"]["card"]
        return result
    if kind == "set_symbol":
        result["new_symbol"] = action["symbol"]
        result["execution"] = execute_action(
            {"action": "type", "text": action["symbol"]}, dry_run=dry_run, confirm=confirm)
        result["analysis"] = analyze_market(action["symbol"], timeframe)
        result["card"] = result["analysis"]["card"]
        return result
    if kind == "stop":
        result["execution"] = execute_action({"action": "key", "key": "Escape"},
                                             dry_run=dry_run, confirm=confirm)
        result["card"] = "AngleForge executor stop requested (Esc). No further actions."
        return result
    result["execution"] = execute_action(action, dry_run=dry_run, confirm=confirm)
    result["card"] = (f"AngleForge command: {text!r} -> {action}  |  "
                      f"{'EXECUTED via ' + result['execution'].get('method', '') if result['execution'].get('executed') else 'dry-run / blocked — screen untouched'}")
    return result


def frame_diff(path_a, path_b):
    """Changed-region detection between two frames (bbox + changed %)."""
    try:
        from PIL import Image, ImageChops
    except Exception as exc:
        return {"available": False, "error": f"Pillow unavailable: {exc}"}
    with Image.open(path_a) as a, Image.open(path_b) as b:
        a = a.convert("RGB"); b = b.convert("RGB")
        if a.size != b.size:
            b = b.resize(a.size)
        diff = ImageChops.difference(a, b).convert("L")
        bbox = diff.getbbox()
        small = diff.resize((320, 200))
        pixels = list(small.getdata())
        changed = sum(1 for p in pixels if p > 12) / len(pixels) * 100 if pixels else 0
    return {"available": True, "changed": bool(bbox), "changed_bbox": bbox,
            "changed_pct_approx": round(changed, 2)}


def screen_stream(symbol="BTCUSDT", timeframe="15m", interval_seconds=2, checks=3,
                  region=None):
    """Live frame stream: repeated captures with changed-region detection."""
    if not 1 <= checks <= 100:
        raise ValueError("checks must be between 1 and 100")
    if not 0 <= interval_seconds <= 3600:
        raise ValueError("interval_seconds must be between 0 and 3600")
    frames, previous_path, previous_hash = [], None, None
    for check in range(checks):
        out = watch_screen(symbol, timeframe, region=region)
        path = out.get("frame_path") or out.get("fallback_frame_path")
        diff = (frame_diff(previous_path, path)
                if previous_path and str(path).endswith(".png")
                and str(previous_path).endswith(".png")
                else {"available": False, "changed": out.get("frame_hash") != previous_hash})
        frames.append({"check": check + 1, "captured": out["captured"],
                       "frame_path": path, "frame_hash": out.get("frame_hash"),
                       "changed": out.get("frame_hash") != previous_hash,
                       "diff": diff, "ocr_market": out.get("ocr_market"),
                       "bias": out["analysis"]["bias"],
                           "trend_score": out["analysis"]["trend_score"]})
        previous_path, previous_hash = path, out.get("frame_hash")
        if check + 1 < checks and interval_seconds:
            time.sleep(interval_seconds)
    lines = [f"ANGLEFORGE SCREEN STREAM — {normalize_symbol(symbol)} {timeframe}"]
    for f in frames:
        bbox = f["diff"].get("changed_bbox") if isinstance(f["diff"], dict) else None
        lines.append(f"  frame {f['check']}: {'real screen' if f['captured'] else 'fallback'}  "
                     f"changed={'yes' if f['changed'] else 'no'}"
                     + (f" region={bbox}" if bbox else "")
                     + f"  {f['bias']} score {f['trend_score']:+.0f}")
    lines.append("Stream frames stay local. The host model views changed frames; "
                 "AngleForge supplies live-data analysis beside them.")
    return {"frames": frames, "card": "\n".join(lines)}


# ---------------------------------------------------------------- journal
def journal(action="list", entry=None, outcome=None, entry_id=None):
    path = home_dir() / "journal.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    if action == "learn":
        return journal_learn()
    with _FileLock(path):
        rows, corrupt = load_jsonl(path)
        if action == "record":
            row = {"id": max([r.get("id", 0) for r in rows], default=0) + 1,
                   "time_utc": datetime.now(timezone.utc).isoformat(),
                   "entry": entry or {}, "outcome": None}
            rows.append(row)
            save_jsonl(path, rows, corrupt)
            return {"recorded": row, "journal_path": str(path),
                    "corrupt_lines_preserved": len(corrupt)}
        if action == "outcome":
            found = False
            for row in rows:
                if row.get("id") == entry_id:
                    row["outcome"] = outcome
                    found = True
            if not found:
                return {"updated_id": entry_id, "outcome": outcome,
                        "error": f"no journal entry with id {entry_id}"}
            save_jsonl(path, rows, corrupt)
            return {"updated_id": entry_id, "outcome": outcome}
    wins = sum(1 for r in rows if str(r.get("outcome", "")).lower().startswith("win"))
    losses = sum(1 for r in rows if str(r.get("outcome", "")).lower().startswith("loss"))
    return {"entries": rows[-20:], "total": len(rows), "wins": wins, "losses": losses,
            "corrupt_lines_preserved": len(corrupt),
            "note": "Journal every signal, win or lose. Mistakes recorded are mistakes fixed."}


def _journal_rows():
    path = home_dir() / "journal.jsonl"
    rows, _corrupt = load_jsonl(path)
    return rows, path


def journal_learn():
    """Which score reasons were present in wins versus losses?

    This is a report, not automatic weight tuning: small samples lie, so a
    suggested multiplier is bounded and only shown with its sample size.
    """
    rows, _ = _journal_rows()
    stats = {}
    decided = 0
    for row in rows:
        outcome = str(row.get("outcome") or "").lower()
        if not (outcome.startswith("win") or outcome.startswith("loss")):
            continue
        decided += 1
        entry = row.get("entry") or {}
        details = entry.get("reason_details") or []
        if not details and entry.get("reasons"):
            details = [{"reason": re.sub(r"\s*\([+-]?\d+\)\s*$", "", r), "points": None}
                       for r in entry["reasons"]]
        for detail in details:
            reason = str(detail.get("reason", "")).strip()
            # Group numbers away: "RSI 25.7 oversold" and "RSI 31 bearish" differ,
            # but the family before the first number is the learnable unit.
            family = re.split(r"\d", reason, maxsplit=1)[0].strip(" :<>-") or reason
            bucket = stats.setdefault(family, {"wins": 0, "losses": 0})
            bucket["wins" if outcome.startswith("win") else "losses"] += 1
    report = []
    for family, bucket in sorted(stats.items()):
        total = bucket["wins"] + bucket["losses"]
        win_rate = bucket["wins"] / total if total else 0
        multiplier = 1.0
        if total >= 10:
            multiplier = round(max(0.7, min(1.3, 0.7 + win_rate * 0.6)), 2)
        report.append({"reason_family": family, **bucket, "samples": total,
                       "win_rate_pct": round(win_rate * 100, 1),
                       "suggested_weight_multiplier": multiplier,
                       "note": "needs 10+ decided samples" if total < 10 else "bounded suggestion only"})
    lines = [f"ANGLEFORGE JOURNAL LEARNING — {decided} decided signal(s)"]
    if not report:
        lines.append("No decided signals with reasons yet. Record signals and outcomes first; "
                     "AngleForge will not invent lessons from an empty journal.")
    for r in report:
        lines.append(f"  {r['reason_family']}: {r['wins']}W/{r['losses']}L "
                     f"({r['win_rate_pct']}%, n={r['samples']}) "
                     f"suggested weight x{r['suggested_weight_multiplier']}")
    lines.append("Weights are never changed automatically. Review, then decide like an adult.")
    return {"decided_signals": decided, "reasons": report, "card": "\n".join(lines)}


# ---------------------------------------------------------------- forward / paper test
def _paper_path():
    return home_dir() / "paper.jsonl"


def paper_record(symbol="BTCUSDT", timeframe="15m", horizon_minutes=240):
    """Record a live signal for forward confirmation. No trade is placed."""
    if not isinstance(horizon_minutes, (int, float)) or not 1 <= horizon_minutes <= 10080:
        raise ValueError("horizon_minutes must be between 1 and 10080")
    analysis = analyze_market(symbol, timeframe)
    path = _paper_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _FileLock(path):
        rows, corrupt = load_jsonl(path)
        # Idempotent: re-recording the same candle's signal (agent retry,
        # double click) returns the existing open row, never a duplicate
        # that would double-count the forward record.
        for existing in rows:
            if (existing.get("status") == "open"
                    and existing.get("symbol") == analysis["symbol"]
                    and existing.get("timeframe") == timeframe
                    and existing.get("data_time_utc") == analysis.get("data_time_utc")):
                return {"recorded": existing, "paper_path": str(path),
                        "duplicate": True,
                        "card": f"PAPER SIGNAL #{existing['id']} already recorded "
                                f"for this candle — duplicate not created."}
        row = {"id": max([r.get("id", 0) for r in rows], default=0) + 1,
               "recorded_utc": datetime.now(timezone.utc).isoformat(),
               "data_time_utc": analysis.get("data_time_utc"),
               "symbol": analysis["symbol"], "timeframe": timeframe,
               "bias": analysis["bias"], "tradeable": analysis["tradeable"],
               "trend_score": analysis["trend_score"], "entry_price": analysis["price"],
               "entry_window": analysis["entry_window"],
               "stop": analysis["stop_invalidation"], "target": analysis["target"],
               "risk_reward": analysis["risk_reward"],
               "cost_r_estimate": analysis.get("cost_r_estimate"),
               "horizon_minutes": horizon_minutes, "status": "open",
               "reason_details": analysis["reason_details"]}
        rows.append(row)
        save_jsonl(path, rows, corrupt)
    return {"recorded": row, "paper_path": str(path), "duplicate": False,
            "card": (f"PAPER SIGNAL #{row['id']} {row['symbol']} {timeframe} {row['bias']} "
                     f"score {row['trend_score']:+.0f} entry {fmt(row['entry_price'])} "
                     f"stop {fmt(row['stop'])} target {fmt(row['target'])} "
                     f"tradeable={'yes' if row['tradeable'] else 'no'} — recorded "
                     f"{row['recorded_utc']}, forward check will confirm target vs stop.")}


def paper_check(paper_id=None):
    """Check open paper signals against live 1m candles: target or stop first?"""
    path = _paper_path()
    if not path.exists():
        return {"checked": 0, "results": [], "card": "No paper signals recorded yet."}
    rows, corrupt = load_jsonl(path)
    results, errors = [], []
    for row in rows:
        if paper_id is not None and row.get("id") != paper_id:
            continue
        if row.get("status") != "open":
            results.append(row)
            continue
        try:
            start = datetime.fromisoformat(row["recorded_utc"])
            candles = fetch_klines(row["symbol"], "1m", 1000, min_candles=1)
        except Exception as exc:
            # One dead symbol/feed must not lose every other row's update.
            errors.append({"id": row.get("id"), "symbol": row.get("symbol"),
                           "error": str(exc)})
            results.append(row)
            continue
        direction = 1 if row["bias"] == "LONG" else -1 if row["bias"] == "SHORT" else 0
        outcome, minutes, exit_price = "open", None, candles[-1]["close"] if candles else None
        if direction:
            for c in candles:
                candle_start = datetime.fromtimestamp(c["open_time"] / 1000, tz=timezone.utc)
                if candle_start < start:
                    continue
                elapsed = (candle_start - start).total_seconds() / 60
                if elapsed > row["horizon_minutes"]:
                    outcome, minutes = "expired", round(elapsed, 1)
                    break
                hit_stop = c["low"] <= row["stop"] if direction > 0 else c["high"] >= row["stop"]
                hit_target = c["high"] >= row["target"] if direction > 0 else c["low"] <= row["target"]
                if hit_stop:  # conservative, same rule as backtest
                    outcome, minutes, exit_price = "loss (stop first)", round(elapsed, 1), row["stop"]
                    break
                if hit_target:
                    outcome, minutes, exit_price = "win (target first)", round(elapsed, 1), row["target"]
                    break
        risk = abs(row["entry_price"] - row["stop"]) or 1
        r_value = (direction * (exit_price - row["entry_price"]) / risk
                   - 0.003 * row["entry_price"] / risk) if direction and exit_price else None
        row["status"] = outcome
        row["minutes_to_outcome"] = minutes
        row["exit_price"] = exit_price
        row["r_after_costs"] = round(r_value, 3) if r_value is not None else None
        row["checked_utc"] = datetime.now(timezone.utc).isoformat()
        if outcome.startswith("loss"):
            row["lesson"] = ("Signal failed forward. Review reason_details in journal learn; "
                             "do not change parameters on one result.")
        results.append(row)
    with _FileLock(path):
        save_jsonl(path, rows, corrupt)
    decided = [r for r in results if str(r.get("status", "")).startswith(("win", "loss"))]
    wins = sum(1 for r in decided if r["status"].startswith("win"))
    lines = [f"ANGLEFORGE FORWARD CHECK — {len(results)} paper signal(s), "
             f"{len(decided)} decided, {wins} correct, {len(decided) - wins} wrong"]
    for r in results:
        lines.append(f"  #{r['id']} {r['symbol']} {r['timeframe']} {r['bias']} "
                     f"entry {fmt(r['entry_price'])} stop {fmt(r['stop'])} target {fmt(r['target'])} "
                     f"-> {r['status']}"
                     + (f" in {r['minutes_to_outcome']} min, {r['r_after_costs']}R after costs"
                        if r.get("minutes_to_outcome") is not None else " (still open)"))
    for e in errors:
        lines.append(f"  ! #{e['id']} {e['symbol']} check failed: {e['error']} "
                     "(row kept open, retry later)")
    lines.append("Paper confirmation only — no trade was placed. Wrong signals stay in the record.")
    return {"checked": len(results), "decided": len(decided), "correct": wins,
            "wrong": len(decided) - wins, "results": results, "errors": errors,
            "corrupt_lines_preserved": len(corrupt), "card": "\n".join(lines)}



def analyze_patterns(symbol="BTCUSDT", timeframe="4h"):
    """Trader view: market structure + chart patterns + annotated frame.

    Returns rule-based patterns with entry/invalidation/measured-move target
    AND an annotated chart frame path so the host agent model can read the
    pattern with its own vision and cross-check. Signal is only strong when
    rule detection, structure and agent vision agree. Analysis only.
    """
    import patterns as pat
    candles = fetch_klines(symbol, timeframe, 400)
    detection = pat.detect_all(candles)
    frame = home_dir() / f"pattern-{normalize_symbol(symbol)}-{timeframe}.svg"
    frame.parent.mkdir(parents=True, exist_ok=True)
    pat.annotate_svg(candles, detection, normalize_symbol(symbol), timeframe, str(frame))
    st = detection["structure"]
    lines = [f"ANGLEFORGE PATTERNS — {normalize_symbol(symbol)} {timeframe} "
             f"price {fmt(detection['price'])}",
             f"Structure: {st['trend']} "
             f"({' '.join(x[0] for x in st['labels'][-6:])}) "
             f"events: {', '.join(st['events']) or 'none'}"]
    if not detection["patterns"]:
        lines.append("Patterns: none confirmed/forming right now — no setup, no trade.")
    for p in detection["patterns"]:
        lines.append(
            f"  {p['pattern']} {p['direction']} ({p['status']}) entry {fmt(p['entry'])} "
            f"invalidation {fmt(p['invalidation'])} measured target "
            f"{fmt(p['target_measured_move'])} R:R {p['risk_reward']} "
            f"structure_agrees={p['structure_agrees']} volume_ratio={p['volume_ratio']}")
    lines.append(f"Annotated frame for agent vision cross-check: {frame}")
    lines.append("Rule detection + structure + agent vision must agree before "
                 "any signal is treated as strong. Analysis only, no profit guarantee.")
    return {"symbol": normalize_symbol(symbol), "timeframe": timeframe,
            "structure": {k: st[k] for k in ("trend", "events")},
            "patterns": detection["patterns"], "frame_path": str(frame),
            "card": "\n".join(lines)}


def vision_cross_check(rule_direction, vision_direction,
                       rule_pattern=None, vision_pattern=None):
    """Astra vision matrix: rules verdict first, AI vision cross-checks.

    Both agree -> FULL_CONVICTION. Rules alone -> RULES_ONLY_FLAG (usable
    only with the flag shown). Vision alone -> never a trade. Any direct
    disagreement -> NO_TRADE and the disagreement must be journaled.
    Directions: "LONG", "SHORT" or "NONE".
    """
    rule = str(rule_direction or "NONE").upper()
    vision = str(vision_direction or "NONE").upper()
    for value in (rule, vision):
        if value not in ("LONG", "SHORT", "NONE"):
            raise ValueError(f"Direction must be LONG, SHORT or NONE, got {value!r}")
    pattern_match = None
    if rule_pattern and vision_pattern:
        pattern_match = str(rule_pattern).lower() == str(vision_pattern).lower()
    if rule == "NONE" and vision == "NONE":
        verdict, conviction, disagreement = "NO_TRADE", "none", False
        note = "Rules and vision both see no setup. No trade."
    elif rule != "NONE" and vision == rule and pattern_match is not False:
        verdict, conviction, disagreement = "SIGNAL", "full", False
        note = "Rules and vision agree. Full conviction (still not a profit guarantee)."
    elif rule != "NONE" and vision == "NONE":
        verdict, conviction, disagreement = "SIGNAL_FLAGGED", "rules_only", False
        note = "Rules signal without vision confirmation. Flag must be shown."
    elif rule == "NONE" and vision != "NONE":
        verdict, conviction, disagreement = "NO_TRADE", "vision_only", True
        note = "Vision alone never trades. Disagreement journaled."
    else:
        verdict, conviction, disagreement = "NO_TRADE", "conflict", True
        note = "Rules and vision disagree. No trade. Disagreement journaled."
    return {"verdict": verdict, "conviction": conviction,
            "rule_direction": rule, "vision_direction": vision,
            "rule_pattern": rule_pattern, "vision_pattern": vision_pattern,
            "pattern_match": pattern_match, "disagreement": disagreement,
            "note": note}


def vision_check(symbol="BTCUSDT", timeframe="4h", vision_direction="NONE",
                 vision_pattern=None, vision_confidence=None):
    """Run rule detection, then apply the vision matrix with the host
    agent model's own reading of the annotated chart frame. Disagreements
    are written to the journal so they can be learned from."""
    result = analyze_patterns(symbol, timeframe)
    confirmed = [p for p in result["patterns"] if p["status"] == "confirmed"]
    rule_direction = confirmed[0]["direction"] if confirmed else "NONE"
    rule_pattern = confirmed[0]["pattern"] if confirmed else None
    matrix = vision_cross_check(rule_direction, vision_direction,
                                rule_pattern, vision_pattern)
    entry = {"kind": "vision_check", "symbol": result["symbol"],
             "timeframe": timeframe, "vision_confidence": vision_confidence,
             "frame_path": result["frame_path"], **matrix}
    journaled = None
    if matrix["disagreement"]:
        journaled = journal("record", entry)["recorded"]["id"]
    lines = [f"ANGLEFORGE VISION CHECK — {result['symbol']} {timeframe}",
             f"Rules: {rule_direction}"
             + (f" ({rule_pattern})" if rule_pattern else " (no confirmed pattern)"),
             f"Vision: {matrix['vision_direction']}"
             + (f" ({vision_pattern})" if vision_pattern else ""),
             f"Verdict: {matrix['verdict']} | conviction: {matrix['conviction']}",
             matrix["note"],
             f"Annotated frame: {result['frame_path']}"]
    if journaled:
        lines.append(f"Disagreement journaled as entry #{journaled}.")
    lines.append("Analysis only — no trade is placed, profit is never guaranteed.")
    return {**matrix, "symbol": result["symbol"], "timeframe": timeframe,
            "frame_path": result["frame_path"], "journal_entry_id": journaled,
            "card": "\n".join(lines)}


# ---------------------------------------------------------------- MCP server
TOOLS = [
    {"name": "analyze_market",
     "description": "Live market-angle analysis: trend angle/slope, EMA 9/21/50, RSI, ATR, VWAP, "
                    "volume trend/spike, support/resistance, direction bias, entry window in "
                    "minutes, invalidation/stop, target and risk. Analysis only, never trades.",
     "inputSchema": {"type": "object", "properties": {
         "symbol": {"type": "string", "default": "BTCUSDT"},
         "timeframe": {"type": "string", "default": "15m",
                       "enum": sorted(INTERVAL_MINUTES)}}}},
    {"name": "watch_screen",
     "description": "Capture the real local screen (macOS/Linux/Windows) so the host agent model "
                    "can see the live chart, plus run live-data analysis. If no display exists, "
                    "returns an honest error and a rendered live chart frame instead.",
     "inputSchema": {"type": "object", "properties": {
         "symbol": {"type": "string", "default": "BTCUSDT"},
         "timeframe": {"type": "string", "default": "15m"}}}},
    {"name": "trade_plan",
     "description": "Analysis plus position sizing from account size and risk percent. "
                    "Plan only — AngleForge never places orders.",
     "inputSchema": {"type": "object", "properties": {
         "symbol": {"type": "string", "default": "BTCUSDT"},
         "timeframe": {"type": "string", "default": "15m"},
         "account_size": {"type": "number", "default": 1000},
         "risk_pct": {"type": "number", "default": 0.5}}}},
    {"name": "journal",
     "description": "Record a signal, note its outcome (win/loss + lesson), or list past signals "
                    "with win/loss counts so mistakes get fixed instead of repeated.",
     "inputSchema": {"type": "object", "properties": {
         "action": {"type": "string", "enum": ["record", "outcome", "list", "learn"], "default": "list"},
         "entry": {"type": "object"},
         "outcome": {"type": "string"},
         "entry_id": {"type": "integer"}}}},
    {"name": "scan_market",
     "description": "Rank several symbols by angle quality, volume, bias and reward:risk. "
                    "Default BTC, ETH, SOL, BNB, XRP. Analysis only.",
     "inputSchema": {"type": "object", "properties": {
         "symbols": {"type": "array", "items": {"type": "string"}},
         "timeframe": {"type": "string", "default": "15m"}}}},
    {"name": "confluence",
     "description": "Multi-timeframe agreement score across 5m, 15m, 1h and 4h with fixed weights.",
     "inputSchema": {"type": "object", "properties": {
         "symbol": {"type": "string", "default": "BTCUSDT"},
         "timeframes": {"type": "array", "items": {"type": "string"}}}}},
    {"name": "backtest",
     "description": "Fixed-rule historical backtest on Binance candles: next-candle entry, "
                    "fees and slippage both sides, win rate, average R, drawdown. "
                    "Honest results only; no parameter optimisation.",
     "inputSchema": {"type": "object", "properties": {
         "symbol": {"type": "string", "default": "BTCUSDT"},
         "timeframe": {"type": "string", "default": "15m"},
         "total_candles": {"type": "integer", "default": 1000}}}},
    {"name": "watch_alerts",
     "description": "Check the market repeatedly and alert/journal when bias changes, a strong "
                    "angle forms, price reaches the entry zone, or volume spikes.",
     "inputSchema": {"type": "object", "properties": {
         "symbol": {"type": "string", "default": "BTCUSDT"},
         "timeframe": {"type": "string", "default": "15m"},
         "interval_seconds": {"type": "number", "default": 60},
         "checks": {"type": "integer", "default": 1}}}},
    {"name": "watch_screen_loop",
     "description": "Capture repeated screen frames, detect changed frames by hash, OCR symbol/price "
                    "where tesseract exists, and analyse beside each frame.",
     "inputSchema": {"type": "object", "properties": {
         "symbol": {"type": "string", "default": "BTCUSDT"},
         "timeframe": {"type": "string", "default": "15m"},
         "interval_seconds": {"type": "number", "default": 5},
         "checks": {"type": "integer", "default": 3},
         "region": {"type": "array", "items": {"type": "integer"}}}}},
    {"name": "risk_check",
     "description": "Position size, margin and rough liquidation estimate with leverage warnings. "
                    "Warning maths only; never places a trade.",
     "inputSchema": {"type": "object", "properties": {
         "entry": {"type": "number"}, "stop": {"type": "number"},
         "target": {"type": "number"}, "account_size": {"type": "number", "default": 1000},
         "risk_pct": {"type": "number", "default": 0.5},
         "leverage": {"type": "number", "default": 1},
         "side": {"type": "string", "enum": ["LONG", "SHORT"], "default": "LONG"}},
         "required": ["entry", "stop"]}},
    {"name": "execute_command",
     "description": "Skydive/Freefall-style chart control from voice/text: scroll, zoom, "
                    "next timeframe, open symbol, click, type, analyze. Instant grammar, "
                    "dry-run by default, live action needs confirm=true. Never places trades.",
     "inputSchema": {"type": "object", "properties": {
         "command": {"type": "string"}, "dry_run": {"type": "boolean", "default": True},
         "confirm": {"type": "boolean", "default": False},
         "symbol": {"type": "string", "default": "BTCUSDT"},
         "timeframe": {"type": "string", "default": "15m"}},
         "required": ["command"]}},
    {"name": "screen_stream",
     "description": "Live screen frame stream with changed-region detection (hash + diff bbox) "
                    "and OCR symbol/price where tesseract exists, plus live-data analysis.",
     "inputSchema": {"type": "object", "properties": {
         "symbol": {"type": "string", "default": "BTCUSDT"},
         "timeframe": {"type": "string", "default": "15m"},
         "interval_seconds": {"type": "number", "default": 2},
         "checks": {"type": "integer", "default": 3},
         "region": {"type": "array", "items": {"type": "integer"}}}}},
    {"name": "paper_record",
     "description": "Record a live signal (direction, entry window, stop, target, time) for "
                    "forward/paper confirmation. No trade is placed.",
     "inputSchema": {"type": "object", "properties": {
         "symbol": {"type": "string", "default": "BTCUSDT"},
         "timeframe": {"type": "string", "default": "15m"},
         "horizon_minutes": {"type": "integer", "default": 240}}}},
    {"name": "paper_check",
     "description": "Check recorded paper signals against live price: did target or stop "
                    "come first, and in how many minutes?",
     "inputSchema": {"type": "object", "properties": {
         "paper_id": {"type": "integer"}}}},
    {"name": "analyze_patterns",
     "description": "Trader view: market structure (HH/HL bullish, LH/LL bearish, BOS, "
                    "liquidity sweep) + chart patterns (triangles, wedges, flags, double "
                    "top/bottom, head & shoulders, S/R flip) with entry, invalidation, "
                    "measured-move target, plus an annotated chart frame for agent vision "
                    "cross-check. Analysis only, never trades.",
     "inputSchema": {"type": "object", "properties": {
         "symbol": {"type": "string", "default": "BTCUSDT"},
         "timeframe": {"type": "string", "default": "4h"}}}},
    {"name": "vision_check",
     "description": "Vision cross-check matrix: rule-based pattern verdict first, then the "
                    "host agent model's own chart reading (vision_direction/pattern) is "
                    "checked against it. Both agree = full conviction, rules alone = "
                    "flagged signal, vision alone or any disagreement = no trade, and "
                    "disagreements are journaled. Analysis only, never trades.",
     "inputSchema": {"type": "object", "properties": {
         "symbol": {"type": "string", "default": "BTCUSDT"},
         "timeframe": {"type": "string", "default": "4h"},
         "vision_direction": {"type": "string", "enum": ["LONG", "SHORT", "NONE"],
                              "default": "NONE"},
         "vision_pattern": {"type": "string"},
         "vision_confidence": {"type": "number"}}}},
]

HANDLERS = {
    "analyze_market": lambda a: analyze_market(a.get("symbol", "BTCUSDT"),
                                               a.get("timeframe", "15m")),
    "watch_screen": lambda a: watch_screen(a.get("symbol", "BTCUSDT"),
                                           a.get("timeframe", "15m")),
    "trade_plan": lambda a: trade_plan(a.get("symbol", "BTCUSDT"), a.get("timeframe", "15m"),
                                       float(a.get("account_size", 1000)),
                                       float(a.get("risk_pct", 0.5))),
    "journal": lambda a: journal(a.get("action", "list"), a.get("entry"),
                                 a.get("outcome"), a.get("entry_id")),
    "scan_market": lambda a: scan_market(a.get("symbols"), a.get("timeframe", "15m")),
    "confluence": lambda a: confluence(a.get("symbol", "BTCUSDT"), a.get("timeframes")),
    "backtest": lambda a: backtest(a.get("symbol", "BTCUSDT"), a.get("timeframe", "15m"),
                                   int(a.get("total_candles", 1000))),
    "watch_alerts": lambda a: watch_alerts(a.get("symbol", "BTCUSDT"),
                                           a.get("timeframe", "15m"),
                                           float(a.get("interval_seconds", 60)),
                                           int(a.get("checks", 1))),
    "watch_screen_loop": lambda a: watch_screen_loop(
        a.get("symbol", "BTCUSDT"), a.get("timeframe", "15m"),
        float(a.get("interval_seconds", 5)), int(a.get("checks", 3)), a.get("region")),
    "risk_check": lambda a: risk_check(a["entry"], a["stop"], a.get("target"),
                                       float(a.get("account_size", 1000)),
                                       float(a.get("risk_pct", 0.5)),
                                       float(a.get("leverage", 1)), a.get("side", "LONG")),
    "execute_command": lambda a: execute_command(
        a["command"], bool(a.get("dry_run", True)), bool(a.get("confirm", False)),
        a.get("symbol", "BTCUSDT"), a.get("timeframe", "15m")),
    "screen_stream": lambda a: screen_stream(
        a.get("symbol", "BTCUSDT"), a.get("timeframe", "15m"),
        float(a.get("interval_seconds", 2)), int(a.get("checks", 3)), a.get("region")),
    "paper_record": lambda a: paper_record(a.get("symbol", "BTCUSDT"),
                                           a.get("timeframe", "15m"),
                                           int(a.get("horizon_minutes", 240))),
    "paper_check": lambda a: paper_check(a.get("paper_id")),
    "analyze_patterns": lambda a: analyze_patterns(a.get("symbol", "BTCUSDT"),
                                                   a.get("timeframe", "4h")),
    "vision_check": lambda a: vision_check(a.get("symbol", "BTCUSDT"),
                                           a.get("timeframe", "4h"),
                                           a.get("vision_direction", "NONE"),
                                           a.get("vision_pattern"),
                                           a.get("vision_confidence")),
}


def handle_request(req):
    method = req.get("method", "")
    req_id = req.get("id")
    params = req.get("params") or {}
    if req_id is None:  # notification
        return None
    try:
        if method in ("initialize", "server/discover"):
            result = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "angleforge", "version": VERSION}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            name = params.get("name")
            if name not in HANDLERS:
                raise ValueError(f"Unknown tool {name!r}")
            out = HANDLERS[name](params.get("arguments") or {})
            text = out.get("card") or json.dumps(out, indent=2, default=str)
            result = {"content": [{"type": "text", "text": text}],
                      "structuredContent": out, "isError": False}
        else:
            return {"jsonrpc": "2.0", "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"}}
        return {"jsonrpc": "2.0", "id": req_id, "result": result}
    except Exception as exc:
        return {"jsonrpc": "2.0", "id": req_id,
                "result": {"content": [{"type": "text", "text": f"AngleForge error: {exc}"}],
                           "isError": True}}


def serve():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = handle_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, default=str) + "\n")
            sys.stdout.flush()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] == "serve":
        serve()
        return 0
    cmd = argv[0]
    symbol = argv[1] if len(argv) > 1 else "BTCUSDT"
    timeframe = argv[2] if len(argv) > 2 else "15m"
    try:
        if cmd == "analyze":
            print(analyze_market(symbol, timeframe)["card"])
        elif cmd == "scan":
            symbols = symbol.split(",") if len(argv) > 1 else None
            print(scan_market(symbols, timeframe)["card"])
        elif cmd == "confluence":
            print(confluence(symbol)["card"])
        elif cmd == "backtest":
            total = int(argv[3]) if len(argv) > 3 else 1000
            print(backtest(symbol, timeframe, total)["card"])
        elif cmd == "alerts":
            interval = float(argv[3]) if len(argv) > 3 else 60
            checks = int(argv[4]) if len(argv) > 4 else 1
            print(watch_alerts(symbol, timeframe, interval, checks)["card"])
        elif cmd == "risk":
            # risk ENTRY STOP [TARGET] [ACCOUNT] [RISK%] [LEVERAGE] [SIDE]
            entry, stop = float(argv[1]), float(argv[2])
            target = float(argv[3]) if len(argv) > 3 else None
            account = float(argv[4]) if len(argv) > 4 else 1000
            risk = float(argv[5]) if len(argv) > 5 else 1.0
            leverage = float(argv[6]) if len(argv) > 6 else 1
            side = argv[7] if len(argv) > 7 else "LONG"
            print(risk_check(entry, stop, target, account, risk, leverage, side)["card"])
        elif cmd == "plan":
            account = float(argv[3]) if len(argv) > 3 else 1000
            risk = float(argv[4]) if len(argv) > 4 else 1.0
            print(trade_plan(symbol, timeframe, account, risk)["card"])
        elif cmd == "watch":
            out = watch_screen(symbol, timeframe)
            print(json.dumps({k: v for k, v in out.items() if k != "analysis"}, indent=2))
            print(out["analysis"]["card"])
        elif cmd == "watch-loop":
            interval = float(argv[3]) if len(argv) > 3 else 5
            checks = int(argv[4]) if len(argv) > 4 else 3
            print(watch_screen_loop(symbol, timeframe, interval, checks)["card"])
        elif cmd == "command":
            # command "scroll down" [--live]  (live also needs --confirm)
            text = argv[1] if len(argv) > 1 else ""
            live = "--live" in argv and "--confirm" in argv
            out = execute_command(text, dry_run=not live, confirm=live)
            print(out.get("card") or json.dumps(out, indent=2, default=str))
        elif cmd == "stream":
            interval = float(argv[3]) if len(argv) > 3 else 2
            checks = int(argv[4]) if len(argv) > 4 else 3
            print(screen_stream(symbol, timeframe, interval, checks)["card"])
        elif cmd == "paper":
            horizon = int(argv[3]) if len(argv) > 3 else 240
            print(paper_record(symbol, timeframe, horizon)["card"])
        elif cmd == "paper-check":
            print(paper_check()["card"])
        elif cmd == "journal":
            action = argv[1] if len(argv) > 1 else "list"
            out = journal(action)
            print(out.get("card") or json.dumps(out, indent=2))
        else:
            print("Usage: angleforge.py [serve] | analyze [SYMBOL] [TF] | "
                  "scan [SYM,SYM] [TF] | confluence [SYMBOL] | backtest [SYMBOL] [TF] [CANDLES] | "
                  "alerts [SYMBOL] [TF] [SECONDS] [CHECKS] | "
                  "risk ENTRY STOP [TARGET] [ACCOUNT] [RISK%] [LEVERAGE] [SIDE] | "
                  "plan [SYMBOL] [TF] [ACCOUNT] [RISK%] | watch [SYMBOL] [TF] | "
                  "watch-loop [SYMBOL] [TF] [SECONDS] [CHECKS] | journal [list|learn]",
                  file=sys.stderr)
            return 2
    except (ValueError, RuntimeError, IndexError) as exc:
        print(f"AngleForge error: {exc}", file=sys.stderr)
        return 1
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
