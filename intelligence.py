#!/usr/bin/env python3
"""AngleForge intelligence modules — display/context only, never in score.

ChatGPT's 15-feature list tested against free data (2026-12-17):
shipped here only what real free data supports. Order-book/futures/news
are context displays; none of them touch the signal score or gates,
because none has backtest/paper proof yet. Missing data stays empty.
"""
import json
import math
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import angleforge as af

ROOT = Path(__file__).resolve().parent


def _get_json(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "AngleForge/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


# ---------------------------------------------------------------- order book
def orderbook_stats(bids, asks, depth=20):
    """Pure maths: imbalance + walls from [price, qty] levels."""
    b = [(float(p), float(q)) for p, q in bids[:depth]]
    a = [(float(p), float(q)) for p, q in asks[:depth]]
    if not b or not a:
        raise ValueError("empty order book side")
    bid_notional = sum(p * q for p, q in b)
    ask_notional = sum(p * q for p, q in a)
    total = bid_notional + ask_notional
    imbalance = (bid_notional - ask_notional) / total if total else 0.0
    mid = (b[0][0] + a[0][0]) / 2
    spread_pct = (a[0][0] - b[0][0]) / mid * 100 if mid else None
    bid_wall = max(b, key=lambda x: x[0] * x[1])
    ask_wall = max(a, key=lambda x: x[0] * x[1])
    return {
        "best_bid": b[0][0], "best_ask": a[0][0], "mid": mid,
        "spread_pct": round(spread_pct, 5) if spread_pct is not None else None,
        "bid_notional_top20": round(bid_notional, 2),
        "ask_notional_top20": round(ask_notional, 2),
        "imbalance": round(imbalance, 4),
        "imbalance_label": ("buyers heavier" if imbalance > 0.15 else
                            "sellers heavier" if imbalance < -0.15 else "balanced"),
        "bid_wall": {"price": bid_wall[0], "qty": bid_wall[1],
                     "notional": round(bid_wall[0] * bid_wall[1], 2)},
        "ask_wall": {"price": ask_wall[0], "qty": ask_wall[1],
                     "notional": round(ask_wall[0] * ask_wall[1], 2)},
        "in_score": False,
        "note": "Display only — no historical depth backtest exists, so this never touches the signal score.",
    }


def orderbook_payload(symbol="BTCUSDT"):
    symbol = af.normalize_symbol(symbol)
    errors = []
    for host in af.BINANCE_HOSTS:
        try:
            raw = _get_json(f"{host}/api/v3/depth?symbol={symbol}&limit=100")
            out = orderbook_stats(raw["bids"], raw["asks"])
            out.update({"symbol": symbol, "source": "Binance public depth",
                        "fetched_at": int(time.time())})
            return out
        except Exception as exc:
            errors.append(f"{host}: {exc}")
    return {"symbol": symbol, "error": "; ".join(errors), "in_score": False}


# ---------------------------------------------------------------- breadth
def breadth_stats(rows):
    """rows: scanner rows with symbol/change_24h_pct/quote_volume_24h."""
    valid = [r for r in rows if r.get("change_24h_pct") is not None]
    if not valid:
        return {"error": "no scanner rows with 24h change"}
    up = [r for r in valid if r["change_24h_pct"] > 0]
    down = [r for r in valid if r["change_24h_pct"] < 0]
    btc = next((r for r in valid if r["symbol"] == "BTCUSDT"), None)
    alts = [r for r in valid if r["symbol"] != "BTCUSDT"]
    alt_avg = sum(r["change_24h_pct"] for r in alts) / len(alts) if alts else None
    ranked = sorted(valid, key=lambda r: r["change_24h_pct"], reverse=True)
    return {
        "coins": len(valid), "up": len(up), "down": len(down),
        "up_pct": round(len(up) / len(valid) * 100, 1),
        "btc_change_24h_pct": btc["change_24h_pct"] if btc else None,
        "alt_avg_change_24h_pct": round(alt_avg, 2) if alt_avg is not None else None,
        "btc_vs_alts_pct": (round(btc["change_24h_pct"] - alt_avg, 2)
                            if btc and alt_avg is not None else None),
        "strongest": [{"symbol": r["symbol"], "change_24h_pct": r["change_24h_pct"]}
                      for r in ranked[:5]],
        "weakest": [{"symbol": r["symbol"], "change_24h_pct": r["change_24h_pct"]}
                    for r in ranked[-5:]][::-1],
        "label": ("broad strength" if len(up) / len(valid) >= 0.65 else
                  "broad weakness" if len(up) / len(valid) <= 0.35 else "mixed"),
        "in_score": False,
    }


# ---------------------------------------------------------------- MTF explain
def mtf_explanation(cards):
    """cards: patterns_all cards [{timeframe, structure:{trend,events}, patterns}].
    Explain disagreement in words — never just a LONG/SHORT label."""
    trends = {c["timeframe"]: (c.get("structure") or {}).get("trend")
              for c in cards if not c.get("error")}
    known = {tf: t for tf, t in trends.items() if t in ("bullish", "bearish")}
    if not known:
        return {"trends": trends, "agreement": None,
                "explanation": "No timeframe structure available — data missing, no label invented."}
    bull = [tf for tf, t in known.items() if t == "bullish"]
    bear = [tf for tf, t in known.items() if t == "bearish"]
    order = ["15m", "1h", "4h", "1d"]
    bull.sort(key=lambda tf: order.index(tf) if tf in order else 9)
    bear.sort(key=lambda tf: order.index(tf) if tf in order else 9)
    if not bear:
        text = (f"All timeframes agree bullish ({', '.join(bull)}). "
                "Trend alignment is clean; a signal still needs every gate.")
        agreement = "full_bullish"
    elif not bull:
        text = (f"All timeframes agree bearish ({', '.join(bear)}). "
                "Long setups fight the whole structure — patience, not chasing.")
        agreement = "full_bearish"
    else:
        small_bull = bull and (not bear or order.index(bull[0]) < order.index(bear[-1]))
        if small_bull and "1d" in bear:
            text = (f"Disagreement: {', '.join(bull)} bullish but {', '.join(bear)} bearish. "
                    "The small timeframe is bouncing inside a bigger downtrend — "
                    "a counter-trend bounce, not a trend change, until the daily "
                    "structure breaks. That is why the tier stays WATCH, not SIGNAL.")
        elif "1d" in bull and bear:
            text = (f"Disagreement: {', '.join(bear)} bearish but {', '.join(bull)} bullish. "
                    "The big trend is up and the small timeframe is pulling back — "
                    "pullback entries only, at levels, with invalidation set.")
        else:
            text = (f"Disagreement: {', '.join(bull)} bullish vs {', '.join(bear)} bearish. "
                    "Timeframes conflict, so conviction is low — wait for alignment "
                    "or a level break instead of forcing a label.")
        agreement = "conflict"
    return {"trends": trends, "bullish": bull, "bearish": bear,
            "agreement": agreement, "explanation": text, "in_score": False}


# ---------------------------------------------------------------- volatility
def _atr_series(candles, period=14):
    trs = []
    for i, c in enumerate(candles):
        if i == 0:
            trs.append(c["high"] - c["low"])
        else:
            pc = candles[i - 1]["close"]
            trs.append(max(c["high"] - c["low"], abs(c["high"] - pc), abs(c["low"] - pc)))
    out = []
    for i in range(len(trs)):
        if i < period - 1:
            out.append(None)
        elif i == period - 1:
            out.append(sum(trs[:period]) / period)
        else:
            out.append((out[-1] * (period - 1) + trs[i]) / period)
    return out


def volatility_stats(candles):
    atrs = [a for a in _atr_series(candles) if a is not None]
    closes = [c["close"] for c in candles]
    if len(atrs) < 30 or not closes[-1]:
        return {"error": "not enough candles for volatility regime"}
    atr_pct = [a / closes[i + len(closes) - len(atrs)] * 100
               for i, a in enumerate(atrs) if closes[i + len(closes) - len(atrs)]]
    cur = atr_pct[-1]
    hist = atr_pct[-120:]
    pct_rank = sum(1 for v in hist if v <= cur) / len(hist) * 100
    regime = "high" if pct_rank >= 75 else "low" if pct_rank <= 25 else "medium"
    prev = atr_pct[-6] if len(atr_pct) >= 6 else atr_pct[0]
    expansion = (cur / prev - 1) * 100 if prev else 0.0
    return {"atr_pct_of_price": round(cur, 3),
            "percentile_120": round(pct_rank, 1),
            "regime": regime,
            "expansion_5_candles_pct": round(expansion, 1),
            "alert": bool(regime == "high" and expansion > 25),
            "note": "ATR percentile vs last 120 candles. Context only, not in score.",
            "in_score": False}


def volatility_payload(symbol="BTCUSDT", timeframe="15m"):
    try:
        candles = af.fetch_klines(symbol, timeframe, 220)
        out = volatility_stats(candles)
        out.update({"symbol": af.normalize_symbol(symbol), "timeframe": timeframe})
        return out
    except Exception as exc:
        return {"symbol": symbol, "timeframe": timeframe, "error": str(exc)}


# ---------------------------------------------------------------- correlation
def _returns(closes):
    return [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))
            if closes[i - 1]]


