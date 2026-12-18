#!/usr/bin/env python3
"""AngleForge research history: SQLite store, CSV export, daily report,
and CoinGecko universe enrichment.

Adopted 2026-12-17 from a ChatGPT "Crypto Research Agent" proposal after
testing what actually works here (see FIXLOG):
- CoinGecko free API works WITHOUT a key from this machine (ping and
  /coins/markets 250/page both HTTP 200, ~0.75s). It is used ONLY as a
  quality flag (market-cap rank) on the existing Binance-volume universe:
  a pure CoinGecko market-cap top-80 was LESS liquid on Binance (median
  24h quote volume lower, minimum 0, included gold/stable/tokenized
  rows), so it must not replace the liquidity universe. The signal gate
  is unchanged; enrichment never creates or blocks a signal.
- SQLite history + CSV export for the paper journal (was JSONL only).
- One clean daily scan report file (paper/reports/YYYY-MM-DD.md).
No Tkinter desktop app: AngleForge already has a web dashboard + MCP,
which is the better surface. Paper/research only, no orders, no keys.
"""
import csv
import json
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
PAPER_DIR = BASE / "paper"
DB_PATH = PAPER_DIR / "research.db"
CG_CACHE = PAPER_DIR / "coingecko_cache.json"
CG_BASE = "https://api.coingecko.com/api/v3"
CG_CACHE_MAX_AGE_S = 20 * 3600  # one scan/day; stay far under free limits


