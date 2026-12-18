"""AngleForge signal lab — walk-forward strategy research, honest edition.

Rules are PREDECLARED variants. They are compared ONLY on the train half.
The chosen rule is then run ONCE on the test half (out-of-sample) and once
on unseen symbols. Test results are never used to tune and re-run.

Costs: 0.10% fee + 0.05% slippage per side (market), limit entry pays
0.10% fee and no slippage (conservative: spot maker fee is still 0.10%).
Same-candle stop+target -> stop first. Non-overlapping trades per symbol.
"""
import json, math, os, sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import angleforge as af

CACHE = Path("/tmp/angleforge-lab-cache")
CACHE.mkdir(exist_ok=True)
FEE, SLIP = 0.0010, 0.0005


def get_candles(symbol, tf, total=5000):
    path = CACHE / f"{symbol}-{tf}-{total}.json"
    if path.exists():
        return json.loads(path.read_text())
    if total <= 5000:
        candles = af.fetch_history(symbol, tf, total)
    else:
        batches, end_time = [], None
        while sum(len(b) for b in batches) < total:
            batch = af.fetch_klines(symbol, tf, 1000, end_time=end_time, min_candles=1)
            if not batch:
                break
            batches.append(batch)
            end_time = batch[0]["open_time"] - 1
        by_time = {c["open_time"]: c for b in batches for c in b}
        candles = [by_time[t] for t in sorted(by_time)][-total:]
    path.write_text(json.dumps(candles))
    return candles


def ema_series(values, period):
    k = 2 / (period + 1)
    out, prev = [], None
    for i, v in enumerate(values):
        if i < period - 1:
            out.append(None)
        elif prev is None:
            prev = sum(values[:period]) / period
            out.append(prev)
        else:
            prev = v * k + prev * (1 - k)
            out.append(prev)
    return out


def rsi_series(closes, period=14):
    out = [None] * len(closes)
    if len(closes) <= period:
        return out
    gains = [max(closes[i] - closes[i-1], 0) for i in range(1, period + 1)]
    losses = [max(closes[i-1] - closes[i], 0) for i in range(1, period + 1)]
    ag, al = sum(gains) / period, sum(losses) / period
    out[period] = 100 - 100 / (1 + ag / al) if al else 100.0
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i-1]
        ag = (ag * (period - 1) + max(d, 0)) / period
        al = (al * (period - 1) + max(-d, 0)) / period
        out[i] = 100 - 100 / (1 + ag / al) if al else 100.0
    return out


def atr_series(candles, period=14):
    out = [None] * len(candles)
    trs = []
    for i, c in enumerate(candles):
        if i == 0:
            trs.append(c["high"] - c["low"])
        else:
            pc = candles[i-1]["close"]
            trs.append(max(c["high"] - c["low"], abs(c["high"] - pc), abs(c["low"] - pc)))
    if len(trs) <= period:
        return out
    prev = sum(trs[1:period + 1]) / period
    out[period] = prev
    for i in range(period + 1, len(candles)):
        prev = (prev * (period - 1) + trs[i]) / period
        out[i] = prev
    return out


def adx_series(candles, period=14):
    n = len(candles)
    out = [None] * n
    if n <= 2 * period:
        return out
    trs, pdm, mdm = [], [], []
    for i in range(1, n):
        h, l, ph, pl, pc = (candles[i]["high"], candles[i]["low"],
                            candles[i-1]["high"], candles[i-1]["low"], candles[i-1]["close"])
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        up, dn = h - ph, pl - l
        pdm.append(up if up > dn and up > 0 else 0.0)
        mdm.append(dn if dn > up and dn > 0 else 0.0)
    def smooth(vals):
        res, s = [None] * len(vals), sum(vals[:period])
        res[period - 1] = s
        for i in range(period, len(vals)):
            s = s - s / period + vals[i]
            res[i] = s
        return res
    str_, sp, sm = smooth(trs), smooth(pdm), smooth(mdm)
    dx = []
    for i in range(len(trs)):
        if str_[i]:
            pdi, mdi = 100 * sp[i] / str_[i], 100 * sm[i] / str_[i]
            dx.append(100 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) else 0.0)
        else:
            dx.append(None)
    vals = [d for d in dx if d is not None]
    if len(vals) < period:
        return out
    prev = sum(vals[:period]) / period
    start = dx.index(vals[0]) + period - 1
    if start + 1 < n:
        out[start + 1] = prev
    for i in range(start + 1, len(dx)):
        if dx[i] is None:
            continue
        prev = (prev * (period - 1) + dx[i]) / period
        if i + 1 < n:
            out[i + 1] = prev
    return out


