#!/usr/bin/env python3
"""AngleForge live paper scan — daily Donchian long-only rule.

Paper only: no orders, no exchange keys, no money. Scans the most liquid
Binance USDT spot symbols, records ONLY gate-pass signals (the exact rule
that survived out-of-sample testing), and checks open paper signals for
fill / target / stop / timeout outcomes.

Rule (fixed, from FIXLOG 2026-12-16): daily close above prior 20-day high,
close above EMA200, volume >= 1.2x 20-day average, limit retest entry at
the breakout level, stop 2 ATR, target 3R, cost gate <= 0.20R.
Confluence score (Astra weights) decides the tier: >=70 main paper signal,
50-70 shadow record (calibration sample only, never counted in the ship
gate), <50 nothing. Universe: top-80 liquid symbols (round 3 breadth).
Regime gate (round 3, Astra follow-up): the gate blocks EXECUTION/size,
never recording. Every signal in every regime is recorded at shadow size
with a regime tag (BTC close vs its 100-day SMA + distance %). Size is
suggested only when the gate is open (BTC above the 100-MA) AND score
>=70: that is a main signal. Score >=70 with the gate closed is a
"regime_shadow" row — outcome tracked like the rest, but it NEVER counts
toward the frozen 150 main-trade ship gate. 50-70 is "shadow" in any
regime. Unknown regime (BTC fetch failed) records as regime_shadow too:
recording continues, execution stays blocked.
Bear-shadow learning tags (18 Dec 2026, scripts/bear_shadow_lab.py,
pre-freeze historical test): every record carries breakout_buffer_atr
((close-level)/ATR) + atr_scaled_0_25_pass so shadow cohorts can be
split fixed vs ATR-scaled later, and check_outcome adds fixed_horizon_r
(5/10/20-bar close exits, costs in) beside stop/target net_r. Recording
only: neither tag changes which signals record, the score, size, or the
frozen ship gate. Short-mirror cohort FAILED that test, not recorded.
"""
import json
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import angleforge as af
from signal_lab import Series

BASE = Path(__file__).resolve().parent.parent
PAPER_DIR = BASE / "paper"
SIGNALS = PAPER_DIR / "paper_signals.jsonl"
SCAN_LOG = PAPER_DIR / "scan_log.jsonl"
EXCLUDE_BASES = {"USDC", "FDUSD", "TUSD", "DAI", "USDP", "BUSD", "EUR", "GBP",
                 "AUD", "BRL", "TRY", "ARS", "MXN", "COP", "PLN", "RON",
                 "CZK", "UAH", "NGN", "ZAR", "JPY", "IDR", "VND", "THB",
                 "PAXG", "WBTC", "WBETH", "BETH", "STETH", "FRAX", "RLUSD", "USD1",
                 "USDE", "PYUSD", "GUSD", "LUSD", "CRVUSD", "USDX", "AUSD",
                 "XUSD", "EURI", "AEUR", "RWUSD", "USDS", "SUSD", "USTC",
                 "BFUSD", "XAUT"}  # BFUSD stablecoin (~$1.00), XAUT gold (like PAXG)
FILL_WINDOW_DAYS = 5
HORIZON_DAYS = 96
COST_PCT = 0.0025  # entry fee 0.10% + exit fee/slippage 0.15%, as backtest