# ---------------------------------------------------------------- CoinGecko
def _cg_get(path, timeout=30):
    req = urllib.request.Request(
        CG_BASE + path,
        headers={"User-Agent": "AngleForge/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def parse_coingecko_markets(rows):
    """CoinGecko /coins/markets rows -> {BINANCE_SYMBOL: {rank, market_cap}}.
    Pure function (unit-tested, no network). Duplicate tickers keep the
    best (lowest) rank."""
    out = {}
    for r in rows or []:
        sym = str(r.get("symbol", "")).upper()
        if not sym or not sym.isascii():
            continue
        key = sym + "USDT"
        rank = r.get("market_cap_rank")
        if key in out and (out[key]["rank"] or 10 ** 9) <= (rank or 10 ** 9):
            continue
        out[key] = {"rank": rank, "market_cap": r.get("market_cap"),
                    "cg_id": r.get("id"), "cg_volume_24h": r.get("total_volume")}
    return out


def coingecko_ranks(pages=2, use_cache=True):
    """Market-cap ranks for top ~500 coins. Cached ~20h so the daily scan
    makes at most 2 CoinGecko calls/day. Raises on failure; callers treat
    enrichment as non-fatal."""
    if use_cache and CG_CACHE.exists():
        try:
            cached = json.loads(CG_CACHE.read_text())
            age = time.time() - cached.get("fetched_at", 0)
            if age < CG_CACHE_MAX_AGE_S and cached.get("ranks"):
                return cached["ranks"]
        except Exception:
            pass
    rows = []
    for page in range(1, pages + 1):
        rows.extend(_cg_get("/coins/markets?vs_currency=usd"
                            "&order=market_cap_desc&per_page=250"
                            f"&page={page}"))
    ranks = parse_coingecko_markets(rows)
    PAPER_DIR.mkdir(parents=True, exist_ok=True)
    CG_CACHE.write_text(json.dumps(
        {"fetched_at": time.time(), "ranks": ranks}))
    return ranks


def enrich_universe(universe, ranks):
    """Annotate universe symbols with CoinGecko rank; flag the ones absent
    from the CG top-500 (possible wash-volume / tiny-cap rows)."""
    enriched, flagged = [], []
    for sym in universe:
        info = ranks.get(sym)
        row = {"symbol": sym,
               "cg_rank": info["rank"] if info else None,
               "cg_market_cap": info["market_cap"] if info else None,
               "cg_flag": None if info else "not_in_coingecko_top500"}
        enriched.append(row)
        if not info:
            flagged.append(sym)
    return enriched, flagged


# ------------------------------------------------------------------- SQLite
SCHEMA = """
CREATE TABLE IF NOT EXISTS scan_runs (
    run_utc TEXT PRIMARY KEY, universe_size INTEGER, regime TEXT,
    btc_close REAL, btc_ma100 REAL, btc_distance_pct REAL,
    open_count INTEGER, shadow_open_count INTEGER,
    regime_shadow_open_count INTEGER, total_recorded INTEGER,
    cg_flagged_count INTEGER, errors_json TEXT);
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY, symbol TEXT, signal_date TEXT, kind TEXT,
    status TEXT, score REAL, entry_limit REAL, stop REAL, target REAL,
    net_r REAL, regime TEXT, counts_toward_ship_gate INTEGER,
    recorded_utc TEXT, raw_json TEXT,
    UNIQUE(symbol, signal_date, kind));
CREATE TABLE IF NOT EXISTS family_lanes (
    recorded_utc TEXT, lane TEXT, symbol TEXT, state TEXT, raw_json TEXT,
    UNIQUE(recorded_utc, lane, symbol));
"""


def _connect(db_path=DB_PATH):
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)
    return conn


def _read_jsonl(path):
    if not Path(path).exists():
        return []
    return [json.loads(x) for x in Path(path).read_text().splitlines()
            if x.strip()]


def sync_sqlite(summary=None, db_path=DB_PATH, paper_dir=PAPER_DIR):
    """Idempotently mirror the JSONL journal into SQLite. JSONL stays the
    source of truth for the frozen forward record; SQLite is query/export."""
    paper_dir = Path(paper_dir)
    conn = _connect(db_path)
    try:
        for r in _read_jsonl(paper_dir / "scan_log.jsonl"):
            regime = r.get("regime") or {}
            conn.execute(
                "INSERT OR REPLACE INTO scan_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (r.get("run_utc"), r.get("universe_size"), regime.get("regime"),
                 regime.get("btc_close"), regime.get("btc_ma100"),
                 regime.get("btc_distance_from_ma100_pct"), r.get("open_count"),
                 r.get("shadow_open_count"), r.get("regime_shadow_open_count"),
                 r.get("total_recorded"), r.get("cg_flagged_count"),
                 json.dumps(r.get("errors", []))))
        for r in _read_jsonl(paper_dir / "paper_signals.jsonl"):
            conn.execute(
                "INSERT OR REPLACE INTO signals VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (r.get("id"), r.get("symbol"), r.get("signal_date"),
                 r.get("kind", "signal"), r.get("status"), r.get("score"),
                 r.get("entry_limit"), r.get("stop"), r.get("target"),
                 r.get("net_r"), r.get("regime"),
                 1 if r.get("counts_toward_ship_gate") else 0,
                 r.get("recorded_utc"), json.dumps(r)))
        for r in _read_jsonl(paper_dir / "family_lanes.jsonl"):
            conn.execute(
                "INSERT OR REPLACE INTO family_lanes VALUES (?,?,?,?,?)",
                (r.get("recorded_utc") or r.get("date"), r.get("lane"),
                 r.get("symbol"), r.get("state"), json.dumps(r)))
        conn.commit()
        counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("scan_runs", "signals", "family_lanes")}
        return counts
    finally:
        conn.close()


