#!/usr/bin/env python3
"""AngleForge v3.0 FINAL dashboard — locked V3.0 design.

Every panel is wired to a real API, a real calculation, or the recorded
journal/database. No decorative panels, no demo values shown as live:
missing data renders empty or FAIL, never invented.
Run: python3 dashboard.py [port]   (default 8765)
Previous dashboard kept as dashboard_v1_backup.py; the approved example
stays at dashboard_v2_example.py.
"""
import json
import sys
import time
from datetime import datetime, timedelta, timezone
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import angleforge as af  # noqa: E402
import intelligence as intel  # noqa: E402
import verification as vf  # noqa: E402

_cache = {}
_CACHE_MAX = 64  # bounded: user-supplied symbol keys must not grow RAM forever


def cached(key, ttl, fn):
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    value = fn()
    if len(_cache) >= _CACHE_MAX:
        for k in [k for k, (t, _v) in list(_cache.items()) if now - t >= ttl]:
            _cache.pop(k, None)
        while len(_cache) >= _CACHE_MAX:
            _cache.pop(next(iter(_cache)), None)  # evict oldest
    _cache[key] = (now, value)
    return value


def ema_series(values, period):
    if len(values) < period:
        return [None] * len(values)
    k = 2 / (period + 1)
    out = [None] * (period - 1)
    cur = sum(values[:period]) / period
    out.append(cur)
    for v in values[period:]:
        cur = v * k + cur * (1 - k)
        out.append(cur)
    return out


def candles_payload(symbol, timeframe):
    candles = af.fetch_klines(symbol, timeframe, 220)
    closes = [c["close"] for c in candles]
    e9, e21, e50, e200 = (ema_series(closes, p) for p in (9, 21, 50, 200))
    view = candles[-90:]
    base = len(candles) - len(view)
    # angle line: linear regression over last 20 closes (same window the
    # score uses), extended to the right edge of the view.
    seg = closes[-20:]
    mx = 19 / 2
    my = sum(seg) / 20
    den = sum((x - mx) ** 2 for x in range(20))
    slope = sum((x - mx) * (y - my) for x, y in enumerate(seg)) / den if den else 0.0
    support, resistance = af.swing_levels(candles)
    return {
        "symbol": af.normalize_symbol(symbol), "timeframe": timeframe,
        "candles": view,
        "ema9": e9[base:], "ema21": e21[base:], "ema50": e50[base:], "ema200": e200[base:],
        "angle_line": {"from_index": len(view) - 20,
                       "from_price": my - slope * mx,
                       "to_index": len(view) - 1,
                       "to_price": my + slope * (19 - mx)},
        "support": support, "resistance": resistance,
    }


def regime_payload():
    candles = af.fetch_klines("BTCUSDT", "1d", 220)
    now_ms = int(time.time() * 1000)
    candles = [c for c in candles if c["close_time"] < now_ms]  # closed only,
    # same rule as scripts/paper_scan.py so dashboard and journal agree
    closes = [c["close"] for c in candles]
    if len(closes) < 100:
        raise RuntimeError(f"Only {len(closes)} closed daily BTC candles; "
                           "100 needed for the regime average — data feed "
                           "looks broken, regime not invented.")
    ma100 = [sum(closes[i - 99:i + 1]) / 100 if i >= 99 else None
             for i in range(len(closes))]
    close, ma = closes[-1], ma100[-1]
    return {"btc_close": close, "btc_ma100": round(ma, 2),
            "distance_pct": round((close / ma - 1) * 100, 2),
            "gate_open": close > ma,
            "closes": closes[-90:], "ma100_series": ma100[-90:]}