class Series:
    def __init__(self, candles):
        self.c = candles
        closes = [x["close"] for x in candles]
        self.close = closes
        self.e9 = ema_series(closes, 9)
        self.e21 = ema_series(closes, 21)
        self.e50 = ema_series(closes, 50)
        self.e200 = ema_series(closes, 200)
        self.rsi = rsi_series(closes)
        self.atr = atr_series(candles)
        self.adx = adx_series(candles)
        vols = [x["volume"] for x in candles]
        self.vol_avg20 = [None] * len(vols)
        for i in range(20, len(vols)):
            self.vol_avg20[i] = sum(vols[i-20:i]) / 20


def simulate(candles, signals, horizon=96):
    """signals: list of dicts i, direction, entry_type market|limit, limit_price,
    stop, target. Entry fills: market next open; limit if touched within
    signal['fill_window'] candles (default 12), else cancelled (no trade)."""
    trades, busy_until = [], -1
    for s in sorted(signals, key=lambda x: x["i"]):
        i, d = s["i"], s["direction"]
        if i <= busy_until or i + 1 >= len(candles):
            continue
        if s["entry_type"] == "market":
            fill_i, entry = i + 1, candles[i + 1]["open"]
            entry_cost = FEE + SLIP
        else:
            fill_i, entry = None, s["limit_price"]
            for j in range(i + 1, min(i + 1 + s.get("fill_window", 12), len(candles))):
                c = candles[j]
                if (d > 0 and c["low"] <= entry) or (d < 0 and c["high"] >= entry):
                    fill_i = j
                    break
            if fill_i is None:
                continue
            entry_cost = FEE  # maker, no slippage (conservative fee kept)
        risk = abs(entry - s["stop"])
        if risk <= 0:
            continue
        stop, target = s["stop"], s["target"]
        # stop/target were anchored to signal price; re-anchor distances to fill
        stop = entry - d * abs(s["signal_price"] - s["stop"]) if s["entry_type"] == "market" else s["stop"]
        target = entry + d * abs(s["target"] - s["signal_price"]) if s["entry_type"] == "market" else s["target"]
        risk = abs(entry - stop)
        if risk <= 0:
            continue
        exit_price, exit_i, outcome = None, min(fill_i + horizon, len(candles) - 1), "timeout"
        for j in range(fill_i, min(fill_i + horizon, len(candles))):
            c = candles[j]
            hit_stop = c["low"] <= stop if d > 0 else c["high"] >= stop
            hit_tgt = c["high"] >= target if d > 0 else c["low"] <= target
            # On the fill candle a limit entry happens intrabar; counting a
            # same-candle stop is conservative, target same candle ignored.
            if hit_stop:
                exit_price, exit_i, outcome = stop, j, "stop"
                break
            if hit_tgt and j > fill_i:
                exit_price, exit_i, outcome = target, j, "target"
                break
        if exit_price is None:
            exit_price = candles[exit_i]["close"]
        gross_r = d * (exit_price - entry) / risk
        cost_r = (entry_cost + FEE + SLIP) * entry / risk
        trades.append({
            "signal_time": candles[i]["close_time"], "fill_time": candles[fill_i]["open_time"],
            "direction": "LONG" if d > 0 else "SHORT", "entry": entry, "stop": stop,
            "target": target, "exit": exit_price, "outcome": outcome,
            "gross_r": round(gross_r, 3), "cost_r": round(cost_r, 3),
            "net_r": round(gross_r - cost_r, 3), "candles_held": exit_i - fill_i,
            "variant": s.get("variant", "")})
        busy_until = exit_i
    return trades