def export_csv(db_path=DB_PATH, paper_dir=PAPER_DIR):
    """Export signals + scan runs to CSV next to the journal."""
    paper_dir = Path(paper_dir)
    conn = _connect(db_path)
    written = []
    try:
        for table, fname in (("signals", "paper_signals.csv"),
                             ("scan_runs", "scan_runs.csv")):
            cur = conn.execute(f"SELECT * FROM {table}")
            cols = [d[0] for d in cur.description]
            path = paper_dir / fname
            with path.open("w", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(cols)
                writer.writerows(cur.fetchall())
            written.append(str(path))
        return written
    finally:
        conn.close()


# ------------------------------------------------------------- daily report
def daily_report(summary, enriched=None, flagged=None, paper_dir=PAPER_DIR):
    """One clean Markdown report per scan day. Honest numbers only:
    losses, shadows and empty days are reported, never hidden."""
    paper_dir = Path(paper_dir)
    reports = paper_dir / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    day = summary["run_utc"][:10]
    regime = summary.get("regime") or {}
    lines = [
        f"# AngleForge daily research report — {day}",
        "",
        "Paper/research only. No orders, no exchange keys, no money. "
        "Analysis tool, not financial advice; no profit guarantee.",
        "",
        f"- Scan run (UTC): {summary['run_utc']}",
        f"- Universe: {summary['universe_size']} most liquid Binance USDT "
        "symbols (CoinGecko market-cap rank used as quality flag only)",
        f"- Regime: {regime.get('regime')} "
        f"(BTC close {regime.get('btc_close')}, 100-MA "
        f"{regime.get('btc_ma100')}, distance "
        f"{regime.get('btc_distance_from_ma100_pct')}%) — execution gate "
        f"{'OPEN' if regime.get('regime_gate_open') else 'CLOSED (shadow recording only)'}",
        f"- New records: {len(summary.get('new_signals', []))} | "
        f"decided: {len(summary.get('decided', []))} | "
        f"open main: {summary.get('open_count')} | "
        f"shadow open: {summary.get('shadow_open_count')} | "
        f"total recorded: {summary.get('total_recorded')}",
    ]
    if flagged is not None:
        lines.append(f"- CoinGecko flag: {len(flagged)} universe symbols "
                     f"absent from CG top-500: {', '.join(flagged) or 'none'}")
    lines += ["", "## New signals"]
    if summary.get("new_signals"):
        for r in summary["new_signals"]:
            lines.append(
                f"- {r.get('kind', 'signal')} {r['symbol']} {r['signal_date']} "
                f"score {r.get('score')} entry(limit) {r['entry_limit']:.6g} "
                f"stop {r['stop']:.6g} target {r['target']:.6g} "
                f"regime {r.get('regime')}")
    else:
        lines.append("- none — no setup passed the gate today. "
                     "Silence is the correct output.")
    lines += ["", "## Decided"]
    if summary.get("decided"):
        for r in summary["decided"]:
            lines.append(f"- {r.get('kind', 'signal')} {r['symbol']} "
                         f"{r['signal_date']} -> {r['status']} "
                         f"net {r.get('net_r')}R")
    else:
        lines.append("- none decided this run.")
    family = summary.get("family_lane_rows") or []
    if family:
        lines += ["", "## Family lanes (never ship-gate counted)"]
        for r in family:
            lines.append(f"- {r.get('lane')} {r.get('symbol')}: "
                         f"{r.get('state')}")
    if summary.get("errors"):
        lines += ["", "## Errors"] + [f"- {e}" for e in summary["errors"]]
    lines += ["", "Ship gate (frozen): >=150 fresh forward main trades, "
              "bootstrap CI lower > -0.05R, point estimate > +0.10R, "
              "DD <=25R and <=12%. Shadow/regime-shadow rows never count."]
    path = reports / f"{day}.md"
    path.write_text("\n".join(lines) + "\n")
    return str(path)


def after_scan(summary):
    """Hook called by paper_scan.run_scan. Every step non-fatal: a
    CoinGecko/SQLite/report failure must never break the paper record."""
    result = {"errors": []}
    enriched, flagged = None, None
    try:
        ranks = coingecko_ranks()
        enriched, flagged = enrich_universe(summary.get("universe", []), ranks)
        summary["cg_enriched"] = enriched
        summary["cg_flagged"] = flagged
        result["cg_flagged"] = flagged
    except Exception as exc:
        result["errors"].append(f"coingecko enrichment: {exc}")
    try:
        result["sqlite_counts"] = sync_sqlite(summary)
        result["csv_files"] = export_csv()
    except Exception as exc:
        result["errors"].append(f"research store: {exc}")
    try:
        result["report_file"] = daily_report(summary, enriched, flagged)
    except Exception as exc:
        result["errors"].append(f"daily report: {exc}")
    summary["research_store"] = result
    return result


if __name__ == "__main__":
    print(json.dumps({"sqlite_counts": sync_sqlite(),
                      "csv_files": export_csv()}, indent=1))