def liquid_universe(top_n=40):
    """Top USDT spot symbols by 24h quote volume, stables/leveraged removed."""
    errors = []
    for host in af.BINANCE_HOSTS:
        try:
            req = urllib.request.Request(f"{host}/api/v3/ticker/24hr",
                                         headers={"User-Agent": "AngleForge/1.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = json.loads(resp.read().decode())
            rows = []
            for r in raw:
                sym = r.get("symbol", "")
                if not sym.endswith("USDT") or not sym.isascii():
                    continue
                base = sym[:-4]
                if base in EXCLUDE_BASES or len(base) < 2:
                    continue
                if base.endswith(("UP", "DOWN", "BULL", "BEAR")) or base.endswith("B") and len(base) > 4:
                    continue
                try:
                    qv = float(r.get("quoteVolume", 0))
                except (TypeError, ValueError):
                    continue
                if qv > 0:
                    rows.append((qv, sym))
            rows.sort(reverse=True)
            return [s for _, s in rows[:top_n]]
        except Exception as exc:  # try next host, then report honestly
            errors.append(f"{host}: {exc}")
    raise RuntimeError("Universe fetch failed: " + "; ".join(errors))


def closed_candles(candles, now_ms=None):
    now_ms = now_ms or int(datetime.now(timezone.utc).timestamp() * 1000)
    return [c for c in candles if c["close_time"] < now_ms]


def _slope_pct(closes, i, window=20):
    seg = closes[max(0, i - window + 1):i + 1]
    if len(seg) < window:
        return 0.0
    mx = (window - 1) / 2
    my = sum(seg) / window
    den = sum((x - mx) ** 2 for x in range(window))
    slope = sum((x - mx) * (y - my) for x, y in enumerate(seg)) / den if den else 0.0
    return slope / seg[-1] * 100 if seg[-1] else 0.0


def confluence_score(S, i):
    """Astra weights, identical construction to scripts/astra_lab.py."""
    c = S.c[i]
    vol_ratio = c["volume"] / S.vol_avg20[i] if S.vol_avg20[i] else 0
    slopes = [_slope_pct(S.close, i - k) for k in range(3)]
    angle_ok = all(s >= 0.03 for s in slopes)
    angle_score = min(100, max(0, slopes[0] / 0.08 * 100)) if angle_ok else 20
    vol_score = min(100, vol_ratio / 2.5 * 100)
    struct_score = 80 if (S.adx[i] or 0) >= 25 else 60
    return round(0.35 * angle_score + 0.30 * vol_score
                 + 0.20 * struct_score + 0.15 * 80, 1)


def btc_regime(btc_candles):
    """Regime tag: BTC latest closed daily close vs its 100-day SMA."""
    if not btc_candles or len(btc_candles) < 100:
        return {"regime": "unknown", "regime_gate_open": False,
                "btc_close": None, "btc_ma100": None,
                "btc_distance_from_ma100_pct": None}
    closes = [c["close"] for c in btc_candles[-100:]]
    ma100 = sum(closes) / 100
    close = closes[-1]
    gate_open = close > ma100
    return {"regime": "above_ma100" if gate_open else "below_ma100",
            "regime_gate_open": gate_open,
            "btc_close": close, "btc_ma100": round(ma100, 2),
            "btc_distance_from_ma100_pct": round((close / ma100 - 1) * 100, 2)
            if ma100 else None}


def btc_regime_ok(btc_candles):
    """BTC close above its 100-day SMA (closed candles only)."""
    return btc_regime(btc_candles)["regime_gate_open"]


def donchian_signal(candles, btc_candles=None):
    """Check the latest CLOSED daily candle. Returns signal dict or None.
    Score <50 returns None. The regime gate blocks size/execution, never
    recording: >=70 + gate open = main "signal" (suggested size 0.5%);
    >=70 + gate closed/unknown = "regime_shadow" (shadow size 0, never
    ship-gate counted); 50-70 = "shadow" in any regime. Every record
    carries the regime tag."""
    regime = btc_regime(btc_candles)
    if len(candles) < 230:
        return None
    S = Series(candles)
    i = len(candles) - 1
    c, price = candles[i], candles[i]["close"]
    if None in (S.e200[i], S.atr[i]) or price < S.e200[i]:
        return None
    level = max(x["high"] for x in candles[i - 20:i])
    if price <= level:
        return None
    if not (S.vol_avg20[i] and c["volume"] >= 1.2 * S.vol_avg20[i]):
        return None
    atr = S.atr[i]
    entry, stop = level, level - 2.0 * atr
    risk = entry - stop
    if risk <= 0 or (0.003 * entry / risk) > 0.20:
        return None
    score = confluence_score(S, i)
    if score < 50:
        return None
    if score >= 70 and regime["regime_gate_open"]:
        kind = "signal"
    elif score >= 70:
        kind = "regime_shadow"
    else:
        kind = "shadow"
    main = kind == "signal"
    return {
        "score": score,
        "kind": kind,
        # Confidence sizing (0.75/0.375) FAILED round-3 DD test; flat 0.5%
        # for main signals only. Shadow rows are recorded at size 0.
        "suggested_risk_pct": 0.5 if main else 0.0,
        "execute_allowed": main,
        "counts_toward_ship_gate": main,
        **regime,
        "signal_date": datetime.fromtimestamp(c["open_time"] / 1000,
                                              tz=timezone.utc).date().isoformat(),
        "signal_close": price, "entry_limit": entry, "stop": stop,
        "target": entry + 3.0 * risk, "atr": atr,
        "breakout_level": level,
        "breakout_buffer_atr": round((price - level) / atr, 3) if atr else None,
        "atr_scaled_0_25_pass": bool(atr and price > level + 0.25 * atr),
        "volume_ratio": round(c["volume"] / S.vol_avg20[i], 2),
        "ema200": S.e200[i],
    }


_CORRUPT = []


def load_rows():
    """Corrupt lines never kill the scan and are preserved on rewrite."""
    rows, corrupt = af.load_jsonl(SIGNALS)
    _CORRUPT.clear()
    _CORRUPT.extend(corrupt)
    return rows


def save_rows(rows):
    PAPER_DIR.mkdir(parents=True, exist_ok=True)
    af.save_jsonl(SIGNALS, rows, _CORRUPT)


def fixed_horizon_r(after, fill_i, entry, risk):
    """5/10/20-bar fixed exits from fill (close, costs in), None if the
    horizon bar has not closed yet. Shadow learning metric only; the
    stop/target net_r stays the outcome of record."""
    out = {}
    for h in (5, 10, 20):
        j = fill_i + h
        out[str(h)] = (round((after[j]["close"] - entry) / risk
                             - COST_PCT * entry / risk, 3)
                       if j < len(after) and risk > 0 else None)
    return out


def check_outcome(row, candles):
    """Fill within 5 days, then target/stop (stop first), timeout 96 days."""
    sig_day = row["signal_date"]
    after = [c for c in candles
             if datetime.fromtimestamp(c["open_time"] / 1000, tz=timezone.utc)
             .date().isoformat() > sig_day]
    entry, stop, target = row["entry_limit"], row["stop"], row["target"]
    risk = entry - stop
    fill_i = None
    for j, c in enumerate(after[:FILL_WINDOW_DAYS]):
        if c["low"] <= entry:
            fill_i = j
            break
    if fill_i is None:
        if len(after) >= FILL_WINDOW_DAYS:
            return {"status": "expired_no_fill", "net_r": 0.0,
                    "decided_date": after[FILL_WINDOW_DAYS - 1]["open_time"]}
        return {"status": "waiting_fill"}
    fh = fixed_horizon_r(after, fill_i, entry, risk)
    for j in range(fill_i, min(fill_i + HORIZON_DAYS, len(after))):
        c = after[j]
        if c["low"] <= stop:  # conservative: stop first, same as backtest
            return {"status": "loss_stop", "fill_date": after[fill_i]["open_time"],
                    "decided_date": c["open_time"], "days_held": j - fill_i,
                    "net_r": round(-1.0 - COST_PCT * entry / risk, 3),
                    "fixed_horizon_r": fh}
        if c["high"] >= target and j > fill_i:
            return {"status": "win_target", "fill_date": after[fill_i]["open_time"],
                    "decided_date": c["open_time"], "days_held": j - fill_i,
                    "net_r": round(3.0 - COST_PCT * entry / risk, 3),
                    "fixed_horizon_r": fh}
    if len(after) - fill_i >= HORIZON_DAYS:
        exit_price = after[fill_i + HORIZON_DAYS - 1]["close"]
        return {"status": "timeout", "fill_date": after[fill_i]["open_time"],
                "decided_date": after[fill_i + HORIZON_DAYS - 1]["open_time"],
                "days_held": HORIZON_DAYS,
                "net_r": round((exit_price - entry) / risk - COST_PCT * entry / risk, 3),
                "fixed_horizon_r": fh}
    last = after[-1]["close"] if after else entry
    return {"status": "open", "fill_date": after[fill_i]["open_time"],
            "days_held": len(after) - 1 - fill_i,
            "unrealised_r": round((last - entry) / risk, 3),
            "fixed_horizon_r": fh}


def run_scan(top_n=80):
    # One scan at a time: cron + manual run racing would lose records.
    with af._FileLock(SIGNALS):
        return _run_scan_locked(top_n)


def _run_scan_locked(top_n=80):
    now = datetime.now(timezone.utc)
    universe_error = None
    try:
        universe = liquid_universe(top_n)
    except Exception as exc:
        # Universe fetch dead != scan dead: still resolve open outcomes
        # and log the failure so the gap is visible, never silent.
        universe, universe_error = [], f"universe fetch failed: {exc}"
    rows = load_rows()
    seen = {(r["symbol"], r["signal_date"]): r for r in rows}
    new_signals, decided = [], []
    errors = [universe_error] if universe_error else []
    if _CORRUPT:
        errors.append(f"{len(_CORRUPT)} corrupt line(s) in paper_signals.jsonl "
                      "preserved untouched — inspect the file")
    candle_cache = {}

    def daily(symbol):
        if symbol not in candle_cache:
            last_exc = None
            for host in af.BINANCE_HOSTS:  # fallback host, validated rows
                try:
                    req = urllib.request.Request(
                        f"{host}/api/v3/klines?symbol={symbol}&interval=1d&limit=400",
                        headers={"User-Agent": "AngleForge/1.0"})
                    with urllib.request.urlopen(req, timeout=20) as resp:
                        raw = json.loads(resp.read().decode())
                    candle_cache[symbol] = closed_candles(
                        af._parse_candles(raw, symbol, "1d"))
                    break
                except Exception as exc:
                    last_exc = exc
            else:
                raise RuntimeError(f"{symbol} daily fetch failed: {last_exc}")
        return candle_cache[symbol]

    def prefetch(symbols):
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda s: _safe_daily(s), symbols))

    def _safe_daily(symbol):
        try:
            daily(symbol)
        except Exception as exc:
            errors.append(f"{symbol}: {exc}")

    # 1) outcome check for open paper signals first
    for row in rows:
        fh_incomplete = (row["status"] in ("loss_stop", "win_target", "timeout")
                         and (not row.get("fixed_horizon_r")
                              or any(v is None for v in
                                     row["fixed_horizon_r"].values())))
        if row["status"] in ("waiting_fill", "open") or fh_incomplete:
            try:
                result = check_outcome(row, daily(row["symbol"]))
            except Exception as exc:
                errors.append(f"{row['symbol']} outcome: {exc}")
                continue
            was = row["status"]
            if fh_incomplete and was not in ("waiting_fill", "open"):
                # Decided outcome is final; only fill in fixed-horizon
                # learning scores as their bars close.
                if result.get("fixed_horizon_r"):
                    row["fixed_horizon_r"] = result["fixed_horizon_r"]
                row["last_checked_utc"] = now.isoformat()
                continue
            row.update(result)
            row["last_checked_utc"] = now.isoformat()
            if row["status"] not in ("waiting_fill", "open") and was != row["status"]:
                decided.append(row)

    # 2) scan universe for fresh signals (parallel fetch). The regime gate
    # blocks execution/size, never recording: below-MA and even unknown
    # regime (BTC fetch failed) still record, as shadow rows with the tag.
    prefetch(list(dict.fromkeys(universe + ["BTCUSDT"])))
    btc_candles = candle_cache.get("BTCUSDT")
    regime = btc_regime(btc_candles)
    if not btc_candles:
        errors.append("BTCUSDT regime fetch failed: recording shadow-only "
                      "this run, execution blocked")
    for symbol in universe:
        if symbol not in candle_cache:
            continue
        try:
            sig = donchian_signal(daily(symbol), btc_candles)
        except Exception as exc:
            errors.append(f"{symbol}: {exc}")
            continue
        if not sig:
            continue
        existing = seen.get((symbol, sig["signal_date"]))
        if existing is not None:
            # A row recorded while the regime was unknown upgrades to main
            # if the gate is now proven open; nothing else ever upgrades
            # (a below-MA regime_shadow stays shadow forever).
            if (existing.get("kind") == "regime_shadow"
                    and existing.get("regime") == "unknown"
                    and existing["status"] == "waiting_fill"
                    and sig["kind"] == "signal"):
                existing.update(sig)
                existing["upgraded_utc"] = now.isoformat()
                new_signals.append(existing)
            continue
        # Cooldown layer (train-chosen, unseen-test confirmed 2026-12-16):
        # after 3 consecutive decided losses, skip the next MAIN signal.
        # Shadow/regime_shadow records never trigger or consume it.
        decided_rows = [r for r in rows if r["status"] in
                        ("loss_stop", "win_target", "timeout")
                        and r.get("kind", "signal") == "signal"]
        streak = 0
        for r in reversed(decided_rows):
            if r.get("net_r", 0) <= 0:
                streak += 1
            else:
                break
        skipped = sig["kind"] == "signal" and streak >= 3 and not any(
            r["status"] == "skipped_cooldown" and
            r["recorded_utc"] > decided_rows[-1].get("last_checked_utc", "")
            for r in rows)
        row = {"id": max([r.get("id", 0) for r in rows], default=0) + 1,
               "symbol": symbol, "rule": "donchian_long_1d",
               "recorded_utc": now.isoformat(),
               "status": "skipped_cooldown" if skipped else "waiting_fill",
               "cooldown_loss_streak": streak, **sig}
        rows.append(row)
        seen[(symbol, sig["signal_date"])] = row
        new_signals.append(row)

    save_rows(rows)
    # Family lanes (17 Dec research): trend-momentum + funding carry
    # recorded as separate lanes, NEVER ship-gate counted.
    try:
        from family_lanes import record_lanes
        family_rows = record_lanes()
    except Exception as exc:
        family_rows = []
        errors.append(f"family lanes: {exc}")
    summary = {
        "run_utc": now.isoformat(), "universe_size": len(universe),
        "universe": universe, "new_signals": new_signals, "decided": decided,
        "regime": regime,
        "open_count": sum(1 for r in rows if r["status"] in ("waiting_fill", "open")
                          and r.get("kind", "signal") == "signal"),
        "shadow_open_count": sum(1 for r in rows
                                 if r["status"] in ("waiting_fill", "open")
                                 and r.get("kind") in ("shadow", "regime_shadow")),
        "regime_shadow_open_count": sum(
            1 for r in rows if r["status"] in ("waiting_fill", "open")
            and r.get("kind") == "regime_shadow"),
        "total_recorded": len(rows), "errors": errors,
        "family_lane_rows": family_rows,
    }
    # Research store (17 Dec, ChatGPT-proposal parts that tested useful):
    # CoinGecko rank quality flag, SQLite history, CSV export, daily
    # report. Non-fatal by design; gate and JSONL record unchanged.
    try:
        from research_store import after_scan
        store = after_scan(summary)
        errors.extend(store.get("errors", []))
        summary["errors"] = errors
    except Exception as exc:
        errors.append(f"research store hook: {exc}")
        summary["errors"] = errors
    PAPER_DIR.mkdir(parents=True, exist_ok=True)
    # Bound storage: rotate scan log past ~5 MB, keep one old generation.
    try:
        if SCAN_LOG.exists() and SCAN_LOG.stat().st_size > 5_000_000:
            SCAN_LOG.replace(SCAN_LOG.with_suffix(".jsonl.1"))
    except Exception:
        pass
    with SCAN_LOG.open("a") as fh:
        log_row = {k: summary[k] for k in
                   ("run_utc", "universe_size", "regime", "open_count",
                    "shadow_open_count", "regime_shadow_open_count",
                    "total_recorded", "errors")}
        if "cg_flagged" in summary:
            log_row["cg_flagged_count"] = len(summary["cg_flagged"])
        fh.write(json.dumps(log_row) + "\n")
    try:  # re-sync so SQLite includes this run's scan_log row too
        from research_store import export_csv, sync_sqlite
        sync_sqlite(summary)
        export_csv()
    except Exception:
        pass
    return summary