def summarize(trades, label, days):
    wins = [t for t in trades if t["net_r"] > 0]
    losses = [t for t in trades if t["net_r"] <= 0]
    equity = peak = max_dd = 0.0
    streak = best = worst = 0
    for t in trades:
        equity += t["net_r"]
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
        streak = streak + 1 if t["net_r"] > 0 else streak - 1 if streak < 0 else -1
        if t["net_r"] > 0 and streak < 0:
            streak = 1
        best, worst = max(best, streak), min(worst, streak)
    per_day = {}
    for t in trades:
        day = datetime.fromtimestamp(t["signal_time"] / 1000, tz=timezone.utc).date().isoformat()
        per_day[day] = per_day.get(day, 0) + 1
    zero_days = max(0, int(round(days)) - len(per_day))
    return {
        "label": label, "trades": len(trades), "wins": len(wins), "losses": len(losses),
        "win_rate_pct": round(len(wins) / len(trades) * 100, 1) if trades else None,
        "avg_r": round(sum(t["net_r"] for t in trades) / len(trades), 3) if trades else None,
        "total_r": round(sum(t["net_r"] for t in trades), 2),
        "max_drawdown_r": round(max_dd, 2),
        "profit_factor": round(sum(t["net_r"] for t in wins) / abs(sum(t["net_r"] for t in losses)), 3) if losses and sum(t["net_r"] for t in losses) else None,
        "days": round(days, 1), "signals_per_day": round(len(trades) / days, 2) if days else None,
        "zero_signal_days": zero_days,
        "zero_signal_days_pct": round(zero_days / days * 100, 1) if days else None,
        "best_streak": best, "worst_streak": worst,
    }


# ------------------------------------------------------------- variants
# All variants share the quality gate: cost <= 0.20R, R:R >= 1.8, ADX and
# volume confluence where stated. Direction only with EMA200 regime.

def gate_ok(price, risk, reward):
    if risk <= 0 or reward / risk < 1.8:
        return False
    return (0.003 * price / risk) <= 0.20


def variant_pullback_limit(S, start, end, adx_min=20, vol_min=0.0, session=False):
    """Trend pullback: EMA200 regime + EMA50 trend, price pulls back near
    EMA21, limit entry at EMA21, stop 1.2 ATR beyond, target 2R."""
    sigs = []
    for i in range(max(start, 210), end):
        c, price = S.c[i], S.close[i]
        if None in (S.e21[i], S.e50[i], S.e200[i], S.atr[i], S.adx[i], S.rsi[i]):
            continue
        if S.adx[i] < adx_min:
            continue
        if session:
            hour = datetime.fromtimestamp(c["open_time"] / 1000, tz=timezone.utc).hour
            if not (7 <= hour < 21):
                continue
        if vol_min and S.vol_avg20[i] and c["volume"] < vol_min * S.vol_avg20[i]:
            continue
        atr = S.atr[i]
        for d in (1, -1):
            trend = (price > S.e200[i] and S.e50[i] > S.e200[i]) if d > 0 else \
                    (price < S.e200[i] and S.e50[i] < S.e200[i])
            if not trend:
                continue
            # pullback: price within 0.35 ATR above EMA21 (long) after being
            # extended, RSI cooled but not broken
            dist = (price - S.e21[i]) / atr * d
            if not (-0.1 <= dist <= 0.45):
                continue
            if d > 0 and not (40 <= S.rsi[i] <= 62):
                continue
            if d < 0 and not (38 <= S.rsi[i] <= 60):
                continue
            entry = S.e21[i]
            stop = entry - d * 1.2 * atr
            risk = abs(entry - stop)
            target = entry + d * 2.0 * risk
            if gate_ok(entry, risk, abs(target - entry)):
                sigs.append({"i": i, "direction": d, "entry_type": "limit",
                             "limit_price": entry, "stop": stop, "target": target,
                             "signal_price": price, "fill_window": 8,
                             "variant": "pullback_limit"})
    return sigs