def scanner80_payload():
    import paper_scan
    universe = paper_scan.liquid_universe(80)
    rows = {}
    for host in af.BINANCE_HOSTS:
        try:
            req = urllib.request.Request(f"{host}/api/v3/ticker/24hr",
                                         headers={"User-Agent": "AngleForge/1.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                for r in json.loads(resp.read().decode()):
                    rows[r.get("symbol")] = r
            break
        except Exception:
            continue
    out = []
    for rank, sym in enumerate(universe, 1):
        r = rows.get(sym, {})
        out.append({"rank": rank, "symbol": sym,
                    "price": float(r["lastPrice"]) if r.get("lastPrice") else None,
                    "change_24h_pct": float(r["priceChangePercent"])
                    if r.get("priceChangePercent") else None,
                    "quote_volume_24h": float(r["quoteVolume"])
                    if r.get("quoteVolume") else None})
    payload = {"count": len(out), "rows": out,
               "note": "Top-80 liquid USDT symbols, live 24h ticker. Ranking is not an order."}
    if not rows:
        payload["error"] = ("24h ticker fetch failed on every host — prices "
                            "shown empty, not invented. Check connection.")
    return payload


def scanner_page(rows, q="", mode="all", page=1, per_page=20):
    """Search + filter + pagination over the live scanner rows. Pure."""
    q = (q or "").strip().upper()
    out = [r for r in rows if q in r["symbol"]] if q else list(rows)
    if mode == "gainers":
        out = [r for r in out if (r.get("change_24h_pct") or 0) > 0]
        out.sort(key=lambda r: -(r.get("change_24h_pct") or 0))
    elif mode == "losers":
        out = [r for r in out if (r.get("change_24h_pct") or 0) < 0]
        out.sort(key=lambda r: (r.get("change_24h_pct") or 0))
    elif mode == "volume":
        out.sort(key=lambda r: -(r.get("quote_volume_24h") or 0))
    def _int(v, default):
        try:
            return int(v)
        except (TypeError, ValueError):
            return default
    per_page = max(5, min(80, _int(per_page, 20)))
    pages = max(1, -(-len(out) // per_page))
    page = max(1, min(pages, _int(page, 1)))
    start = (page - 1) * per_page
    return {"rows": out[start:start + per_page], "total": len(out),
            "page": page, "pages": pages, "per_page": per_page,
            "query": q, "filter": mode}


SCAN_LOG = ROOT / "paper" / "scan_log.jsonl"
FINDINGS = ROOT / "paper" / "paper_signals.jsonl"
PKT = timezone(timedelta(hours=5))  # Asia/Karachi, no DST


def next_scan_utc(now=None):
    """Daily paper scan runs ~10:07 PKT. Next occurrence, in UTC."""
    now_pkt = (now or datetime.now(timezone.utc)).astimezone(PKT)
    nxt = now_pkt.replace(hour=10, minute=7, second=0, microsecond=0)
    if nxt <= now_pkt:
        nxt += timedelta(days=1)
    return nxt.astimezone(timezone.utc)


def _read_jsonl(path):
    if not path.exists():
        return []
    rows = []
    for line in path.read_text().splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return rows


def findings_payload(resolve=True):
    """Research journal findings with outcomes recorded automatically.

    Open/waiting paper findings are re-checked against closed daily
    candles (same check_outcome the daily scan uses) and the decided
    outcome is written back to paper/paper_signals.jsonl — every
    finding eventually gets its outcome recorded, wins and losses.
    """
    rows, corrupt = af.load_jsonl(FINDINGS)
    resolved_now, errors = 0, []
    if corrupt:
        errors.append(f"{len(corrupt)} corrupt line(s) in findings journal "
                      "preserved untouched — inspect paper_signals.jsonl")
    if resolve and any(r.get("status") in ("waiting_fill", "open") for r in rows):
        import paper_scan
        changed = False
        for row in rows:
            if row.get("status") not in ("waiting_fill", "open"):
                continue
            try:
                candles = af.fetch_klines(row["symbol"], "1d", 400)
                now_ms = int(time.time() * 1000)
                candles = [c for c in candles if c["close_time"] < now_ms]
                result = paper_scan.check_outcome(row, candles)
            except Exception as exc:
                errors.append(f"{row.get('symbol')}: {exc}")
                continue
            if result.get("status") != row.get("status"):
                row.update(result)
                row["outcome_recorded_utc"] = datetime.now(timezone.utc).isoformat()
                resolved_now += 1
                changed = True
            elif result.get("unrealised_r") is not None:
                row["unrealised_r"] = result["unrealised_r"]
                changed = True
        if changed:
            with af._FileLock(FINDINGS):
                af.save_jsonl(FINDINGS, rows, corrupt)
    decided = [r for r in rows if r.get("status") in
               ("win_target", "loss_stop", "timeout", "expired_no_fill")]
    main_decided = [r for r in decided if r.get("kind", "signal") == "signal"
                    and r.get("status") != "expired_no_fill"]
    return {"findings": rows[-20:], "total": len(rows),
            "decided": len(decided), "main_decided": len(main_decided),
            "ship_gate": {"needed": 150, "main_decided": len(main_decided)},
            "resolved_now": resolved_now, "errors": errors,
            "note": ("Every finding outcome is recorded automatically "
                     "against closed daily candles — losses included. "
                     "Shadow/regime_shadow rows never count toward the "
                     "frozen 150 main-trade ship gate.")}


def agent_status_payload():
    """AI Agent panel: current task, last scan, next scan — all real."""
    scans = _read_jsonl(SCAN_LOG)
    last = scans[-1] if scans else None
    findings = _read_jsonl(FINDINGS)
    open_rows = [r for r in findings
                 if r.get("status") in ("waiting_fill", "open")]
    nxt = next_scan_utc()
    return {
        "current_task": ("Monitoring live markets; evidence gates on. "
                         "Daily paper scan records gate-pass findings "
                         "and resolves open outcomes."),
        "last_scan_utc": last.get("run_utc") if last else None,
        "last_scan": last,
        "next_scan_utc": nxt.isoformat(),
        "next_scan_pkt": nxt.astimezone(PKT).strftime("%a %d %b %H:%M PKT"),
        "open_findings": len(open_rows),
        "total_findings": len(findings),
        "schedule": "daily ~10:07 PKT (angleforge-paper-scan-daily)",
    }


def patterns_all_payload(symbol):
    cards = []
    for tf in ("15m", "1h", "4h", "1d"):
        try:
            r = af.analyze_patterns(symbol, tf)
            cards.append({"timeframe": tf, "structure": r["structure"],
                          "patterns": r["patterns"]})
        except Exception as exc:
            cards.append({"timeframe": tf, "error": str(exc), "patterns": []})
    return {"symbol": af.normalize_symbol(symbol), "cards": cards}

HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AngleForge v3.0 — Autonomous Crypto Market Intelligence</title>
<style>
:root{--bg:#04060e;--glass:rgba(16,22,44,.55);--glass2:rgba(24,32,64,.45);
--line:rgba(110,140,255,.22);--text:#eef2ff;--muted:#8fa3cc;--cyan:#22d3ee;
--violet:#a78bfa;--lime:#a3e635;--green:#16c784;--red:#fb2c4d;--amber:#ffbe00}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;color:var(--text);font-family:"Segoe UI",system-ui,-apple-system,Roboto,Arial,sans-serif;
background:radial-gradient(1000px 560px at 85% -10%,rgba(124,58,237,.35),transparent 60%),
radial-gradient(900px 520px at -10% 110%,rgba(8,145,178,.30),transparent 60%),
radial-gradient(700px 420px at 55% 115%,rgba(22,199,132,.14),transparent 60%),var(--bg);
background-attachment:fixed;min-height:100vh}
body::before{content:"";position:fixed;inset:0;pointer-events:none;opacity:.5;
background:linear-gradient(rgba(110,140,255,.05) 1px,transparent 1px),
linear-gradient(90deg,rgba(110,140,255,.05) 1px,transparent 1px);background-size:44px 44px;
mask-image:radial-gradient(ellipse at 50% 0%,#000 30%,transparent 85%)}
.orb{position:fixed;border-radius:50%;filter:blur(70px);pointer-events:none;opacity:.5;animation:drift 16s ease-in-out infinite alternate}
@keyframes drift{from{transform:translate(0,0)}to{transform:translate(60px,40px)}}
header{position:sticky;top:0;z-index:20;display:flex;justify-content:space-between;align-items:center;gap:14px;flex-wrap:wrap;
padding:14px 26px;background:rgba(6,9,20,.65);backdrop-filter:blur(18px);border-bottom:1px solid var(--line)}
.logo{display:flex;align-items:center;gap:13px}
.mark{width:42px;height:42px;border-radius:12px;display:grid;place-items:center;font-weight:900;font-size:19px;color:#04121a;
background:conic-gradient(from 210deg,var(--cyan),var(--violet),var(--lime),var(--cyan));
box-shadow:0 0 26px rgba(34,211,238,.55)}
h1{margin:0;font-size:25px;letter-spacing:.14em}h1 span{background:linear-gradient(90deg,var(--cyan),var(--violet));
-webkit-background-clip:text;background-clip:text;color:transparent}
.sub{color:var(--muted);font-size:12px;letter-spacing:.06em;margin-top:2px}
.live{display:flex;gap:10px;align-items:center;color:var(--muted);font-size:13px;flex-wrap:wrap}
.dot{width:10px;height:10px;border-radius:50%;background:var(--lime);box-shadow:0 0 16px var(--lime);animation:pulse 1.4s infinite}
@keyframes pulse{50%{opacity:.3;transform:scale(.8)}}
select,input,button{background:var(--glass2);color:var(--text);border:1px solid var(--line);border-radius:11px;
padding:9px 12px;font-size:14px;backdrop-filter:blur(10px)}
button{cursor:pointer;font-weight:700;color:#04121a;border:0;background:linear-gradient(90deg,var(--cyan),var(--lime));
box-shadow:0 4px 22px rgba(34,211,238,.35);transition:transform .15s,box-shadow .15s}
button:hover{transform:translateY(-1px);box-shadow:0 8px 28px rgba(34,211,238,.5)}
body{padding-left:92px}
.sidebar{position:fixed;left:0;top:0;bottom:0;width:92px;z-index:40;display:flex;flex-direction:column;align-items:center;gap:6px;padding:18px 8px;background:rgba(5,8,20,.82);backdrop-filter:blur(20px);border-right:1px solid var(--line)}
.sideLogo{width:48px;height:48px;margin-bottom:18px;border-radius:14px;display:grid;place-items:center;font-size:27px;font-weight:900;color:#04121a;background:conic-gradient(from 210deg,var(--cyan),var(--violet),#ff4ecd,var(--cyan));box-shadow:0 0 28px rgba(167,139,250,.65)}
.sidebar a{width:76px;padding:10px 2px 8px;border-radius:14px;color:var(--muted);text-decoration:none;text-align:center;font-size:11px;font-weight:700}
.sidebar a i{display:block;font-style:normal;font-size:22px;line-height:1.15;color:#cddcff}
.sidebar a:hover,.sidebar a.active{background:linear-gradient(135deg,rgba(37,99,235,.75),rgba(124,58,237,.55));color:#fff;box-shadow:0 8px 24px rgba(59,130,246,.35)}
.agentPill{display:flex;align-items:center;gap:12px;min-width:min(430px,90vw);padding:11px 22px;border:1px solid rgba(163,230,53,.55);border-radius:18px;background:rgba(8,30,28,.55);box-shadow:inset 0 0 28px rgba(163,230,53,.08),0 0 24px rgba(163,230,53,.12)}
.agentPill b{color:var(--lime);font-size:17px}.agentPill span{display:block;color:var(--muted);font-size:12px;margin-top:2px}
main{display:grid;grid-template-columns:repeat(12,1fr);gap:16px;padding:16px 22px;max-width:1780px;margin:auto;position:relative}
main>section{display:contents}
main .card{margin-top:0!important;min-width:0}
.span3{grid-column:span 3}.span4{grid-column:span 4}.span6{grid-column:span 6}.span8{grid-column:span 8}.span12{grid-column:span 12}
.tabs,.overview{max-width:1780px}.tabs a.active{background:linear-gradient(90deg,#2563eb,#7c3aed);color:#fff;border-color:transparent}
.overview .card{min-height:128px}.coinIcon{display:inline-grid;place-items:center;width:38px;height:38px;border-radius:50%;margin-right:9px;color:#fff;font-size:21px;font-weight:900;vertical-align:middle}
.fgGauge{height:54px;border-radius:54px 54px 12px 12px;background:conic-gradient(from 270deg at 50% 100%,var(--red) 0 18%,#ff7a00 18% 36%,var(--amber) 36% 54%,var(--lime) 54% 72%,var(--green) 72% 90%,transparent 90%);mask:radial-gradient(ellipse at 50% 100%,transparent 54%,#000 55%);opacity:.9}
.moverTabs{display:flex;gap:6px}.moverTabs button{padding:5px 12px;font-size:12px}.moverTabs button.off{background:rgba(8,12,28,.6);color:var(--muted);border:1px solid var(--line);box-shadow:none}
.insight{display:flex;gap:11px;padding:10px 0;border-bottom:1px solid rgba(110,140,255,.13);line-height:1.45}.insight i{font-style:normal;color:var(--cyan)}
.metricRow{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;text-align:center}.metricRow b{display:block;font-size:25px}.metricRow span{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.1em}
@media(max-width:1100px){body{padding-left:0}.sidebar{display:none}.span3,.span4,.span6,.span8{grid-column:span 12}}
.card{background:linear-gradient(160deg,var(--glass2),var(--glass));border:1px solid var(--line);border-radius:20px;
padding:18px;backdrop-filter:blur(16px);box-shadow:0 18px 44px rgba(0,0,0,.45),inset 0 1px 0 rgba(255,255,255,.07);
animation:rise .7s cubic-bezier(.2,.8,.2,1) both}
@keyframes rise{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:none}}
.card h2{margin:0 0 13px;font-size:12px;letter-spacing:.22em;text-transform:uppercase;color:var(--muted);
display:flex;align-items:center;gap:9px}
.card h2::before{content:"";width:7px;height:7px;border-radius:2px;background:var(--cyan);box-shadow:0 0 10px var(--cyan)}
.hero{display:grid;grid-template-columns:1.2fr .8fr;gap:16px;align-items:center}
.big{font-size:54px;font-weight:800;letter-spacing:-.01em;line-height:1;
text-shadow:0 0 34px rgba(34,211,238,.35);font-variant-numeric:tabular-nums}
.bias{font-size:27px;font-weight:800;letter-spacing:.1em}
.long{color:var(--green);text-shadow:0 0 22px rgba(22,199,132,.6)}
.short{color:var(--red);text-shadow:0 0 22px rgba(251,44,77,.6)}
.wait{color:var(--amber);text-shadow:0 0 22px rgba(255,190,0,.55)}
.tier{display:inline-block;padding:4px 13px;border-radius:99px;font-size:12px;font-weight:800;letter-spacing:.14em;
border:1px solid var(--line);background:rgba(8,12,28,.6)}
.grid{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}
.stat{background:rgba(8,12,28,.55);border:1px solid var(--line);border-radius:14px;padding:11px 13px;transition:border-color .2s}
.stat:hover{border-color:rgba(34,211,238,.55)}
.stat b{display:block;font-size:19px;margin-top:4px;font-variant-numeric:tabular-nums}
.stat span{color:var(--muted);font-size:11px;letter-spacing:.12em;text-transform:uppercase}
canvas.chart{width:100%;height:340px;display:block}
.legend{display:flex;gap:16px;flex-wrap:wrap;color:var(--muted);font-size:12px;margin-top:8px}
.legend i{display:inline-block;width:16px;height:3px;border-radius:2px;vertical-align:middle;margin-right:6px}
.gaugeWrap{display:flex;align-items:center;gap:16px}
#gaugeArc{transition:stroke-dashoffset 1s cubic-bezier(.2,.8,.2,1)}
.ring{transform:rotate(-90deg)}#ringArc{transition:stroke-dashoffset 1s linear}
.bar{height:13px;background:rgba(8,12,28,.7);border:1px solid var(--line);border-radius:99px;overflow:hidden;position:relative}
.fill{height:100%;border-radius:99px;background:linear-gradient(90deg,var(--red),var(--amber),var(--green));
background-size:300px 100%;transition:width .8s cubic-bezier(.2,.8,.2,1)}
table{width:100%;border-collapse:collapse;font-size:13px;font-variant-numeric:tabular-nums}
td,th{padding:7px 7px;border-bottom:1px solid rgba(110,140,255,.13);text-align:left;white-space:nowrap}
th{color:var(--muted);font-size:11px;letter-spacing:.14em;text-transform:uppercase}
tbody tr{transition:background .15s}tbody tr:hover{background:rgba(34,211,238,.07)}
.scroll{max-height:420px;overflow:auto;scrollbar-width:thin;scrollbar-color:rgba(34,211,238,.4) transparent}
.pos{color:var(--green)}.neg{color:var(--red)}
.pill{display:inline-block;padding:3px 10px;border-radius:99px;background:rgba(8,12,28,.6);
border:1px solid var(--line);font-size:12px;margin:2px}
.reasons{font-size:13px;color:#cddcff;line-height:1.6;max-height:210px;overflow:auto}
.patgrid{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}
.pat{background:rgba(8,12,28,.55);border:1px solid var(--line);border-radius:14px;padding:12px}
.pat b.tf{font-size:16px;letter-spacing:.1em}
.regimeBig{font-size:30px;font-weight:800}
img.frame{width:100%;border-radius:14px;border:1px solid var(--line)}
.warn{color:var(--amber)}.tabs{display:flex;gap:8px;flex-wrap:wrap;padding:12px 26px 0;max-width:1560px;margin:auto;position:relative}
.tabs a{color:var(--muted);text-decoration:none;padding:8px 15px;border:1px solid var(--line);border-radius:99px;background:var(--glass);font-size:13px;font-weight:700}
.tabs a:hover{color:var(--text);border-color:var(--cyan)}
.overview{display:grid;grid-template-columns:repeat(5,1fr);gap:16px;padding:16px 26px 2px;max-width:1560px;margin:auto;position:relative}
.heat{display:grid;grid-template-columns:repeat(10,1fr);gap:5px}
.heat div{border-radius:8px;padding:7px 4px;font-size:10px;text-align:center;color:#fff;overflow:hidden}
.statusbar{position:sticky;bottom:0;z-index:20;display:flex;gap:22px;flex-wrap:wrap;padding:10px 26px;background:rgba(6,9,20,.8);backdrop-filter:blur(16px);border-top:1px solid var(--line);color:var(--muted);font-size:12px}
@media(max-width:1000px){.overview{grid-template-columns:repeat(2,1fr)}}
footer{padding:0 26px 24px;color:var(--muted);font-size:12px;max-width:1560px;margin:auto}
.kv{display:flex;justify-content:space-between;padding:6px 0;border-bottom:1px solid rgba(110,140,255,.12);font-size:14px}
.kv span{color:var(--muted)}
.plans{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin:6px 0 14px}
.plan{background:rgba(8,12,28,.55);border:1px solid var(--line);border-radius:16px;padding:18px;position:relative}
.plan.best{border-color:rgba(163,230,53,.6);box-shadow:0 0 26px rgba(163,230,53,.14)}
.plan .tag{position:absolute;top:-11px;right:16px;background:linear-gradient(90deg,var(--lime),var(--green));color:#04121a;
font-size:11px;font-weight:900;letter-spacing:.12em;padding:3px 11px;border-radius:99px}
.plan h3{margin:0 0 4px;font-size:15px;letter-spacing:.14em;text-transform:uppercase;color:var(--muted)}
.plan .price{font-size:42px;font-weight:800;line-height:1.05}
.plan .per{color:var(--muted);font-size:13px}
.plan ul{margin:12px 0 0;padding-left:18px;color:#cddcff;font-size:13.5px;line-height:1.75}
.activateRow{display:flex;gap:9px;flex-wrap:wrap;align-items:center}
.activateRow input{flex:1;min-width:240px;letter-spacing:.08em}
@media(max-width:1000px){.plans{grid-template-columns:1fr}}
@media(max-width:1000px){main{grid-template-columns:1fr}.grid{grid-template-columns:repeat(2,1fr)}
.patgrid{grid-template-columns:repeat(2,1fr)}.hero{grid-template-columns:1fr}.big{font-size:42px}}
</style></head><body>
<div class="orb" style="width:340px;height:340px;background:#7c3aed;top:-120px;right:6%"></div>
<div class="orb" style="width:280px;height:280px;background:#0891b2;bottom:-100px;left:2%;animation-delay:-6s"></div>
<aside class="sidebar" aria-label="AngleForge navigation">
<div class="sideLogo">∠</div>
<a class="active" href="#overview"><i>⌂</i>Home</a>
<a href="#scannerCard"><i>◎</i>Scanner</a>
<a href="#aiCard"><i>◉</i>AI</a>
<a href="#chartCard"><i>⌁</i>Charts</a>
<a href="#futuresCard"><i>▦</i>Futures</a>
<a href="#journalCard"><i>▤</i>Journal</a>
<a href="#executorCard"><i>⚙</i>Settings</a>
<a href="#proCard"><i>★</i>Pro</a>
<a href="#aboutCard"><i>ⓘ</i>About</a>
</aside>
<header><div class="logo"><div class="mark">∠</div><div>
<h1>ANGLE<span>FORGE</span> <span style="-webkit-text-fill-color:#eef2ff;color:#eef2ff">v3.0</span></h1>
<div class="sub">Autonomous Crypto Market Intelligence · Hybrid AI Research Engine</div></div></div>
<div class="agentPill"><span class="dot"></span><div><b>AI Agent Active</b><span id="agentStatus">loading agent status…</span></div></div>
<div class="live"><span id="clock">live</span>
<select id="symbol"><option>BTCUSDT</option><option>ETHUSDT</option><option>SOLUSDT</option><option>BNBUSDT</option><option>XRPUSDT</option></select>
<select id="tf"><option>1m</option><option>5m</option><option selected>15m</option><option>1h</option><option>4h</option><option>1d</option><option>1w</option></select></div></header>
<nav class="tabs">
<a class="active" href="#overview">Overview</a><a href="#scannerCard">Market Scanner</a>
<a href="#aiCard">AI Intelligence</a><a href="#chartCard">Charts &amp; Analysis</a>
<a href="#futuresCard">Futures &amp; Liquidity</a><a href="#backtestCard">Backtest</a>
<a href="#journalCard">Research Journal</a><a href="#verifyCard">Verification Engine</a><a href="#accuracyCard">Accuracy Center</a><a href="#executorCard">Settings</a></nav>
<div class="overview" id="overview">
<div class="card"><h2><span class="coinIcon" style="background:#f7931a">₿</span>BTC</h2><div class="bias" id="ovBtc">—</div><canvas id="sparkBtc" width="260" height="46" style="width:100%;height:46px"></canvas><div class="sub" id="ovBtcChg"></div></div>
<div class="card"><h2><span class="coinIcon" style="background:#627eea">Ξ</span>ETH</h2><div class="bias" id="ovEth">—</div><canvas id="sparkEth" width="260" height="46" style="width:100%;height:46px"></canvas><div class="sub" id="ovEthChg"></div></div>
<div class="card"><h2>Total market cap</h2><div class="bias" id="ovMcap">—</div><div class="sub" id="ovMcapSub">CoinGecko global</div></div>
<div class="card"><h2>24h volume</h2><div class="bias" id="ovVol">—</div><div class="sub" id="ovVolSub">CoinGecko global</div></div>
<div class="card"><h2>Fear &amp; Greed</h2><div class="fgGauge"></div><div class="bias" id="ovFg" style="margin-top:-34px;text-align:center">—</div><div class="sub" id="ovFgSub">alternative.me</div></div>
</div>
<main>
<section>
<div class="card span8" style="order:3"><h2>Live market</h2><div class="hero">
<div><div class="big" id="price">—</div><div id="angle" class="sub" style="margin-top:8px">loading live data…</div>
<div style="margin-top:12px"><span class="tier" id="tier">—</span> <span class="sub" id="confidence"></span></div>
<div class="sub" style="margin-top:8px;line-height:1.55"><b>Observation</b> (LONG/SHORT + WATCH/SIGNAL) = technical observation only.<br>
<b>NO VERIFIED FINDING</b> = validated evidence is not sufficient yet.<br>
<b>VERIFIED RESEARCH</b> = historical testing + independent evidence passed.</div></div>
<div class="gaugeWrap">
<svg width="150" height="92" viewBox="0 0 150 92">
<defs><linearGradient id="gg" x1="0" x2="1"><stop offset="0" stop-color="#fb2c4d"/>
<stop offset=".5" stop-color="#ffbe00"/><stop offset="1" stop-color="#16c784"/></linearGradient></defs>
<path d="M12 84 A66 66 0 0 1 138 84" fill="none" stroke="rgba(110,140,255,.18)" stroke-width="13" stroke-linecap="round"/>
<path id="gaugeArc" d="M12 84 A66 66 0 0 1 138 84" fill="none" stroke="url(#gg)" stroke-width="13"
stroke-linecap="round" stroke-dasharray="208" stroke-dashoffset="104"/>
<text id="scoreText" x="75" y="72" text-anchor="middle" fill="#eef2ff" font-size="25" font-weight="800">—</text>
<text x="75" y="89" text-anchor="middle" fill="#8fa3cc" font-size="9" letter-spacing="2">TREND SCORE</text></svg>
<div><div class="bias" id="bias">—</div><div class="sub" id="confluence"></div></div></div></div>
<div class="grid" style="margin-top:16px">
<div class="stat"><span>Volume</span><b id="volume">—</b></div>
<div class="stat"><span>RSI 14</span><b id="rsi">—</b></div>
<div class="stat"><span>ATR 14</span><b id="atr">—</b></div>
<div class="stat"><span>Tradeable</span><b id="tradeable">—</b></div>
<div class="stat"><span>Stop / invalidation</span><b id="stop">—</b></div>
<div class="stat"><span>Target</span><b id="target">—</b></div>
<div class="stat"><span>Reward : risk</span><b id="rr">—</b></div>
<div class="stat"><span>Cost estimate</span><b id="cost">—</b></div></div>
<p id="entry" style="line-height:1.55"></p>
<div class="sub">PRICE BETWEEN STOP AND TARGET</div>
<div class="bar" style="margin-top:6px"><div class="fill" id="progress" style="width:50%"></div></div>
<div id="patterns" style="margin-top:12px"></div></div>

<div class="card span8" style="order:1" id="chartCard"><h2 id="chartTitle">Live market — BTCUSDT 15M</h2>
<div style="display:flex;gap:7px;margin-bottom:10px" id="tfButtons"></div>
<canvas class="chart" id="chart" width="1080" height="340"></canvas>
<div class="legend"><span><i style="background:#22d3ee"></i>EMA 9</span>
<span><i style="background:#ff7a00"></i>EMA 50</span><span><i style="background:#a78bfa"></i>EMA 200</span>
<span><i style="background:#a3e635"></i>Angle (20-candle regression)</span>
<span><i style="background:#fb2c4d"></i>Support / resistance</span></div></div>

<div class="card span12" style="order:11"><h2>Pattern intelligence — every timeframe</h2>
<div class="patgrid" id="patgrid"><div class="pat">loading…</div></div>
<div class="sub" style="margin-top:10px">Patterns are identified on every timeframe. A trade signal needs every gate to pass — identification is not a signal.</div></div>

<div class="card span4" style="order:8" id="aiCard"><h2>AI Research Analysis</h2>
<div id="aiSummary" class="reasons">loading live evidence…</div><div class="reasons" id="mtf" style="margin-top:10px">loading…</div></div>

<div class="card span4" style="order:12"><h2>Why — every point explained</h2><div class="reasons" id="reasons"></div></div>
</section>
<section>
<div class="card span4" style="order:2"><h2>Regime — BTC vs 100-day average</h2>
<div class="regimeBig" id="regimeState">—</div>
<div class="kv"><span>BTC close (daily)</span><b id="regimeClose">—</b></div>
<div class="kv"><span>100-day average</span><b id="regimeMa">—</b></div>
<div class="kv"><span>Distance</span><b id="regimeDist">—</b></div>
<canvas id="regimeChart" width="520" height="110" style="width:100%;height:110px;margin-top:10px"></canvas>
<div class="sub" id="regimeNote"></div></div>

<div class="card span4" style="order:15"><h2>Order book intelligence — display only</h2>
<div id="orderbook" class="reasons">loading…</div></div>

<div class="card span4" style="order:16"><h2>Market breadth — 80 coins</h2>
<div id="breadth" class="reasons">loading…</div></div>

<div class="card span4" style="order:17"><h2>Volatility · correlation · data quality</h2>
<div id="volcorr" class="reasons">loading…</div></div>

<div class="card span4" style="order:18" id="futuresCard"><h2>Futures intelligence — OKX public</h2>
<div id="futures" class="reasons">loading…</div></div>

<div class="card span4" style="order:19"><h2>Cross-exchange intelligence</h2>
<div id="xexchange" class="reasons">loading…</div></div>

<div class="card span4" style="order:5"><h2>Top movers (24h)</h2><div class="moverTabs"><button id="moversGain">Gainers</button><button id="moversLose" class="off">Losers</button></div><div id="movers" class="reasons" style="margin-top:10px">loading…</div></div>
<div class="card span4" style="order:6"><h2>Market heatmap — 80 coins 24h</h2><div class="heat" id="heatmap"></div></div>
<div class="card span4" style="order:7"><h2>Exchange health — real ping</h2><div id="health" class="reasons">loading…</div></div>
<div class="card span4" style="order:20"><h2>Smart alerts</h2>
<div id="alerts" class="reasons">loading…</div></div>

<div class="card span4" style="order:21"><h2>News headlines — no sentiment score</h2>
<div id="news" class="reasons">loading…</div></div>

<div class="card span4" style="order:4"><h2>Entry window</h2>
<div style="display:flex;align-items:center;gap:18px">
<svg class="ring" width="96" height="96" viewBox="0 0 96 96">
<circle cx="48" cy="48" r="40" fill="none" stroke="rgba(110,140,255,.18)" stroke-width="9"/>
<circle id="ringArc" cx="48" cy="48" r="40" fill="none" stroke="#22d3ee" stroke-width="9"
stroke-linecap="round" stroke-dasharray="251" stroke-dashoffset="0"/></svg>
<div><div style="font-size:26px;font-weight:800" id="countdown">—</div>
<div class="sub">to candle close · re-check at the close, never chase mid-candle</div></div></div></div>

<div class="card span4" id="executorCard" style="order:22"><h2>Executor — chart control · Settings</h2>
<div style="display:flex;gap:8px"><input id="cmd" style="flex:1" placeholder="scroll down · zoom in · open ETH">
<button id="run">Run</button></div>
<label class="sub"><input type="checkbox" id="live"> Live action (confirm) — dry-run is default. Trades are always blocked.</label>
<p class="sub" id="cmdOut"></p>
<img class="frame" id="frame" src="/api/frame" alt="Latest screen frame captured by AngleForge">
<div class="sub">What the tool sees — latest captured screen frame.</div></div>

<div class="card span8" style="order:23" id="scannerCard"><h2>Scanner — top 80 liquid coins</h2>
<div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px">
<input id="scanQ" placeholder="Search coin…" style="flex:1;min-width:140px">
<select id="scanFilter"><option value="all">All 80</option><option value="gainers">Gainers</option>
<option value="losers">Losers</option><option value="volume">By volume</option></select>
<select id="scanPer"><option>10</option><option selected>20</option><option>40</option><option>80</option></select>
<button id="scanPrev" class="off">‹ Prev</button><span class="sub" id="scanPageInfo" style="align-self:center">—</span>
<button id="scanNext" class="off">Next ›</button></div>
<div class="scroll"><table id="scanner"></table></div>
<div class="sub" id="scannerNote" style="margin-top:8px"></div></div>

<div class="card span4" style="order:24" id="journalCard"><h2>Research Journal — paper confirmation</h2>
<table id="paper"></table>
<button id="record" style="margin-top:12px">Paper-record current signal</button>
<div class="reasons" id="findings" style="margin-top:12px">loading findings…</div>
<div class="reasons" id="journal" style="margin-top:12px"></div></div>

<div class="card span4" style="order:9" id="backtestCard"><h2>Backtest performance — honest record</h2><div id="backtest" class="reasons"></div></div>
<div class="card span4" style="order:10"><h2>Recent insights — evidence only</h2><div id="insights" class="reasons">loading live evidence…</div><div class="sub">Insights come from live alerts, headlines and verification. No invented confidence.</div></div>


<div class="card span8" style="order:13" id="verifyCard"><h2>Verification Engine — 7 evidence layers</h2>
<div id="verify" class="reasons">loading…</div></div>

<div class="card span12" style="order:14" id="accuracyCard"><h2>Accuracy Center — recorded evidence only</h2>
<div id="accuracy" class="reasons">loading…</div></div>

<div class="card span12" style="order:25" id="proCard"><h2>AngleForge Pro — pricing &amp; activation</h2>
<div class="plans">
<div class="plan"><h3>Pro Monthly</h3>
<div class="price">$49</div><div class="per">per month · cancel anytime</div>
<ul><li>Full AI research</li><li>Live market scanner</li><li>Futures intelligence</li><li>Desktop alerts</li></ul></div>
<div class="plan best"><span class="tag">BEST VALUE</span><h3>Pro Lifetime</h3>
<div class="price">$249</div><div class="per">one-time payment · lifetime license</div>
<ul><li>Full AI research</li><li>Live market scanner</li><li>Futures intelligence</li><li>Desktop alerts</li>
<li>Software updates included</li><li>Activation on 1 device</li></ul></div>
</div>
<div class="activateRow">
<input id="licenseKey" placeholder="Enter license key — AF1.…" autocomplete="off" spellcheck="false">
<button id="activateBtn">Activate Pro</button></div>
<p class="sub" id="activateOut" style="margin-top:10px">Keys are <b>cryptographically signed</b> and verified offline on this device; seat (1 device) and revocation are checked against the activation record. Payment (Gumroad) and the hosted activation server connect at the <b>Pro launch</b> — no license is being sold today, so only test keys verify right now.</p>
<p class="sub">Lifetime terms: software updates included for the lifetime of the product. AI API / cloud usage is <b>not</b> included — AngleForge is a zero-dependency MCP tool and the AI brain is your own host agent, so its API/cloud costs stay yours. License activation covers <b>1 device</b> on both plans; a second device is blocked — deactivate the old device first to move. "Lifetime" means the lifetime of the product, not a guarantee of uninterrupted service forever. Analysis only, not financial advice; no profit guarantee on any plan.</p>
</div>
</section></main>
<div class="statusbar"><span><span class="dot" style="display:inline-block"></span> System Online</span><span id="stLast">last scan —</span><span id="stNext">next paper scan —</span><span id="stSources">data sources: checking…</span><span>AI Engine: Active · evidence gates on</span><span style="margin-left:auto;color:#eef2ff">★ ANGLEFORGE v3.0 · Smarter. Deeper. Always On.</span></div>
<footer id="aboutCard">Analysis only — AngleForge never places trades and is not financial advice. No profit guarantee.
Data: Binance public API, live. Every number is live or recorded; missing data stays empty, nothing is invented for display.</footer>
<script>
const $=id=>document.getElementById(id);
const fmt=x=>x==null?'—':Number(x).toLocaleString(undefined,{maximumFractionDigits:2});
const fmtPrice=x=>x==null?'—':Number(x).toLocaleString(undefined,{minimumFractionDigits:x<1?4:x<10?3:2,maximumFractionDigits:x<1?4:x<10?3:2});
let nextClose=null,tfMinutes=15;
const TFMIN={'1m':1,'5m':5,'15m':15,'1h':60,'4h':240,'1d':1440,'1w':10080};
function drawChart(d){
 const cv=$('chart'),ctx=cv.getContext('2d'),W=cv.width,H=cv.height;
 ctx.clearRect(0,0,W,H);
 const cs=d.candles;if(!cs.length)return;
 const padR=74,padT=14,volH=52,plotH=H-padT-volH-16,plotW=W-padR-8;
 let lo=1/0,hi=-1/0,vmax=0;
 cs.forEach(c=>{lo=Math.min(lo,c.low);hi=Math.max(hi,c.high);vmax=Math.max(vmax,c.volume)});
 [d.support,d.resistance].forEach(v=>{if(v){lo=Math.min(lo,v);hi=Math.max(hi,v)}});
 const span=(hi-lo)||1;lo-=span*.04;hi+=span*.04;
 const X=i=>8+plotW*(i+.5)/cs.length, Y=p=>padT+plotH*(hi-p)/(hi-lo);
 const bw=Math.max(2,plotW/cs.length*.62);
 ctx.strokeStyle='rgba(110,140,255,.12)';ctx.fillStyle='#8fa3cc';ctx.font='11px Segoe UI';
 for(let g=0;g<=4;g++){const p=lo+(hi-lo)*g/4,y=Y(p);
  ctx.beginPath();ctx.moveTo(8,y);ctx.lineTo(8+plotW,y);ctx.stroke();
  ctx.fillText(fmt(p),14+plotW,y+4)}
 cs.forEach((c,i)=>{const up=c.close>=c.open,col=up?'#16c784':'#fb2c4d';
  ctx.strokeStyle=col;ctx.fillStyle=col;
  ctx.beginPath();ctx.moveTo(X(i),Y(c.high));ctx.lineTo(X(i),Y(c.low));ctx.stroke();
  const y1=Y(Math.max(c.open,c.close)),y2=Y(Math.min(c.open,c.close));
  ctx.fillRect(X(i)-bw/2,y1,bw,Math.max(1.5,y2-y1));
  ctx.globalAlpha=.55;const vh=volH*c.volume/vmax;
  ctx.fillRect(X(i)-bw/2,H-8-vh,bw,vh);ctx.globalAlpha=1});
 const line=(series,col)=>{ctx.strokeStyle=col;ctx.lineWidth=1.8;ctx.beginPath();let started=false;
  series.forEach((v,i)=>{if(v==null)return;const x=X(i),y=Y(v);
   started?ctx.lineTo(x,y):ctx.moveTo(x,y);started=true});ctx.stroke();ctx.lineWidth=1};
 line(d.ema200,'#a78bfa');line(d.ema50,'#ff7a00');line(d.ema9,'#22d3ee');
 const a=d.angle_line;ctx.strokeStyle='#a3e635';ctx.lineWidth=2.4;
 ctx.shadowColor='#a3e635';ctx.shadowBlur=9;ctx.beginPath();
 ctx.moveTo(X(a.from_index),Y(a.from_price));ctx.lineTo(X(a.to_index),Y(a.to_price));ctx.stroke();
 ctx.shadowBlur=0;ctx.lineWidth=1;
 [[d.support,'SUPPORT'],[d.resistance,'RESISTANCE']].forEach(([v,label])=>{
  if(!v)return;ctx.strokeStyle='rgba(251,44,77,.75)';ctx.setLineDash([6,5]);
  ctx.beginPath();ctx.moveTo(8,Y(v));ctx.lineTo(8+plotW,Y(v));ctx.stroke();ctx.setLineDash([]);
  ctx.fillStyle='#fb2c4d';ctx.fillText(label,12,Y(v)-5)});
}
function drawRegime(d){
 const cv=$('regimeChart'),ctx=cv.getContext('2d'),W=cv.width,H=cv.height;
 ctx.clearRect(0,0,W,H);
 const all=d.closes.concat(d.ma100_series.filter(v=>v!=null));
 let lo=Math.min(...all),hi=Math.max(...all);const span=(hi-lo)||1;lo-=span*.05;hi+=span*.05;
 const X=i=>6+(W-12)*i/(d.closes.length-1),Y=p=>8+(H-16)*(hi-p)/(hi-lo);
 const line=(s,col,glow)=>{ctx.strokeStyle=col;ctx.lineWidth=2;
  if(glow){ctx.shadowColor=col;ctx.shadowBlur=8}
  ctx.beginPath();let st=false;s.forEach((v,i)=>{if(v==null)return;
   st?ctx.lineTo(X(i),Y(v)):ctx.moveTo(X(i),Y(v));st=true});ctx.stroke();ctx.shadowBlur=0};
 line(d.ma100_series,'#ffbe00',false);line(d.closes,'#22d3ee',true);
}
async function refresh(){
 const symbol=$('symbol').value,tf=$('tf').value;tfMinutes=TFMIN[tf]||15;
 $('clock').textContent=new Date().toLocaleString(undefined,{month:'short',day:'numeric',year:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit'});$('chartTitle').textContent=`Live market — ${symbol} ${tf.toUpperCase()}`;
 try{
  const a=await(await fetch(`/api/analyze?symbol=${symbol}&timeframe=${tf}`)).json();
  $('price').textContent=fmt(a.price);
  $('angle').textContent=`${a.symbol} ${a.timeframe} · angle ${a.angle.label} (${a.angle.slope_pct_per_candle}%/candle, ~${a.angle.visual_degrees}°)`;
  $('bias').textContent=a.bias;$('bias').className='bias '+(a.bias=='LONG'?'long':a.bias=='SHORT'?'short':'wait');
  $('confidence').textContent='confidence '+a.confidence;
  $('tier').textContent=a.signal_tier;$('tier').style.color=a.signal_tier=='SIGNAL'?'#16c784':a.signal_tier=='WATCH'?'#ffbe00':'#fb2c4d';
  $('confluence').textContent='confluence '+a.confluence_score+'/100 · 70+ with all gates = signal';
  $('scoreText').textContent=(a.trend_score>0?'+':'')+a.trend_score;
  $('gaugeArc').style.strokeDashoffset=208*(1-(a.trend_score+100)/200);
  $('volume').textContent=a.indicators.volume_ratio+'x · bias '+a.indicators.volume_bias;
  $('rsi').textContent=fmt(a.indicators.rsi14);$('atr').textContent=fmt(a.indicators.atr14);
  $('tradeable').innerHTML=a.tradeable?'<span class="long">YES</span>':'<span class="warn">NO — wait</span>';
  $('stop').textContent=fmt(a.stop_invalidation);$('target').textContent=fmt(a.target);
  $('rr').textContent=a.risk_reward??'—';$('cost').textContent=(a.cost_r_estimate??'—')+'R';
  $('entry').textContent=a.entry_window;
  const lo=Math.min(a.stop_invalidation,a.target),hi=Math.max(a.stop_invalidation,a.target);
  $('progress').style.width=Math.max(0,Math.min(100,(a.price-lo)/(hi-lo)*100))+'%';
  $('patterns').innerHTML=(a.indicators.patterns.map(p=>`<span class="pill">${p.name}</span>`).join('')||'<span class="pill">no candle pattern</span>')
   +`<span class="pill">POC ${fmt(a.indicators.volume_profile.poc)}</span><span class="pill">divergence ${a.indicators.rsi_divergence.type||'none'}</span>`
   +`<span class="pill">support ${fmt(a.indicators.support)}</span><span class="pill">resistance ${fmt(a.indicators.resistance)}</span>`;
  $('reasons').innerHTML=a.reasons.map(r=>'• '+r).join('<br>');
  $('aiSummary').innerHTML=`<div class="bias ${a.bias=='LONG'?'long':a.bias=='SHORT'?'short':'wait'}">${a.bias} · ${a.signal_tier}</div>
   <div>Confluence ${a.confluence_score}/100 · trend score ${a.trend_score} · confidence ${a.confidence}</div>
   <div class="sub">Score is evidence ranking, not a probability or profit promise.</div>`
   +a.reasons.slice(0,3).map(r=>'✓ '+r).join('<br>');
  nextClose=new Date(a.data_time_utc).getTime();
 }catch(e){$('angle').textContent='Live data error: '+e}
 try{drawChart(await(await fetch(`/api/candles?symbol=${symbol}&timeframe=${tf}`)).json())}catch(e){}
 try{
  const r=await(await fetch('/api/regime')).json();
  $('regimeState').innerHTML=r.gate_open?'<span class="long">GATE OPEN</span>':'<span class="short">GATE CLOSED</span>';
  $('regimeClose').textContent=fmt(r.btc_close);$('regimeMa').textContent=fmt(r.btc_ma100);
  $('regimeDist').innerHTML=`<span class="${r.distance_pct>=0?'pos':'neg'}">${r.distance_pct}%</span>`;
  $('regimeNote').textContent=r.gate_open
   ?'BTC above its 100-day average — main signals may be sized at 0.5% risk.'
   :'BTC below its 100-day average — signals record as shadow only, size stays zero.';
  drawRegime(r);
 }catch(e){$('regimeNote').textContent='Regime data unavailable: '+e}
 try{
  const p=await(await fetch(`/api/patterns-all?symbol=${symbol}`)).json();
  $('patgrid').innerHTML=p.cards.map(c=>`<div class="pat"><b class="tf">${c.timeframe}</b>
   <div class="sub">${c.error?'data unavailable':c.structure.trend+' structure'+(c.structure.events.length?' · '+c.structure.events.join(', '):'')}</div>
   ${c.patterns.length?c.patterns.map(x=>`<div style="margin-top:8px"><b>${x.pattern.replaceAll('_',' ')}</b>
    <span class="${x.direction=='LONG'?'pos':'neg'}">${x.direction}</span> <span class="sub">${x.status}</span>
    <div class="sub">entry ${fmt(x.entry)} · invalidation ${fmt(x.invalidation)}<br>
    measured target ${fmt(x.target_measured_move)} · R:R ${x.risk_reward??'—'}</div></div>`).join('')
    :'<div class="sub" style="margin-top:8px">no pattern — no setup</div>'}</div>`).join('');
 }catch(e){}
 try{
  const i=await(await fetch(`/api/intelligence?symbol=${symbol}&timeframe=${tf}`)).json();
  const ob=i.orderbook;
  $('orderbook').innerHTML=ob.error?('data unavailable: '+ob.error):
   `imbalance <b>${ob.imbalance}</b> (${ob.imbalance_label}) · spread ${ob.spread_pct}%<br>
    bid wall ${fmt(ob.bid_wall.price)} ($${fmt(ob.bid_wall.notional)}) · ask wall ${fmt(ob.ask_wall.price)} ($${fmt(ob.ask_wall.notional)})<br>
    <span class="warn">${ob.note}</span>`;
  const b=i.breadth;
  $('breadth').innerHTML=b.error?b.error:
   `<b>${b.up}/${b.coins} up</b> (${b.up_pct}%) · ${b.label}<br>
    BTC ${b.btc_change_24h_pct}% vs alt avg ${b.alt_avg_change_24h_pct}%<br>
    strongest ${b.strongest.map(r=>r.symbol+' '+r.change_24h_pct+'%').join(' · ')}<br>
    weakest ${b.weakest.map(r=>r.symbol+' '+r.change_24h_pct+'%').join(' · ')}`;
  $('mtf').textContent=i.mtf.explanation||i.mtf.error||'—';
  const v=i.volatility,c=i.correlation,q=i.data_quality;
  $('volcorr').innerHTML=
   `volatility <b>${v.regime||'—'}</b> · ATR ${v.atr_pct_of_price??'—'}% of price · percentile ${v.percentile_120??'—'} · expansion ${v.expansion_5_candles_pct??'—'}%<br>
    correlation BTC 90d ${c.corr_btc_90d??'—'} · ETH 90d ${c.corr_eth_90d??'—'}${c.unusual_change?' · <span class="warn">unusual correlation shift</span>':''}<br>
    data quality <b>${q.status||'—'}</b> · missing candles ${q.missing_candles??'—'} · last close age ${q.last_close_age_seconds??'—'}s`;
  const f=i.futures;
  const fh=f.funding_history||{},oh=f.open_interest_history||{},lq=f.liquidations||{};
  $('futures').innerHTML=f.error?f.error:
   `funding ${f.funding_rate_pct??'—'}% · open interest $${f.open_interest_usd?fmt(f.open_interest_usd/1e6):'—'}M · long/short accounts ${f.long_short_account_ratio??'—'}<br>
    funding history (${fh.periods??0} periods): avg ${fh.average_pct??'—'}% · range ${fh.min_pct??'—'}% to ${fh.max_pct??'—'}%<br>
    open interest 24h: ${oh.change_24h_pct==null?'—':(oh.change_24h_pct>=0?'+':'')+oh.change_24h_pct+'%'}<br>
    liquidations (recent filled, OKX): ${lq.error?lq.error:`${lq.events} events · long ${lq.long_liquidations} (${lq.long_contracts} contracts) · short ${lq.short_liquidations} (${lq.short_contracts} contracts)`}<br>
    <span class="warn">${f.note}</span>`;
  const x=i.cross_exchange;
  $('xexchange').innerHTML=x.venues.map(v=>v.status=='OK'
   ?`<b>${v.exchange}</b> <span class="pos">OK</span> ${fmt(v.price)} · spread ${v.spread_pct??'—'}% · vol $${v.quote_volume_24h?fmt(v.quote_volume_24h/1e6):'—'}M`
   :`<b>${v.exchange}</b> <span class="neg">FAIL</span> ${v.error}`).join('<br>')
   +`<br>price spread across connected venues: ${x.price_spread_pct??'—'}% · <span class="warn">${x.note}</span>`;
  $('alerts').innerHTML=i.smart_alerts.alerts.length
   ?i.smart_alerts.alerts.map(x=>'• '+x).join('<br>')
   :'No smart alert right now — unusual volume, volatility, breadth or timeframe conflict would appear here and be journaled.';
  window._insightAlerts=i.smart_alerts.alerts||[];window._insightNews=i.news.headlines||[];renderInsights();
  $('news').innerHTML=(i.news.headlines.map(h=>`• [${h.source}] ${h.title}${h.event_flags.length?' <span class="warn">['+h.event_flags.join(', ')+']</span>':''}`).join('<br>')
   ||'headlines unavailable')+`<br><span class="warn">${i.news.note}</span>`;
 }catch(e){$('orderbook').textContent='Intelligence data unavailable: '+e}
 try{
  const s=await(await fetch('/api/scanner80')).json();
  await renderScannerPage();
  $('scannerNote').textContent=s.note;
  window._scannerRows=s.rows;renderMovers(window._moverMode||'gain');
  $('heatmap').innerHTML=s.rows.map(r=>{const c=r.change_24h_pct??0;
   const bg=c>=0?`rgba(22,199,132,${Math.min(.9,.25+Math.abs(c)/25)})`:`rgba(251,44,77,${Math.min(.9,.25+Math.abs(c)/25)})`;
   return `<div style="background:${bg}" title="${r.symbol} ${c}%">${r.symbol.replace('USDT','')}<br>${c.toFixed(1)}%</div>`}).join('');
 }catch(e){$('scannerNote').textContent='Scanner data unavailable: '+e}
 try{
  const p=await(await fetch('/api/paper')).json();
  $('paper').innerHTML='<tr><th>#</th><th>Signal</th><th>Entry</th><th>Status</th><th>R</th></tr>'+
   (p.results.slice(-8).map(r=>`<tr><td>${r.id}</td><td>${r.symbol} ${r.timeframe} ${r.bias}</td><td>${fmt(r.entry_price)}</td><td>${r.status}</td><td>${r.r_after_costs??'—'}</td></tr>`).join('')
   ||'<tr><td colspan="5">No paper signals recorded yet — the journal stays honest, losses included.</td></tr>');
 }catch(e){}
 try{
  const j=await(await fetch('/api/journal')).json();
  $('journal').textContent=j.card||'';
 }catch(e){}
 try{
  const b=await(await fetch('/api/backtest-summary')).json();
  $('backtest').innerHTML=b.error?b.error:`<div class="metricRow"><div><span>Win rate</span><b>${b.win_rate_pct}%</b></div><div><span>Average</span><b>${b.average_r}R</b></div><div><span>Max drawdown</span><b>${b.max_drawdown_r}R</b></div></div>
   <p><b>${b.total_trades} trades</b> · total ${b.total_r}R · best streak ${b.best_win_streak}W · worst ${b.worst_loss_streak}L</p><span class="warn">${b.warning||''}</span>`;
 }catch(e){}
 try{
  const v=await(await fetch(`/api/verification?symbol=${symbol}&timeframe=${tf}`)).json();
  window._verifyState=`${v.finding_state} · evidence agreement ${v.evidence_agreement_pct??'—'}%`;renderInsights();
  const icon={agree:'<span class="pos">AGREE</span>',disagree:'<span class="neg">DISAGREE</span>',
   neutral:'<span class="warn">NEUTRAL</span>',missing:'<span class="warn">MISSING</span>'};
  $('verify').innerHTML=`<b class="${v.finding_state=='VERIFIED RESEARCH'?'pos':'warn'}">${v.finding_state}</b>`
   +`<br>Observation: <b>${v.observation}</b> — ${v.observation_meaning}`
   +(v.finding_reasons.length?' — '+v.finding_reasons.join(' · '):'')+'<br>'
   +`<span class="warn">${v.llm_rule}</span><br>`
   +`<b>Evidence agreement ${v.evidence_agreement_pct??'—'}%</b> · ${v.counts.agree} agree · ${v.counts.disagree} disagree · ${v.counts.neutral} neutral · ${v.counts.missing} missing<br>`
   +v.layers.map(l=>`${icon[l.status]} <b>${l.layer}</b> — ${l.evidence}`).join('<br>')
   +`<br><span class="warn">${v.agreement_note}</span>`;
 }catch(e){$('verify').textContent='Verification unavailable: '+e}
 try{
  const ac=await(await fetch('/api/accuracy')).json();
  $('accuracy').innerHTML='<b>Datasets (kept separate, never merged)</b><br>'
   +ac.datasets.map(d=>`${d.dataset}: ${d.trades} trades · win ${d.win_rate_pct}% · PF ${d.profit_factor} · expectancy ${d.expectancy_r}R · max DD ${d.max_drawdown_r}R · coverage ${d.data_coverage_pct}%`).join('<br>')
   +'<br><b>Confidence calibration (score bands)</b><br>'
   +ac.confidence_calibration.map(c=>`score ${c.score_band}: ${c.trades} trades · win ${c.win_rate_pct}% · expectancy ${c.expectancy_r}R`).join('<br>')
   +`<br><span class="warn">${ac.calibration_note}</span>`
   +`<br><b>Brier score</b> ${ac.brier.brier_score} (n=${ac.brier.n}) — ${ac.brier.source}`
   +`<br><b>Precision / recall</b> — ${ac.precision_recall.note}`
   +'<br><b>Regime performance</b><br>'
   +ac.regime_performance.map(r=>`${r.regime}: ${r.trades} trades · win ${r.win_rate_pct}% · expectancy ${r.expectancy_r}R`).join('<br>')
   +'<br><b>Timeframe performance</b><br>'
   +ac.timeframe_performance.map(r=>`${r.timeframe}${r.dataset?' ('+r.dataset+')':''}: ${r.trades} trades · win ${r.win_rate_pct}% · expectancy ${r.expectancy_r}R`).join('<br>')
   +`<br><b>Failed predictions</b> (${ac.failed_predictions.dataset}): ${ac.failed_predictions.losses}/${ac.failed_predictions.of_trades} losses · ${ac.failed_predictions.stop_outs} stop-outs · avg loss ${ac.failed_predictions.avg_loss_r}R`
   +'<br>worst symbols '+ac.failed_predictions.worst_symbols.map(w=>`${w.symbol} ${w.losses}L ${w.net_r}R`).join(' · ')
   +`<br><b>Paper journal</b>: ${ac.paper_journal.recorded} recorded · ${ac.paper_journal.decided} decided — ${ac.paper_journal.note}`
   +`<br><b>ML classifier: ${ac.ml_classifier.status}</b> — ${ac.ml_classifier.reason}`
   +`<br><span class="warn">${ac.llm_rule}</span>`;
 }catch(e){$('accuracy').textContent='Accuracy Center unavailable: '+e}
 $('frame').src='/api/frame?t='+Date.now();
}
setInterval(()=>{if(nextClose){let s=Math.max(0,Math.round((nextClose-Date.now())/1000));
 $('countdown').textContent=Math.floor(s/60)+'m '+(s%60)+'s';
 $('ringArc').style.strokeDashoffset=251*(1-Math.min(1,s/(tfMinutes*60)))}},1000);
$('symbol').onchange=refresh;$('tf').onchange=refresh;
$('record').onclick=async()=>{await fetch(`/api/paper-record?symbol=${$('symbol').value}&timeframe=${$('tf').value}`,{method:'POST'});refresh()};
$('activateBtn').onclick=async()=>{const key=$('licenseKey').value.trim();
 const r=await(await fetch('/api/activate',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({key})})).json();
 $('activateOut').innerHTML=r.activated?('<span class="ok">Pro activated</span> — plan <b>'+r.plan+'</b>, devices '+r.devices_used+'/'+r.seats+(r.expires?(', expires '+new Date(r.expires*1000).toLocaleDateString()):', lifetime')+'.')
 :('<span class="warn">Not activated.</span> '+(r.error||'verification failed'));};
fetch('/api/license-status').then(r=>r.json()).then(s=>{if(s.activated)$('activateOut').innerHTML='<span class="ok">Pro active on this device</span> — plan <b>'+s.plan+'</b>, devices '+s.devices_used+'/'+s.seats+'.'}).catch(()=>{});
$('run').onclick=async()=>{
 const live=$('live').checked;
 const r=await(await fetch('/api/command',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({command:$('cmd').value,dry_run:!live,confirm:live,symbol:$('symbol').value,timeframe:$('tf').value})})).json();
 $('cmdOut').textContent=r.card||JSON.stringify(r);refresh();};
['1m','5m','15m','1h','4h','1d','1w'].forEach(tf=>{const b=document.createElement('button');
 b.textContent=tf;b.style.padding='6px 14px';b.onclick=()=>{$('tf').value=tf;refresh()};
 $('tfButtons').appendChild(b)});
function renderInsights(){const items=[];
 (window._insightAlerts||[]).slice(0,2).forEach(x=>items.push(['▲',x]));
 if(window._verifyState)items.push(['◆',window._verifyState]);
 (window._insightNews||[]).slice(0,2).forEach(h=>items.push(['●','['+h.source+'] '+h.title]));
 $('insights').innerHTML=items.length?items.map(x=>`<div class="insight"><i>${x[0]}</i><div>${x[1]}</div></div>`).join('')
  :'No verified insight right now — silence is an honest result.'}
function renderMovers(mode){window._moverMode=mode;
 $('moversGain').className=mode=='gain'?'':'off';$('moversLose').className=mode=='lose'?'':'off';
 const ranked=[...(window._scannerRows||[])].filter(r=>r.change_24h_pct!=null)
  .sort((x,y)=>mode=='gain'?y.change_24h_pct-x.change_24h_pct:x.change_24h_pct-y.change_24h_pct).slice(0,5);
 $('movers').innerHTML='<table><tr><th>#</th><th>Coin</th><th>Price</th><th>Change</th><th>Volume</th></tr>'
  +ranked.map((r,i)=>`<tr><td>${i+1}</td><td><b>${r.symbol.replace('USDT','')}</b></td><td>${fmtPrice(r.price)}</td><td class="${r.change_24h_pct>=0?'pos':'neg'}">${r.change_24h_pct.toFixed(1)}%</td><td>${r.quote_volume_24h==null?'—':'$'+(r.quote_volume_24h/1e6).toFixed(0)+'M'}</td></tr>`).join('')+'</table>'}
$('moversGain').onclick=()=>renderMovers('gain');$('moversLose').onclick=()=>renderMovers('lose');
function spark(id,data,col){const cv=$(id),ctx=cv.getContext('2d');ctx.clearRect(0,0,cv.width,cv.height);
 if(!data||!data.length)return;const lo=Math.min(...data),hi=Math.max(...data),sp=(hi-lo)||1;
 ctx.strokeStyle=col;ctx.lineWidth=2;ctx.shadowColor=col;ctx.shadowBlur=6;ctx.beginPath();
 data.forEach((v,i)=>{const x=4+(cv.width-8)*i/(data.length-1),y=4+(cv.height-8)*(hi-v)/sp;
 i?ctx.lineTo(x,y):ctx.moveTo(x,y)});ctx.stroke()}
async function overview(){
 try{const o=await(await fetch('/api/overview')).json();
  $('ovBtc').textContent='$'+fmt(o.btc.price);$('ovEth').textContent='$'+fmt(o.eth.price);
  spark('sparkBtc',o.btc.sparkline_48h,'#f7931a');spark('sparkEth',o.eth.sparkline_48h,'#a78bfa');
  $('ovBtcChg').innerHTML=`24h <span class="${o.btc.change_24h_pct>=0?'pos':'neg'}">${o.btc.change_24h_pct}%</span>`;
  $('ovEthChg').innerHTML=`24h <span class="${o.eth.change_24h_pct>=0?'pos':'neg'}">${o.eth.change_24h_pct}%</span>`;
  const m=o.market;
  $('ovMcap').textContent=m.total_market_cap_usd?'$'+(m.total_market_cap_usd/1e12).toFixed(2)+'T':'—';
  $('ovMcapSub').textContent='CoinGecko · 24h '+(m.market_cap_change_24h_pct?.toFixed(2)??'—')+'% · BTC dom '+(m.btc_dominance_pct?.toFixed(1)??'—')+'%';
  $('ovVol').textContent=m.total_volume_24h_usd?'$'+(m.total_volume_24h_usd/1e9).toFixed(1)+'B':'—';
  $('ovFg').innerHTML=m.fear_greed==null?'—':m.fear_greed;
  $('ovFg').style.color=m.fear_greed<=25?'#fb2c4d':m.fear_greed>=75?'#16c784':'#ffbe00';
  $('ovFgSub').textContent=(m.fear_greed_label||'unavailable')+' · alternative.me';
  $('health').innerHTML=o.health.venues.map(v=>v.status=='OK'
   ?`<b>${v.exchange}</b> <span class="pos">OK</span> ${v.latency_ms}ms`
   :`<b>${v.exchange}</b> <span class="neg">FAIL</span> ${v.error}`).join('<br>');
  $('stLast').textContent='last scan '+new Date().toLocaleTimeString();
  const ok=o.health.venues.filter(v=>v.status=='OK').length;
  $('stSources').textContent=`data sources: ${ok}/${o.health.venues.length} venues healthy · Binance · OKX · CoinGecko · alternative.me · RSS`;
 }catch(e){$('ovMcapSub').textContent='overview unavailable: '+e}
}
async function renderScannerPage(){
 const q=encodeURIComponent($('scanQ').value||''),mode=$('scanFilter').value,
  per=$('scanPer').value,page=window._scanPage||1;
 const s=await(await fetch(`/api/scanner80?q=${q}&filter=${mode}&page=${page}&per_page=${per}`)).json();
 window._scanPage=s.page;
 $('scanPageInfo').textContent=`page ${s.page}/${s.pages} · ${s.total} coins`;
 $('scanner').innerHTML='<thead><tr><th>#</th><th>Symbol</th><th>Price</th><th>24h</th><th>Volume 24h</th></tr></thead><tbody>'+
  (s.rows.map(r=>`<tr><td>${r.rank}</td><td><b>${r.symbol}</b></td><td>${fmtPrice(r.price)}</td>
   <td class="${r.change_24h_pct>=0?'pos':'neg'}">${r.change_24h_pct==null?'—':r.change_24h_pct.toFixed(2)+'%'}</td>
   <td>${r.quote_volume_24h==null?'—':'$'+(r.quote_volume_24h/1e6).toFixed(1)+'M'}</td></tr>`).join('')
   ||'<tr><td colspan="5">No coin matches this search/filter.</td></tr>')+'</tbody>';
}
$('scanQ').oninput=()=>{window._scanPage=1;renderScannerPage()};
$('scanFilter').onchange=()=>{window._scanPage=1;renderScannerPage()};
$('scanPer').onchange=()=>{window._scanPage=1;renderScannerPage()};
$('scanPrev').onclick=()=>{window._scanPage=Math.max(1,(window._scanPage||1)-1);renderScannerPage()};
$('scanNext').onclick=()=>{window._scanPage=(window._scanPage||1)+1;renderScannerPage()};
async function agentStatus(){
 try{const a=await(await fetch('/api/agent-status')).json();
  $('agentStatus').textContent=`${a.current_task} Last scan ${a.last_scan_utc?a.last_scan_utc.slice(0,16).replace('T',' ')+' UTC':'none yet'} · next ${a.next_scan_pkt} · open findings ${a.open_findings}`;
  $('stNext').textContent='next paper scan '+a.next_scan_pkt;
  if(a.last_scan_utc)$('stLast').textContent='last paper scan '+a.last_scan_utc.slice(0,16).replace('T',' ')+' UTC';
 }catch(e){$('agentStatus').textContent='agent status unavailable: '+e}
 try{const f=await(await fetch('/api/findings')).json();
  $('findings').innerHTML=`<b>Findings journal:</b> ${f.total} recorded · ${f.decided} decided · ship gate ${f.ship_gate.main_decided}/${f.ship_gate.needed} main<br>`
   +(f.findings.length?f.findings.map(r=>`• ${r.symbol} ${r.signal_date||''} ${r.kind||'signal'} score ${r.confluence_score??r.score??'—'} → <b>${r.status}</b>${r.net_r!=null?' '+r.net_r+'R':''}`).join('<br>')
    :'No findings recorded yet — gate-pass setups will appear here and their outcomes will be recorded automatically, losses included.')
   +`<br><span class="warn">${f.note}</span>`;
 }catch(e){$('findings').textContent='Findings unavailable: '+e}
}
refresh();overview();agentStatus();setInterval(refresh,20000);setInterval(overview,120000);setInterval(agentStatus,120000);
</script></body></html>"""


def latest_frame():
    candidates = [ROOT / "examples" / "executor-after-zoom-scroll.png",
                  ROOT / "examples" / "screen-capture-1.png"]
    frames = af.home_dir() / "frames"
    if frames.exists():
        pngs = sorted(frames.glob("screen-*.png"), key=lambda p: p.stat().st_mtime)
        if pngs:
            candidates.insert(0, pngs[-1])
    for path in candidates:
        if path.exists():
            return path
    return None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, obj, status=200):
        body = json.dumps(obj, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        symbol, tf = q.get("symbol", "BTCUSDT"), q.get("timeframe", "15m")
        try:
            if parsed.path == "/":
                body = HTML.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif parsed.path == "/api/analyze":
                self.send_json(cached(f"a:{symbol}:{tf}", 20,
                                      lambda: af.analyze_market(symbol, tf)))
            elif parsed.path == "/api/candles":
                self.send_json(cached(f"c:{symbol}:{tf}", 20,
                                      lambda: candles_payload(symbol, tf)))
            elif parsed.path == "/api/regime":
                self.send_json(cached("regime", 300, regime_payload))
            elif parsed.path == "/api/scanner80":
                full = cached("scanner80", 60, scanner80_payload)
                if any(k in q for k in ("q", "filter", "page", "per_page")):
                    page = scanner_page(full["rows"], q.get("q", ""),
                                        q.get("filter", "all"),
                                        q.get("page", 1), q.get("per_page", 20))
                    self.send_json({**page, "count": full["count"],
                                    "note": full["note"]})
                else:
                    self.send_json(full)
            elif parsed.path == "/api/agent-status":
                self.send_json(agent_status_payload())
            elif parsed.path == "/api/findings":
                self.send_json(cached("findings", 120, findings_payload))
            elif parsed.path == "/api/patterns-all":
                self.send_json(cached(f"p:{symbol}", 120,
                                      lambda: patterns_all_payload(symbol)))
            elif parsed.path == "/api/intelligence":
                def build_intel():
                    scanner = cached("scanner80", 60, scanner80_payload)
                    analysis = cached(f"a:{symbol}:{tf}", 20,
                                      lambda: af.analyze_market(symbol, tf))
                    patterns = cached(f"p:{symbol}", 120,
                                      lambda: patterns_all_payload(symbol))
                    return intel.intelligence_payload(
                        symbol, tf, scanner["rows"], analysis, patterns["cards"])
                self.send_json(cached(f"i:{symbol}:{tf}", 60, build_intel))
            elif parsed.path == "/api/overview":
                def build_overview():
                    return {"market": intel.market_overview_payload(),
                            "btc": intel.sparkline_payload("BTCUSDT"),
                            "eth": intel.sparkline_payload("ETHUSDT"),
                            "health": intel.exchange_health_payload()}
                self.send_json(cached("overview", 120, build_overview))
            elif parsed.path == "/api/verification":
                def build_verify():
                    analysis = cached(f"a:{symbol}:{tf}", 20,
                                      lambda: af.analyze_market(symbol, tf))
                    patterns = cached(f"p:{symbol}", 120,
                                      lambda: patterns_all_payload(symbol))
                    scanner = cached("scanner80", 60, scanner80_payload)
                    intel_data = cached(
                        f"i:{symbol}:{tf}", 60,
                        lambda: intel.intelligence_payload(
                            symbol, tf, scanner["rows"], analysis, patterns["cards"]))
                    return vf.verification_engine(analysis, patterns["cards"], intel_data)
                self.send_json(cached(f"v:{symbol}:{tf}", 60, build_verify))
            elif parsed.path == "/api/accuracy":
                self.send_json(cached("accuracy", 300, vf.accuracy_center))
            elif parsed.path == "/api/paper":
                self.send_json(af.paper_check())
            elif parsed.path == "/api/journal":
                self.send_json(af.journal("learn"))
            elif parsed.path == "/api/backtest-summary":
                path = ROOT / "examples" / "backtest-100-summary.json"
                self.send_json(json.loads(path.read_text()) if path.exists()
                               else {"error": "No backtest summary yet"})
            elif parsed.path == "/api/frame":
                frame = latest_frame()
                if not frame:
                    self.send_json({"error": "No screen frame captured yet"}, 404)
                    return
                body = frame.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif parsed.path == "/api/license-status":
                self.send_json({"activated": False, "edition": "free",
                                "pro": "coming"})
            elif parsed.path == "/api/health":
                self.send_json({"ok": True, "version": af.VERSION,
                                "dashboard": "v3-final", "time": time.time()})
            else:
                self.send_json({"error": "not found"}, 404)
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
        except Exception as exc:
            self.send_json({"error": str(exc),
                            "hint": "Live data or a local file failed; "
                                    "check connection, then retry. "
                                    "Check your connection and retry"}, 502)

    def _read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = -1
        if length < 0 or length > 65536:
            raise ValueError("request body missing or too large (max 64 KB)")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            raise ValueError("request body is not valid JSON")
        if not isinstance(payload, dict):
            raise ValueError("request body must be a JSON object")
        return payload

    def do_POST(self):
        parsed = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        try:
            if parsed.path == "/api/paper-record":
                self.send_json(af.paper_record(q.get("symbol", "BTCUSDT"),
                                               q.get("timeframe", "15m")))
            elif parsed.path == "/api/activate":
                self._read_json_body()
                self.send_json({"activated": False, "edition": "free",
                                "message": "Pro activation opens at the Pro launch. "
                                           "No license is sold today."})
            elif parsed.path == "/api/command":
                payload = self._read_json_body()
                self.send_json(af.execute_command(
                    payload.get("command", ""), bool(payload.get("dry_run", True)),
                    bool(payload.get("confirm", False)),
                    payload.get("symbol", "BTCUSDT"),
                    payload.get("timeframe", "15m")))
            else:
                self.send_json({"error": "not found"}, 404)
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
        except Exception as exc:
            self.send_json({"error": str(exc),
                            "hint": "Check your connection and retry"}, 502)


def main():
    try:
        port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        print("Usage: python3 dashboard.py [port 1-65535]  (default 8765)")
        return 2
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        print(f"Cannot start dashboard on port {port}: {exc}. "
              f"Another copy may already be running — open "
              f"http://127.0.0.1:{port} or start on another port: "
              f"python3 dashboard.py {port + 1}")
        return 1
    print(f"AngleForge v3.0 dashboard: http://127.0.0.1:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
