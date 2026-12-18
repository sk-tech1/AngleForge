#!/usr/bin/env python3
"""AngleForge V3 — Multi-Layer Verification Engine + Accuracy Center.

ChatGPT's V3 proposal tested against the real record (2026-12-17):
every analysis passes 7 independent evidence layers, each marked
agree / disagree / neutral / missing with its reason. The evidence
agreement is an UNWEIGHTED display count — no layer carries score
weight, because no layer has paper/backtest proof of its own yet.
Accuracy numbers come only from recorded files (OOS trade CSVs, lab
result JSONs, paper journal). Missing/insufficient data stays empty
with the reason written next to it. Nothing here touches the signal
score, the gates, or the frozen ship gate.
"""
import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _layer(name, status, evidence):
    return {"layer": name, "status": status, "evidence": evidence,
            "in_score": False,
            "weight_note": "display only — no paper/backtest proof for this layer alone"}


def _direction_status(layer_dir, bias):
    if layer_dir is None:
        return "missing"
    if layer_dir == "NEUTRAL" or bias == "WAIT":
        return "neutral"
    return "agree" if layer_dir == bias else "disagree"


def verification_engine(analysis, patterns_cards=None, intelligence=None):
    """7 layers over one analysis. Pure: inputs are payloads already
    fetched (analyze_market, patterns_all cards, intelligence_payload).
    Missing payload = missing layer, never invented."""
    bias = (analysis or {}).get("bias", "WAIT")
    ind = (analysis or {}).get("indicators") or {}
    intel = intelligence or {}
    layers = []

    # 1 — price & market structure
    card = next((c for c in (patterns_cards or [])
                 if c.get("timeframe") == (analysis or {}).get("timeframe")), None)
    trend = ((card or {}).get("structure") or {}).get("trend")
    if trend in ("bullish", "bearish"):
        d = "LONG" if trend == "bullish" else "SHORT"
        layers.append(_layer("Price & market structure", _direction_status(d, bias),
                             f"{analysis.get('timeframe')} structure {trend}; "
                             f"support {ind.get('support')}, resistance {ind.get('resistance')}"))
    elif analysis:
        score = analysis.get("trend_score") or 0
        d = "LONG" if score >= 30 else "SHORT" if score <= -30 else "NEUTRAL"
        layers.append(_layer("Price & market structure", _direction_status(d, bias),
                             f"trend score {score:+.0f} (structure card unavailable)"))
    else:
        layers.append(_layer("Price & market structure", "missing", "no analysis supplied"))

    # 2 — volume confirmation (low-volume moves are weak evidence)
    vr, vb = ind.get("volume_ratio"), ind.get("volume_bias")
    if vr is None or vb is None:
        layers.append(_layer("Volume confirmation", "missing", "volume data unavailable"))
    elif vr < 0.8:
        layers.append(_layer("Volume confirmation", "disagree" if bias != "WAIT" else "neutral",
                             f"volume {vr}x average — thin, move is weak evidence"))
    else:
        d = "LONG" if vb > 0.1 else "SHORT" if vb < -0.1 else "NEUTRAL"
        layers.append(_layer("Volume confirmation", _direction_status(d, bias),
                             f"volume {vr}x average, up/down bias {vb:+.2f}"))

    # 3 — momentum (EMA stack + RSI zone)
    e9, e21, e50, rsi = ind.get("ema9"), ind.get("ema21"), ind.get("ema50"), ind.get("rsi14")
    if e9 and e21 and e50:
        d = "LONG" if e9 > e21 > e50 else "SHORT" if e9 < e21 < e50 else "NEUTRAL"
        ev = f"EMA 9/21/50 {'stacked up' if d == 'LONG' else 'stacked down' if d == 'SHORT' else 'mixed'}"
        if rsi is not None:
            ev += f"; RSI {rsi:.1f}" + (" (overbought)" if rsi > 75 else
                                        " (oversold)" if rsi < 25 else "")
            if (bias == "LONG" and rsi > 75) or (bias == "SHORT" and rsi < 25):
                layers.append(_layer("Momentum", "disagree",
                                     ev + " — chasing an extreme, pullback risk"))
                d = None
        if d is not None:
            layers.append(_layer("Momentum", _direction_status(d, bias), ev))
    else:
        layers.append(_layer("Momentum", "missing", "EMA data unavailable"))

    # 4 — liquidity / order book (walls are not confirmed pressure)
    ob = intel.get("orderbook") or {}
    if ob.get("error") or ob.get("imbalance") is None:
        layers.append(_layer("Liquidity / order book", "missing",
                             ob.get("error") or "order book unavailable"))
    else:
        imb = ob["imbalance"]
        d = "LONG" if imb > 0.15 else "SHORT" if imb < -0.15 else "NEUTRAL"
        layers.append(_layer("Liquidity / order book", _direction_status(d, bias),
                             f"imbalance {imb} ({ob.get('imbalance_label')}), "
                             f"spread {ob.get('spread_pct')}%; walls are not confirmed pressure"))

    # 5 — derivatives (OKX funding/OI/long-short; crowd context only)
    fut = intel.get("futures") or {}
    if fut.get("error") or fut.get("funding_rate_pct") is None:
        layers.append(_layer("Derivatives", "missing",
                             fut.get("error") or "futures data unavailable"))
    else:
        fr, ls = fut["funding_rate_pct"], fut.get("long_short_account_ratio")
        ev = f"OKX funding {fr}%"
        if fut.get("open_interest_usd"):
            ev += f", OI ${fut['open_interest_usd'] / 1e6:,.0f}M"
        if ls is not None:
            ev += f", long/short accounts {ls}"
        # Extreme funding against the bias = crowded trade, caution.
        if (bias == "LONG" and fr > 0.05) or (bias == "SHORT" and fr < -0.05):
            layers.append(_layer("Derivatives", "disagree",
                                 ev + " — funding extreme, crowd is crowded on this side"))
        elif ls is not None:
            d = "LONG" if ls > 1.2 else "SHORT" if ls < 0.83 else "NEUTRAL"
            layers.append(_layer("Derivatives", _direction_status(d, bias),
                                 ev + " — crowd context only, does not predict direction"))
        else:
            layers.append(_layer("Derivatives", "neutral", ev))

    # 6 — multi-timeframe agreement
    trends = {}
    for c in patterns_cards or []:
        t = ((c.get("structure") or {}).get("trend"))
        if t in ("bullish", "bearish"):
            trends[c["timeframe"]] = t
    if not trends:
        layers.append(_layer("Multi-timeframe", "missing", "no timeframe structure available"))
    else:
        bull = [tf for tf, t in trends.items() if t == "bullish"]
        bear = [tf for tf, t in trends.items() if t == "bearish"]
        ev = ", ".join(f"{tf} {t}" for tf, t in trends.items())
        if bias == "LONG":
            status = "agree" if len(bull) > len(bear) else "disagree" if bear else "neutral"
        elif bias == "SHORT":
            status = "agree" if len(bear) > len(bull) else "disagree" if bull else "neutral"
        else:
            status = "neutral"
        layers.append(_layer("Multi-timeframe", status,
                             ev + (" — timeframes conflict" if bull and bear else "")))

    # 7 — data quality
    dq = intel.get("data_quality") or {}
    if dq.get("status") == "OK":
        layers.append(_layer("Data quality", "agree",
                             f"0 missing candles, last close {dq.get('last_close_age_seconds')}s old"))
    elif dq.get("status") == "CHECK":
        layers.append(_layer("Data quality", "disagree",
                             f"{dq.get('missing_candles')} missing candles, stale={dq.get('stale')}"))
    else:
        layers.append(_layer("Data quality", "missing",
                             dq.get("error") or "data quality unavailable"))

    agree = sum(1 for x in layers if x["status"] == "agree")
    disagree = sum(1 for x in layers if x["status"] == "disagree")
    neutral = sum(1 for x in layers if x["status"] == "neutral")
    missing = sum(1 for x in layers if x["status"] == "missing")
    directional = agree + disagree
    # NO VERIFIED FINDING state (V3 hybrid rule): incomplete data,
    # disagreeing layers, or thin historical reliability means the tool
    # says exactly that — it never forces a signal. Historical
    # reliability here = decided fresh forward paper trades vs the
    # frozen ship gate (150); backtest alone never verifies a finding.
    paper = accuracy_center()["paper_journal"]
    reasons = []
    if missing:
        reasons.append(f"{missing} of 7 evidence layers missing data")
    if disagree >= agree:
        reasons.append(f"layers disagree ({disagree} disagree vs {agree} agree)")
    if (analysis or {}).get("signal_tier") != "SIGNAL":
        reasons.append(f"signal tier is {(analysis or {}).get('signal_tier') or 'unknown'}, not SIGNAL")
    if paper["decided"] < 150:
        reasons.append(f"historical reliability thin: {paper['decided']}/150 decided "
                       "fresh forward paper trades (frozen ship gate)")
    finding_state = "NO VERIFIED FINDING" if reasons else "VERIFIED RESEARCH"
    bias_label = bias or "WAIT"
    tier_label = (analysis or {}).get("signal_tier") or "unknown"
    return {
        "finding_state": finding_state,
        "finding_reasons": reasons,
        # The three states must never blur together (V3 UI lock):
        # observation is what the chart says now, verified research is
        # what history + independent evidence have earned.
        "observation": f"{bias_label} / {tier_label}",
        "observation_meaning": ("technical observation only — what the "
                                "indicators say right now, not a "
                                "validated finding"),
        "distinction": {
            "LONG/SHORT + WATCH/SIGNAL": "technical observation",
            "NO VERIFIED FINDING": ("validated evidence is not "
                                    "sufficient yet"),
            "VERIFIED RESEARCH": ("historical testing and independent "
                                  "evidence requirements passed"),
        },
        "llm_rule": ("Numbers come from rules and the recorded record only. "
                     "The AI/LLM explains reasons — it never invents a "
                     "probability, a price, or a signal."),
        "symbol": (analysis or {}).get("symbol"),
        "timeframe": (analysis or {}).get("timeframe"),
        "bias": bias,
        "signal_tier": (analysis or {}).get("signal_tier"),
        "confluence_score": (analysis or {}).get("confluence_score"),
        "layers": layers,
        "counts": {"agree": agree, "disagree": disagree,
                   "neutral": neutral, "missing": missing},
        "evidence_agreement_pct": (round(agree / directional * 100, 1)
                                   if directional else None),
        "agreement_note": ("Unweighted count of directional layers. No layer carries "
                           "score weight — none has paper/backtest proof of its own yet. "
                           "Agreement is evidence context, never a profit guarantee."),
        "in_score": False,
    }