def variant_breakout_retest(S, start, end, adx_min=22):
    """Breakout of 40-candle swing with volume, limit retest of the level."""
    sigs = []
    for i in range(max(start, 210), end):
        c, price = S.c[i], S.close[i]
        if None in (S.e200[i], S.atr[i], S.adx[i]) or S.adx[i] < adx_min:
            continue
        prior = S.c[i-40:i]
        hi = max(x["high"] for x in prior)
        lo = min(x["low"] for x in prior)
        vol_ok = S.vol_avg20[i] and c["volume"] >= 1.5 * S.vol_avg20[i]
        if not vol_ok:
            continue
        atr = S.atr[i]
        for d, level, broke in ((1, hi, price > hi and price > S.e200[i]),
                                (-1, lo, price < lo and price < S.e200[i])):
            if not broke:
                continue
            entry = level
            stop = entry - d * 1.0 * atr
            risk = abs(entry - stop)
            target = entry + d * 2.0 * risk
            if gate_ok(entry, risk, abs(target - entry)):
                sigs.append({"i": i, "direction": d, "entry_type": "limit",
                             "limit_price": entry, "stop": stop, "target": target,
                             "signal_price": price, "fill_window": 12,
                             "variant": "breakout_retest"})
    return sigs


def variant_htf_pullback(S, start, end):
    """Higher-timeframe only flavour on the same series: EMA200 regime is the
    HTF proxy, trigger = bullish/bearish engulfing after pullback to EMA21,
    market entry next open, stop beyond trigger candle, target 2R."""
    sigs = []
    for i in range(max(start, 210), end):
        c, p, price = S.c[i], S.c[i-1], S.close[i]
        if None in (S.e21[i], S.e200[i], S.atr[i], S.adx[i]) or S.adx[i] < 20:
            continue
        atr = S.atr[i]
        bull_engulf = c["close"] > c["open"] and p["close"] < p["open"] and \
            c["close"] >= p["open"] and c["open"] <= p["close"]
        bear_engulf = c["close"] < c["open"] and p["close"] > p["open"] and \
            c["close"] <= p["open"] and c["open"] >= p["close"]
        for d, trig in ((1, bull_engulf), (-1, bear_engulf)):
            regime = price > S.e200[i] if d > 0 else price < S.e200[i]
            near = abs(price - S.e21[i]) <= 0.8 * atr
            if not (trig and regime and near):
                continue
            stop = (min(c["low"], p["low"]) - 0.15 * atr) if d > 0 else \
                   (max(c["high"], p["high"]) + 0.15 * atr)
            risk = abs(price - stop)
            if risk < 0.6 * atr or risk > 1.8 * atr:
                continue
            target = price + d * 2.0 * risk
            if gate_ok(price, risk, abs(target - price)):
                sigs.append({"i": i, "direction": d, "entry_type": "market",
                             "stop": stop, "target": target, "signal_price": price,
                             "variant": "htf_engulfing"})
    return sigs


def variant_high_confidence(S, start, end):
    """the house rule: signal only when every gate passes together.
    Two predeclared setups, both with regime + ADX + volume + cost + R:R gates:
    breakout-retest (ADX>=22, volume>=1.5x) and trend pullback limit
    (ADX>=25, volume>=1.0x). Anything else = no trade."""
    sigs = variant_breakout_retest(S, start, end)
    sigs += variant_pullback_limit(S, start, end, adx_min=25, vol_min=1.0)
    for s in sigs:
        s["variant"] = "high_confidence:" + s["variant"]
    return sigs