def pearson(xs, ys):
    n = min(len(xs), len(ys))
    if n < 10:
        return None
    xs, ys = xs[-n:], ys[-n:]
    mx, my = sum(xs) / n, sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den = math.sqrt(sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys))
    return round(num / den, 3) if den else None


def correlation_stats(symbol_closes, btc_closes, eth_closes):
    s, b, e = _returns(symbol_closes), _returns(btc_closes), _returns(eth_closes)
    out = {"corr_btc_90d": pearson(s[-90:], b[-90:]),
           "corr_eth_90d": pearson(s[-90:], e[-90:]),
           "corr_btc_30d": pearson(s[-30:], b[-30:]),
           "in_score": False}
    if out["corr_btc_90d"] is not None and out["corr_btc_30d"] is not None:
        shift = round(out["corr_btc_30d"] - out["corr_btc_90d"], 3)
        out["corr_btc_shift_30v90"] = shift
        out["unusual_change"] = abs(shift) >= 0.3
    else:
        out["unusual_change"] = False
    return out


def correlation_payload(symbol="BTCUSDT"):
    symbol = af.normalize_symbol(symbol)
    try:
        def closes(sym):
            return [c["close"] for c in af.fetch_klines(sym, "1d", 130, min_candles=60)]
        out = correlation_stats(closes(symbol), closes("BTCUSDT"), closes("ETHUSDT"))
        out.update({"symbol": symbol, "basis": "daily returns, closed candles"})
        return out
    except Exception as exc:
        return {"symbol": symbol, "error": str(exc)}