def render(summary):
    regime = summary.get("regime") or {}
    if regime.get("regime") == "unknown":
        regime_line = "BTC regime unknown (fetch failed) — shadow recording only"
    else:
        side = "above" if regime.get("regime_gate_open") else "below"
        regime_line = (f"BTC {side} 100-MA by "
                       f"{abs(regime.get('btc_distance_from_ma100_pct') or 0)}% "
                       f"(close {regime.get('btc_close')}, MA100 "
                       f"{regime.get('btc_ma100')}) — execution gate "
                       f"{'OPEN' if regime.get('regime_gate_open') else 'CLOSED, shadow recording only'}")
    lines = [f"ANGLEFORGE PAPER SCAN {summary['run_utc'][:16]}Z — "
             f"{summary['universe_size']} liquid symbols, "
             f"{len(summary['new_signals'])} new record(s), "
             f"{len(summary['decided'])} decided, {summary['open_count']} open, "
             f"{summary.get('shadow_open_count', 0)} shadow open "
             f"({summary.get('regime_shadow_open_count', 0)} regime-shadow), "
             f"{summary['total_recorded']} recorded total. Paper only, no money.",
             f"  {regime_line}."]
    tags = {"signal": "NEW", "regime_shadow": "REGIME-SHADOW", "shadow": "SHADOW"}
    for r in summary["new_signals"]:
        tag = tags.get(r.get("kind", "signal"), "SHADOW")
        lines.append(f"  {tag} {r['symbol']} {r['signal_date']} "
                     f"score {r.get('score')} entry(limit) "
                     f"{r['entry_limit']:.6g} stop {r['stop']:.6g} "
                     f"target {r['target']:.6g} vol {r['volume_ratio']}x "
                     f"regime {r.get('regime')} "
                     f"({r.get('btc_distance_from_ma100_pct')}% vs MA100) "
                     f"size {r.get('suggested_risk_pct')}%")
    for r in summary["decided"]:
        tag = "DECIDED" if r.get("kind", "signal") == "signal" else "SHADOW DECIDED"
        lines.append(f"  {tag} {r['symbol']} {r['signal_date']} -> {r['status']} "
                     f"net {r.get('net_r')}R")
    if summary["errors"]:
        lines.append(f"  errors: {len(summary['errors'])} (see scan log)")
    return "\n".join(lines)


if __name__ == "__main__":
    top_n = int(sys.argv[1]) if len(sys.argv) > 1 else 80
    result = run_scan(top_n)
    print(render(result))
    if "--json" in sys.argv:
        print(json.dumps(result, indent=1))