VARIANTS = {
    "high_confidence": variant_high_confidence,
    "pullback_limit": lambda S, a, b: variant_pullback_limit(S, a, b),
    "pullback_adx25_vol": lambda S, a, b: variant_pullback_limit(S, a, b, adx_min=25, vol_min=1.0),
    "pullback_session": lambda S, a, b: variant_pullback_limit(S, a, b, session=True),
    "breakout_retest": variant_breakout_retest,
    "htf_engulfing": variant_htf_pullback,
}


def run_variant(name, datasets, start_frac, end_frac, horizon=96):
    all_trades, days = [], 0.0
    for symbol, candles in datasets.items():
        S = Series(candles)
        n = len(candles)
        a, b = int(n * start_frac), int(n * end_frac)
        sigs = VARIANTS[name](S, a, b)
        trades = simulate(candles, sigs, horizon=horizon)
        for t in trades:
            t["symbol"] = symbol
        all_trades += trades
        if b > a:
            days += (candles[b-1]["close_time"] - candles[a]["open_time"]) / 86400000
    all_trades.sort(key=lambda t: t["signal_time"])
    # signals/day across the universe: calendar days, not symbol-days
    cal_days = days / max(1, len(datasets))
    return all_trades, summarize(all_trades, name, cal_days)


if __name__ == "__main__":
    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "ADAUSDT", "DOGEUSDT", "LINKUSDT"]
    tf = sys.argv[1] if len(sys.argv) > 1 else "1h"
    total = int(sys.argv[2]) if len(sys.argv) > 2 else 5000
    data = {s: get_candles(s, tf, total) for s in symbols}
    for s, c in data.items():
        print(s, len(c), datetime.fromtimestamp(c[0]["open_time"]/1000, tz=timezone.utc).date(),
              "->", datetime.fromtimestamp(c[-1]["close_time"]/1000, tz=timezone.utc).date())
    print("\n=== TRAIN (first 50%) ===")
    for name in VARIANTS:
        trades, summ = run_variant(name, data, 0.0, 0.5)
        print(json.dumps(summ))


# --- Astra-informed breakout refinements (train-only comparison) ---
def slope_at(S, i, window=20):
    closes = S.close[max(0, i-window+1):i+1]
    if len(closes) < window:
        return 0.0
    xs = list(range(window)); mx = sum(xs)/window; my = sum(closes)/window
    den = sum((x-mx)**2 for x in xs)
    slope = sum((x-mx)*(y-my) for x, y in zip(xs, closes))/den if den else 0.0
    return slope / closes[-1] * 100 if closes[-1] else 0.0

def variant_breakout_astra(S, start, end, score_min=70, target_r=2.0, adx_min=22):
    sigs = []
    for i in range(max(start, 210), end):
        c, price = S.c[i], S.close[i]
        if None in (S.e200[i], S.atr[i], S.adx[i]) or S.adx[i] < adx_min:
            continue
        prior = S.c[i-40:i]
        hi = max(x["high"] for x in prior); lo = min(x["low"] for x in prior)
        if not (S.vol_avg20[i] and c["volume"] >= 1.5 * S.vol_avg20[i]):
            continue
        atr = S.atr[i]
        vol_ratio = c["volume"] / S.vol_avg20[i]
        for d, level, broke in ((1, hi, price > hi and price > S.e200[i]),
                                (-1, lo, price < lo and price < S.e200[i])):
            if not broke:
                continue
            slopes = [slope_at(S, i-k) * d for k in range(3)]
            angle_ok = all(s >= 0.03 for s in slopes)  # sustained, ~13deg+ proxy
            # Astra confluence: 0.35 angle + 0.30 volume + 0.20 structure + 0.15 timing
            angle_score = min(100, max(0, slopes[0] / 0.08 * 100)) if angle_ok else 20
            vol_score = min(100, vol_ratio / 2.5 * 100)
            struct_score = 80 if S.adx[i] >= 25 else 60
            timing_score = 80  # fresh breakout bar, closed-bar signal
            score = 0.35*angle_score + 0.30*vol_score + 0.20*struct_score + 0.15*timing_score
            if score < score_min:
                continue
            entry = level
            stop = entry - d * 1.0 * atr
            risk = abs(entry - stop)
            target = entry + d * target_r * risk
            if gate_ok(entry, risk, abs(target - entry)):
                sigs.append({"i": i, "direction": d, "entry_type": "limit",
                             "limit_price": entry, "stop": stop, "target": target,
                             "signal_price": price, "fill_window": 12,
                             "variant": "breakout_astra", "score": round(score,1)})
    return sigs