# ---------------------------------------------------------------- data quality
def data_quality_stats(candles, timeframe, now_ms=None):
    now_ms = now_ms or int(time.time() * 1000)
    step = af.INTERVAL_MINUTES[timeframe] * 60_000
    gaps = 0
    for i in range(1, len(candles)):
        diff = candles[i]["open_time"] - candles[i - 1]["open_time"]
        if diff > step:
            gaps += int(diff // step) - 1
    last_close = candles[-1]["close_time"] if candles else None
    stale_s = max(0, (now_ms - last_close) // 1000) if last_close else None
    # current open candle closes in future; stale only if last close is
    # older than one full interval beyond the open candle
    stale = stale_s is not None and stale_s > step // 1000
    return {"candles": len(candles), "missing_candles": gaps,
            "last_close_age_seconds": stale_s, "stale": bool(stale),
            "status": "OK" if gaps == 0 and not stale else "CHECK",
            "in_score": False}


def data_quality_payload(symbol="BTCUSDT", timeframe="15m"):
    try:
        candles = af.fetch_klines(symbol, timeframe, 220)
        out = data_quality_stats(candles, timeframe)
        out.update({"symbol": af.normalize_symbol(symbol), "timeframe": timeframe,
                    "source": "Binance public klines"})
        return out
    except Exception as exc:
        return {"symbol": symbol, "timeframe": timeframe,
                "status": "API_FAIL", "error": str(exc)}


# ---------------------------------------------------------------- futures (OKX)
def _okx_inst(symbol):
    base = af.normalize_symbol(symbol)
    if not base.endswith("USDT"):
        return None
    return f"{base[:-4]}-USDT-SWAP"


def liquidation_stats(details):
    """Pure maths over OKX filled liquidation-order details.

    Each detail: posSide long/short, sz in contracts, bkPx bankruptcy
    price, ts ms. Contract size is NOT assumed, so sizes stay in
    contracts — converting to USD without the instrument's ctVal
    would invent a number.
    """
    longs = [d for d in details if d.get("posSide") == "long"]
    shorts = [d for d in details if d.get("posSide") == "short"]

    def contracts(rows):
        total = 0.0
        for r in rows:
            try:
                total += float(r.get("sz") or 0)
            except (TypeError, ValueError):
                pass
        return round(total, 2)

    times = [int(d["ts"]) for d in details if str(d.get("ts", "")).isdigit()]
    return {"events": len(details),
            "long_liquidations": len(longs),
            "short_liquidations": len(shorts),
            "long_contracts": contracts(longs),
            "short_contracts": contracts(shorts),
            "latest_ts_ms": max(times) if times else None,
            "unit": "contracts (ctVal not assumed)"}


def funding_history_stats(rows):
    """rows: OKX funding-rate-history data (newest first). Pure maths."""
    rates = []
    for r in rows:
        try:
            rates.append(float(r["fundingRate"]) * 100)
        except (KeyError, TypeError, ValueError):
            pass
    if not rates:
        return {"periods": 0, "latest_pct": None, "average_pct": None,
                "min_pct": None, "max_pct": None}
    return {"periods": len(rates),
            "latest_pct": round(rates[0], 4),
            "average_pct": round(sum(rates) / len(rates), 4),
            "min_pct": round(min(rates), 4),
            "max_pct": round(max(rates), 4)}


def futures_payload(symbol="BTCUSDT"):
    """Funding (+history)/OI (+history)/long-short/liquidations, OKX public.

    Free, no key. Binance futures is HTTP 451 geo-blocked from this
    machine and Bybit returned 403 on 2026-12-17; OKX answered 200 for
    funding, funding history, open interest, OI history and filled
    liquidation orders (verified live 2026-12-17). Display only."""
    inst = _okx_inst(symbol)
    if not inst:
        return {"symbol": symbol, "error": "only USDT symbols map to OKX swaps"}
    out = {"symbol": af.normalize_symbol(symbol), "source": "OKX public API",
           "in_score": False,
           "note": "Context only — crowd data does not predict direction; never in score."}
    try:
        d = _get_json(f"https://www.okx.com/api/v5/public/funding-rate?instId={inst}")
        row = (d.get("data") or [{}])[0]
        out["funding_rate"] = float(row["fundingRate"]) if row.get("fundingRate") else None
        out["funding_rate_pct"] = (round(out["funding_rate"] * 100, 4)
                                   if out["funding_rate"] is not None else None)
    except Exception as exc:
        out["funding_error"] = str(exc)
    try:
        d = _get_json(f"https://www.okx.com/api/v5/public/open-interest?instId={inst}")
        row = (d.get("data") or [{}])[0]
        out["open_interest_usd"] = float(row["oiUsd"]) if row.get("oiUsd") else None
        out["open_interest_coin"] = float(row["oiCcy"]) if row.get("oiCcy") else None
    except Exception as exc:
        out["oi_error"] = str(exc)
    try:
        ccy = inst.split("-")[0]
        d = _get_json("https://www.okx.com/api/v5/rubik/stat/contracts/"
                      f"long-short-account-ratio?ccy={ccy}&period=1H")
        rows = d.get("data") or []
        out["long_short_account_ratio"] = float(rows[0][1]) if rows else None
    except Exception as exc:
        out["long_short_error"] = str(exc)
    try:
        d = _get_json("https://www.okx.com/api/v5/public/funding-rate-history"
                      f"?instId={inst}&limit=21")
        out["funding_history"] = funding_history_stats(d.get("data") or [])
    except Exception as exc:
        out["funding_history_error"] = str(exc)
    try:
        ccy = inst.split("-")[0]
        d = _get_json("https://www.okx.com/api/v5/rubik/stat/contracts/"
                      f"open-interest-volume?ccy={ccy}&period=1H")
        rows = d.get("data") or []
        oi = [float(r[1]) for r in rows[:25] if len(r) > 1]
        out["open_interest_history"] = {
            "hours": len(oi),
            "latest_usd": oi[0] if oi else None,
            "change_24h_pct": (round((oi[0] / oi[-1] - 1) * 100, 2)
                               if len(oi) > 1 and oi[-1] else None)}
    except Exception as exc:
        out["oi_history_error"] = str(exc)
    try:
        uly = inst.rsplit("-SWAP", 1)[0]
        d = _get_json("https://www.okx.com/api/v5/public/liquidation-orders"
                      f"?instType=SWAP&uly={uly}&state=filled&limit=20")
        details = []
        for group in d.get("data") or []:
            details.extend(group.get("details") or [])
        out["liquidations"] = liquidation_stats(details)
        out["liquidations"]["source"] = "OKX filled liquidation orders"
    except Exception as exc:
        out["liquidations"] = {"error": f"liquidation data unavailable: {exc}"}
    if all(out.get(k) is None for k in
           ("funding_rate", "open_interest_usd", "long_short_account_ratio")):
        out["error"] = "futures data unavailable from OKX right now — shown empty, never invented"
    return out


# ---------------------------------------------------------------- news (RSS)
NEWS_FEEDS = [("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
              ("Cointelegraph", "https://cointelegraph.com/rss")]
EVENT_WORDS = ("etf", "sec", "hack", "exploit", "liquidation", "rate cut",
               "rate hike", "ban", "approval", "lawsuit", "bankruptcy")


def news_payload(limit=6):
    """Headlines only from public RSS. No sentiment score is shipped:
    keyword sentiment is unvalidated, so we show headlines + event flags
    and let the human/agent read them."""
    items, errors = [], []
    for source, url in NEWS_FEEDS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "AngleForge/1.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                root = ET.fromstring(resp.read())
            for item in root.iter("item"):
                title = (item.findtext("title") or "").strip()
                if not title:
                    continue
                low = title.lower()
                items.append({"source": source, "title": title,
                              "link": (item.findtext("link") or "").strip(),
                              "published": (item.findtext("pubDate") or "").strip(),
                              "event_flags": [w for w in EVENT_WORDS if w in low]})
                if len(items) >= limit * 2:
                    break
        except Exception as exc:
            errors.append(f"{source}: {exc}")
    return {"headlines": items[:limit], "errors": errors,
            "sentiment": None,
            "note": "Headlines only. Keyword sentiment is unvalidated, so no sentiment score is shown.",
            "in_score": False}


# ---------------------------------------------------------------- cross-exchange
def cross_exchange_stats(venues):
    """venues: [{exchange,status,price,bid,ask,quote_volume_24h,error}].
    Pure maths over whichever venues actually answered."""
    ok=[v for v in venues if v.get("status")=="OK" and v.get("price")]
    out={"venues":venues,"connected":len(ok),"in_score":False,
         "note":"Price/spread/volume comparison for context. No arbitrage claim, never in score."}
    if len(ok)>=2:
        prices=[v["price"] for v in ok]
        out["price_spread_pct"]=round((max(prices)-min(prices))/min(prices)*100,4)
        out["highest"] = max(ok,key=lambda v:v["price"])["exchange"]
        out["lowest"] = min(ok,key=lambda v:v["price"])["exchange"]
    else:
        out["price_spread_pct"]=None
    for v in venues:
        if v.get("bid") and v.get("ask"):
            mid=(v["bid"]+v["ask"])/2
            v["spread_pct"]=round((v["ask"]-v["bid"])/mid*100,5) if mid else None
    return out


def cross_exchange_payload(symbol="BTCUSDT"):
    """Binance + OKX + Bybit public APIs directly — no CCXT dependency,
    AngleForge stays zero-dependency. A venue that does not connect is
    shown FAIL with its error, never filled in."""
    symbol=af.normalize_symbol(symbol)
    base=symbol[:-4] if symbol.endswith("USDT") else symbol
    venues=[]
    # Binance
    try:
        raw=None; err=None
        for host in af.BINANCE_HOSTS:
            try:
                raw=_get_json(f"{host}/api/v3/ticker/24hr?symbol={symbol}"); break
            except Exception as exc: err=exc
        if raw is None: raise RuntimeError(str(err))
        venues.append({"exchange":"Binance","status":"OK",
            "price":float(raw["lastPrice"]),"bid":float(raw["bidPrice"]),
            "ask":float(raw["askPrice"]),
            "quote_volume_24h":float(raw["quoteVolume"])})
    except Exception as exc:
        venues.append({"exchange":"Binance","status":"FAIL","error":str(exc)})
    # OKX spot
    try:
        d=_get_json(f"https://www.okx.com/api/v5/market/ticker?instId={base}-USDT")
        row=(d.get("data") or [{}])[0]
        if not row.get("last"): raise RuntimeError("empty OKX ticker")
        venues.append({"exchange":"OKX","status":"OK",
            "price":float(row["last"]),"bid":float(row["bidPx"]),
            "ask":float(row["askPx"]),
            "quote_volume_24h":float(row["volCcy24h"]) if row.get("volCcy24h") else None})
    except Exception as exc:
        venues.append({"exchange":"OKX","status":"FAIL","error":str(exc)})
    # Bybit spot
    try:
        d=_get_json(f"https://api.bybit.com/v5/market/tickers?category=spot&symbol={symbol}")
        rows=((d.get("result") or {}).get("list") or [])
        if not rows: raise RuntimeError("empty Bybit ticker")
        row=rows[0]
        venues.append({"exchange":"Bybit","status":"OK",
            "price":float(row["lastPrice"]),
            "bid":float(row["bid1Price"]) if row.get("bid1Price") else None,
            "ask":float(row["ask1Price"]) if row.get("ask1Price") else None,
            "quote_volume_24h":float(row["turnover24h"]) if row.get("turnover24h") else None})
    except Exception as exc:
        venues.append({"exchange":"Bybit","status":"FAIL","error":str(exc)})
    out=cross_exchange_stats(venues)
    out["symbol"]=symbol
    return out


# ---------------------------------------------------------------- smart alerts
def smart_alerts(analysis, volatility, breadth, mtf):
    alerts = []
    ind = (analysis or {}).get("indicators") or {}
    if (ind.get("volume_ratio") or 0) >= 2.5:
        alerts.append(f"Unusual volume {ind['volume_ratio']}x average")
    if volatility and volatility.get("alert"):
        alerts.append(f"Volatility expansion: ATR {volatility['expansion_5_candles_pct']}% "
                      f"in 5 candles, {volatility['regime']} regime")
    if breadth and breadth.get("label") in ("broad strength", "broad weakness"):
        alerts.append(f"Market breadth: {breadth['label']} "
                      f"({breadth['up']}/{breadth['coins']} coins up 24h)")
    if mtf and mtf.get("agreement") == "conflict":
        alerts.append("Timeframe conflict: " + mtf["explanation"].split(".")[0])
    return alerts


def record_alerts(symbol, alerts):
    """Journal smart alerts once per hour per symbol+set (dedupe)."""
    if not alerts:
        return {"recorded": False, "alerts": []}
    path = ROOT / "paper" / "smart_alerts.jsonl"
    path.parent.mkdir(exist_ok=True)
    key = f"{symbol}|{int(time.time()) // 3600}|{'|'.join(sorted(alerts))}"
    existing = path.read_text() if path.exists() else ""
    if key in existing:
        return {"recorded": False, "alerts": alerts, "deduped": True}
    row = {"ts": int(time.time()), "symbol": symbol, "alerts": alerts, "key": key}
    with path.open("a") as fh:
        fh.write(json.dumps(row) + "\n")
    return {"recorded": True, "alerts": alerts}


def intelligence_payload(symbol="BTCUSDT", timeframe="15m", scanner_rows=None,
                         analysis=None, patterns_cards=None):
    """One call for the dashboard: every shipped module, honest errors."""
    symbol = af.normalize_symbol(symbol)
    ob = orderbook_payload(symbol)
    vol = volatility_payload(symbol, timeframe)
    corr = correlation_payload(symbol)
    dq = data_quality_payload(symbol, timeframe)
    fut = futures_payload(symbol)
    news = news_payload()
    breadth = breadth_stats(scanner_rows) if scanner_rows else {"error": "scanner not supplied"}
    mtf = mtf_explanation(patterns_cards) if patterns_cards else {"error": "patterns not supplied"}
    alerts = smart_alerts(analysis, vol, breadth, mtf)
    recorded = record_alerts(symbol, alerts)
    return {"symbol": symbol, "timeframe": timeframe,
            "orderbook": ob, "breadth": breadth, "mtf": mtf,
            "volatility": vol, "correlation": corr, "data_quality": dq,
            "futures": fut, "news": news,
            "cross_exchange": cross_exchange_payload(symbol),
            "smart_alerts": recorded,
            "not_shipped": {
                "liquidation_heatmap": "Estimated clusters are a guess, not data — not shown.",
                "whale_monitor": "Whale Alert needs a paid key (demo key 404 on 2026-12-17); no free verified source.",
                "news_sentiment_score": "Keyword sentiment unvalidated — headlines only.",
            }}


# ---------------------------------------------------------------- market overview
def market_overview_payload():
    """Total market cap + 24h volume from CoinGecko global (free, no key,
    HTTP 200 tested 2026-12-17) and Fear & Greed from alternative.me
    (free, HTTP 200 tested). Missing stays empty."""
    out = {"in_score": False}
    try:
        d = _get_json("https://api.coingecko.com/api/v3/global")["data"]
        out["total_market_cap_usd"] = d["total_market_cap"].get("usd")
        out["total_volume_24h_usd"] = d["total_volume"].get("usd")
        out["market_cap_change_24h_pct"] = d.get("market_cap_change_percentage_24h_usd")
        out["btc_dominance_pct"] = (d.get("market_cap_percentage") or {}).get("btc")
        out["active_cryptocurrencies"] = d.get("active_cryptocurrencies")
        out["source"] = "CoinGecko global"
    except Exception as exc:
        out["market_error"] = str(exc)
    try:
        d = _get_json("https://api.alternative.me/fng/?limit=1")
        row = (d.get("data") or [{}])[0]
        out["fear_greed"] = int(row["value"]) if row.get("value") else None
        out["fear_greed_label"] = row.get("value_classification")
        out["fear_greed_source"] = "alternative.me"
    except Exception as exc:
        out["fear_greed"] = None
        out["fear_greed_error"] = str(exc)
    return out


def exchange_health_payload():
    """Real ping latency per venue. FAIL stays FAIL with its error."""
    checks = [("Binance", "https://data-api.binance.vision/api/v3/ping"),
              ("OKX", "https://www.okx.com/api/v5/public/time"),
              ("Bybit", "https://api.bybit.com/v5/market/time")]
    venues = []
    for name, url in checks:
        start = time.time()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "AngleForge/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
                status = resp.status
            venues.append({"exchange": name, "status": "OK",
                           "latency_ms": round((time.time() - start) * 1000),
                           "http": status})
        except Exception as exc:
            venues.append({"exchange": name, "status": "FAIL",
                           "latency_ms": round((time.time() - start) * 1000),
                           "error": str(exc)})
    return {"venues": venues, "in_score": False}


def sparkline_payload(symbol="BTCUSDT"):
    symbol = af.normalize_symbol(symbol)
    try:
        candles = af.fetch_klines(symbol, "1h", 48, min_candles=24)
        closes = [c["close"] for c in candles]
        change = (closes[-1] / closes[-25] - 1) * 100 if len(closes) >= 25 else None
        return {"symbol": symbol, "price": closes[-1],
                "change_24h_pct": round(change, 2) if change is not None else None,
                "sparkline_48h": closes, "in_score": False}
    except Exception as exc:
        return {"symbol": symbol, "error": str(exc)}