ML_CLASSIFIER_VERDICT = {
    "status": "REJECTED — not shipped",
    "reason": ("Training data is far too thin and calibration is unproven: "
               "0 decided fresh forward paper trades, OOS sets of 58-276 "
               "correlated trades, and the one probability model tested "
               "(waqar lab) miscalibrated out-of-sample and was rejected. "
               "An ML classifier on this sample would memorise noise and "
               "print confident probabilities that lie. Revisit only with "
               ">=150 decided forward trades and out-of-sample calibration "
               "that holds (Brier clearly below 0.25 on unseen data). "
               "No CCXT/Ollama dependency either: zero-dependency tool, "
               "the host agent is the brain."),
}


# ---------------------------------------------------------------- accuracy
def trade_metrics(rows):
    """rows: dicts with net_r (float). Pure maths over a recorded set."""
    nets = [float(r["net_r"]) for r in rows if r.get("net_r") not in (None, "")]
    if not nets:
        return {"trades": 0, "note": "no decided trades in this record"}
    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n < 0]
    equity, peak, max_dd = 0.0, 0.0, 0.0
    for n in nets:
        equity += n
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    return {
        "trades": len(nets), "wins": len(wins), "losses": len(losses),
        "win_rate_pct": round(len(wins) / len(nets) * 100, 1),
        "profit_factor": (round(sum(wins) / -sum(losses), 3) if losses else None),
        "expectancy_r": round(sum(nets) / len(nets), 3),
        "total_r": round(sum(nets), 2),
        "max_drawdown_r": round(max_dd, 2),
    }