VARIANTS["breakout_astra70"] = lambda S,a,b: variant_breakout_astra(S,a,b,70,2.0)
VARIANTS["breakout_astra60"] = lambda S,a,b: variant_breakout_astra(S,a,b,60,2.0)
VARIANTS["breakout_astra70_t15"] = lambda S,a,b: variant_breakout_astra(S,a,b,70,1.5)
VARIANTS["breakout_adx25"] = lambda S,a,b: variant_breakout_retest(S,a,b,adx_min=25)

def variant_breakout_long_only(S, start, end):
    return [s for s in variant_breakout_astra(S, start, end, 70, 2.0) if s["direction"] > 0]

def variant_mean_reversion(S, start, end):
    """Range regime only (ADX<18): RSI extreme + price stretched from EMA21,
    limit entry toward EMA21, stop 1 ATR, target EMA21 side 1.8R min gate."""
    sigs = []
    for i in range(max(start, 210), end):
        c, price = S.c[i], S.close[i]
        if None in (S.e21[i], S.atr[i], S.adx[i], S.rsi[i]) or S.adx[i] >= 18:
            continue
        atr = S.atr[i]
        for d in (1, -1):
            stretch = (S.e21[i] - price) / atr * d
            rsi_ok = S.rsi[i] < 30 if d > 0 else S.rsi[i] > 70
            if stretch < 1.2 or not rsi_ok:
                continue
            entry = price
            stop = entry - d * 1.0 * atr
            risk = abs(entry - stop)
            target = entry + d * 1.8 * risk
            if gate_ok(entry, risk, abs(target - entry)):
                sigs.append({"i": i, "direction": d, "entry_type": "market",
                             "stop": stop, "target": target, "signal_price": price,
                             "variant": "mean_reversion"})
    return sigs

VARIANTS["breakout_long_only"] = variant_breakout_long_only
VARIANTS["mean_reversion"] = variant_mean_reversion

def variant_donchian_long(S, start, end, lookback=20):
    """Classic trend-following: close above prior N-day high, EMA200 regime,
    volume>=1.2x, limit retest entry, stop 2 ATR, target 3R (winners run)."""
    sigs = []
    for i in range(max(start, 210), end):
        c, price = S.c[i], S.close[i]
        if None in (S.e200[i], S.atr[i]) or price < S.e200[i]:
            continue
        hi = max(x["high"] for x in S.c[i-lookback:i])
        if price <= hi:
            continue
        if not (S.vol_avg20[i] and c["volume"] >= 1.2 * S.vol_avg20[i]):
            continue
        atr = S.atr[i]
        entry = hi
        stop = entry - 2.0 * atr
        risk = entry - stop
        target = entry + 3.0 * risk
        if (0.003 * entry / risk) <= 0.20:
            sigs.append({"i": i, "direction": 1, "entry_type": "limit",
                         "limit_price": entry, "stop": stop, "target": target,
                         "signal_price": price, "fill_window": 5,
                         "variant": "donchian_long"})
    return sigs

VARIANTS["donchian_long"] = variant_donchian_long