def brier_from_buckets(buckets):
    """buckets: [{predicted_probability, n, wins}] — exact Brier score
    when the predicted probability is constant inside each bucket.
    Lower is better; 0.25 = always predicting 50%."""
    num = den = 0
    for b in buckets:
        p, n, w = b["predicted_probability"], b["n"], b["wins"]
        num += w * (p - 1) ** 2 + (n - w) * p ** 2
        den += n
    if not den:
        return {"brier_score": None, "n": 0,
                "note": "no probability record — Brier score cannot be computed"}
    return {"brier_score": round(num / den, 4), "n": den,
            "note": "0.25 = coin-flip probability; lower is better calibrated"}


def _read_csv(path):
    if not path.exists():
        return []
    with path.open() as fh:
        return list(csv.DictReader(fh))


def _read_json(path):
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def accuracy_center(root=None):
    """Accuracy Center from recorded files only. Datasets stay separate
    and labelled — merging different strategies would double-count and
    lie. Paper journal is the frozen forward record."""
    root = Path(root) if root else ROOT
    ex = root / "examples"
    datasets = []
    specs = [
        ("OOS daily Donchian long-only (12 symbols)", "oos-1d-donchian-trades.csv", "1d"),
        ("OOS 1h breakout Astra70", "oos-trades.csv", "1h"),
        ("OOS 4h long-only breakout", "oos-4h-long-trades.csv", "4h"),
        ("Backtest rerun after cost gate (15m/1h)", "backtest-100-trades.csv", None),
    ]
    all_rows = {}
    for label, fname, tf in specs:
        rows = _read_csv(ex / fname)
        all_rows[fname] = rows
        complete = sum(1 for r in rows
                       if all(r.get(k) not in (None, "") for k in
                              ("entry", "stop", "target", "exit", "outcome", "net_r")))
        m = trade_metrics(rows)
        m.update({"dataset": label, "file": fname, "timeframe": tf,
                  "data_coverage_pct": (round(complete / len(rows) * 100, 1)
                                        if rows else None)})
        datasets.append(m)

    # timeframe-wise: the mixed file splits by its own column; the OOS
    # files are single-timeframe datasets above.
    by_tf = {}
    for r in all_rows["backtest-100-trades.csv"]:
        by_tf.setdefault(r.get("timeframe") or "?", []).append(r)
    timeframe_perf = [{"timeframe": tf, **trade_metrics(rows)}
                      for tf, rows in sorted(by_tf.items())]
    for label, fname, tf in specs[:3]:
        timeframe_perf.append({"timeframe": tf, "dataset": label,
                               **trade_metrics(all_rows[fname])})

    # regime-wise from round-3 lab record (breadth test window)
    round3 = _read_json(ex / "astra-round3-results.json")
    regime_test = ((round3.get("regime") or {}).get("test") or {})
    regime_perf = []
    for key, label in (("btc_above_100ma", "BTC above 100-MA"),
                       ("btc_below_100ma", "BTC below 100-MA")):
        r = regime_test.get(key)
        if r:
            regime_perf.append({"regime": label, "trades": r["trades"],
                                "win_rate_pct": r["win_rate_pct"],
                                "expectancy_r": r["avg_r"],
                                "profit_factor": r["profit_factor"],
                                "max_drawdown_r": r["max_drawdown_r"]})
    pit = (round3.get("survivorship_pit") or {}).get("pit_test")
    if pit:
        regime_perf.append({"regime": "Survivorship-corrected PIT test (honest universe)",
                            "trades": pit["trades"], "win_rate_pct": pit["win_rate_pct"],
                            "expectancy_r": pit["avg_r"],
                            "profit_factor": pit["profit_factor"],
                            "max_drawdown_r": pit["max_drawdown_r"]})

    # confidence calibration: score bands from breadth test record.
    # The confluence score is a ranking, NOT a probability — 70+ won
    # ~32% of trades, so "70" must never be read as 70% correct.
    astra = _read_json(ex / "astra-lab-results.json")
    bands = astra.get("calibration_bands_test") or {}
    calibration = []
    for band in ("70+", "50-70", "<50"):
        r = bands.get(band)
        if r:
            calibration.append({"score_band": band, "trades": r["trades"],
                                "win_rate_pct": r["win_rate_pct"],
                                "expectancy_r": r["avg_r"],
                                "profit_factor": r["profit_factor"]})
    # Brier from the one real probability record (waqar lab buckets,
    # test half). That probability model FAILED calibration and was
    # rejected — the Brier score is shown as its record, not shipped.
    waqar = _read_json(ex / "waqar-lab-results.json")
    buckets = []
    for v in (waqar.get("probability_calibration") or {}).values():
        n = v.get("test_n") or 0
        if n:
            buckets.append({
                "predicted_probability": v["laplace_probability_pct"] / 100,
                "n": n,
                "wins": round(v["test_win_rate_pct"] / 100 * n)})
    brier = brier_from_buckets(buckets)
    brier["source"] = ("waqar-lab probability buckets, test half — model was "
                       "rejected for miscalibration, shown as record only")

    # failed predictions: losses in the primary OOS record, by symbol.
    primary = all_rows["oos-1d-donchian-trades.csv"]
    losses = [r for r in primary if float(r["net_r"]) < 0]
    by_symbol = {}
    for r in losses:
        s = by_symbol.setdefault(r["symbol"], {"losses": 0, "net_r": 0.0})
        s["losses"] += 1
        s["net_r"] += float(r["net_r"])
    worst = sorted(by_symbol.items(), key=lambda kv: kv[1]["net_r"])[:5]
    failed = {
        "dataset": "OOS daily Donchian long-only",
        "losses": len(losses), "of_trades": len(primary),
        "stop_outs": sum(1 for r in primary if r["outcome"] == "stop"),
        "avg_loss_r": (round(sum(float(r["net_r"]) for r in losses) / len(losses), 3)
                       if losses else None),
        "avg_cost_r_on_losses": (round(sum(float(r["cost_r"]) for r in losses) / len(losses), 3)
                                 if losses else None),
        "worst_symbols": [{"symbol": s, "losses": v["losses"],
                           "net_r": round(v["net_r"], 2)} for s, v in worst],
        "note": ("Losses are stop-outs recorded in the file; no cause is invented "
                 "beyond the record. Paper journal losses will join this panel "
                 "as they decide."),
    }

    # paper journal (frozen forward record)
    paper_path = root / "paper" / "paper_signals.jsonl"
    paper_rows = []
    if paper_path.exists():
        paper_rows = [json.loads(x) for x in paper_path.read_text().splitlines() if x.strip()]
    decided = [r for r in paper_rows
               if str(r.get("status", "")).startswith(("win", "loss", "target", "stop"))]
    paper = {"recorded": len(paper_rows), "decided": len(decided),
             "note": ("Frozen forward record. Ship gate: >=150 fresh forward main "
                      "trades, bootstrap CI lower > -0.05R, point > +0.10R, "
                      "DD <=25R and <=12%. Shadow rows never count.")}

    return {
        "datasets": datasets,
        "timeframe_performance": timeframe_perf,
        "regime_performance": regime_perf,
        "confidence_calibration": calibration,
        "calibration_note": ("Confluence score is a ranking, not a probability: the "
                             "70+ band won about a third of its trades. An 85% "
                             "confidence claim would need ~85% historical wins — "
                             "AngleForge makes no such claim."),
        "brier": brier,
        "precision_recall": {
            "precision": None, "recall": None,
            "note": ("Not computable honestly yet: the record holds predicted "
                     "trades only, with no labelled non-trade/missed-opportunity "
                     "set, so recall has no denominator. Win rate per dataset "
                     "above is the honest number until the paper journal "
                     "records shadow/no-trade outcomes too."),
        },
        "failed_predictions": failed,
        "paper_journal": paper,
        "ml_classifier": ML_CLASSIFIER_VERDICT,
        "llm_rule": ("Numbers come from rules and the recorded record only. "
                     "The AI/LLM explains reasons — it never invents a "
                     "probability, a price, or a signal."),
        "in_score": False,
    }
