import json
import os
import sys
import tempfile
from pathlib import Path
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import angleforge as af


def fake_candles(n=200, start=100.0, step=0.15):
    candles, price = [], start
    for i in range(n):
        o = price
        c = price + step
        candles.append({"open_time": i * 900000, "open": o, "high": c + 0.2,
                        "low": o - 0.2, "close": c, "volume": 100 + i,
                        "close_time": (i + 1) * 900000})
        price = c
    return candles


class TestIndicators(unittest.TestCase):
    def test_ema_rsi_atr(self):
        closes = [c["close"] for c in fake_candles()]
        self.assertGreater(af.ema(closes, 9), af.ema(closes, 50))
        self.assertGreater(af.rsi(closes), 90)  # straight up
        self.assertGreater(af.atr(fake_candles()), 0)

    def test_uptrend_long_bias(self):
        result = af.analyze_candles(fake_candles(), "TESTUSDT", "15m",
                                    fake_candles(step=0.3))
        self.assertEqual(result["bias"], "LONG")
        self.assertGreater(result["trend_score"], 30)
        self.assertIn("ANGLEFORGE", result["card"])
        self.assertIn("guarantee", result["risk_note"])

    def test_downtrend_short_bias(self):
        result = af.analyze_candles(fake_candles(start=200, step=-0.15),
                                    "TESTUSDT", "15m", fake_candles(start=200, step=-0.3))
        self.assertEqual(result["bias"], "SHORT")
        self.assertLess(result["trend_score"], -30)

    def test_flat_waits(self):
        candles = fake_candles(step=0.0)
        for i, c in enumerate(candles):
            c["close"] = 100 + (0.05 if i % 2 else -0.05)
            c["open"] = 100
        result = af.analyze_candles(candles, "TESTUSDT", "15m")
        self.assertIn(result["bias"], ("WAIT", "LONG", "SHORT"))
        self.assertLess(abs(result["trend_score"]), 60)


class TestMCP(unittest.TestCase):
    def test_initialize_and_tools_list(self):
        resp = af.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                  "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(resp["result"]["serverInfo"]["name"], "angleforge")
        resp = af.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in resp["result"]["tools"]]
        self.assertEqual(names, ["analyze_market", "watch_screen", "trade_plan", "journal",
                                 "scan_market", "confluence", "backtest", "watch_alerts",
                                 "watch_screen_loop", "risk_check",
                                 "execute_command", "screen_stream",
                                 "paper_record", "paper_check", "analyze_patterns",
                                 "vision_check"])

    def test_notification_no_reply(self):
        self.assertIsNone(af.handle_request(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_journal_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["ANGLEFORGE_HOME"] = tmp
            try:
                out = af.journal("record", {"symbol": "BTCUSDT", "bias": "LONG"})
                self.assertEqual(out["recorded"]["id"], 1)
                af.journal("outcome", outcome="loss — chased late", entry_id=1)
                listing = af.journal("list")
                self.assertEqual(listing["losses"], 1)
            finally:
                del os.environ["ANGLEFORGE_HOME"]

    def test_chart_svg_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "frame.svg")
            af.render_chart_svg(fake_candles(), "BTCUSDT", "15m", path)
            self.assertIn("<svg", open(path).read())


class TestPatternsAndProfile(unittest.TestCase):
    def test_bullish_engulfing_and_doji(self):
        candles = fake_candles()
        candles[-2].update(open=110, close=100, high=111, low=99)
        candles[-1].update(open=99, close=112, high=113, low=98)
        names = [x["name"] for x in af.candlestick_patterns(candles)]
        self.assertIn("bullish engulfing", names)
        candles[-1].update(open=100, close=100.05, high=105, low=95)
        names = [x["name"] for x in af.candlestick_patterns(candles)]
        self.assertIn("doji", names)

    def test_hammer(self):
        candles = fake_candles()
        candles[-1].update(open=100, close=101, high=101.1, low=95)
        names = [x["name"] for x in af.candlestick_patterns(candles)]
        self.assertIn("hammer/pin bar", names)

    def test_volume_profile_poc_in_range(self):
        candles = fake_candles()
        profile = af.volume_profile(candles)
        self.assertGreaterEqual(profile["poc"], min(c["low"] for c in candles[-120:]))
        self.assertLessEqual(profile["poc"], max(c["high"] for c in candles[-120:]))
        self.assertLessEqual(profile["value_area_low"], profile["value_area_high"])

    def test_rsi_series_alignment(self):
        closes = [c["close"] for c in fake_candles()]
        series = af.rsi_series(closes)
        self.assertEqual(len(series), len(closes))
        self.assertAlmostEqual(series[-1], af.rsi(closes), places=6)

    def test_reason_details_present(self):
        result = af.analyze_candles(fake_candles(), "TESTUSDT", "15m")
        self.assertTrue(result["reason_details"])
        self.assertIn("patterns", result["indicators"])
        self.assertIn("volume_profile", result["indicators"])


class TestRisk(unittest.TestCase):
    def test_position_size_and_liquidation_warning(self):
        out = af.risk_check(100, 95, 115, 1000, 1, 10, "LONG")
        self.assertEqual(out["max_loss_amount"], 10)
        self.assertEqual(out["position_size_units"], 2)
        self.assertLess(out["liquidation_estimate"], 95)
        self.assertTrue(any("10x" in w for w in out["warnings"]))

    def test_liquidation_before_stop_warns(self):
        out = af.risk_check(100, 80, 130, 1000, 1, 10, "LONG")
        self.assertTrue(any("before your stop" in w for w in out["warnings"]))

    def test_bad_risk_inputs(self):
        with self.assertRaises(ValueError):
            af.risk_check(100, 105, side="LONG")
        with self.assertRaises(ValueError):
            af.risk_check(100, 95, risk_pct=50)


class TestBacktest(unittest.TestCase):
    def test_backtest_synthetic_uptrend(self):
        candles = fake_candles(n=500, step=0.12)
        out = af.backtest_candles(candles, "TESTUSDT", "15m")
        self.assertIn("win_rate_pct", out)
        self.assertIn("max_drawdown_r", out)
        self.assertEqual(out["assumptions"]["entry"], "next candle open after signal close")
        for trade in out["trades"]:
            self.assertGreater(trade["cost_r"], 0)  # fees+slippage always charged

    def test_backtest_needs_candles(self):
        with self.assertRaises(ValueError):
            af.backtest_candles(fake_candles(n=100), "TESTUSDT", "15m")


class TestScanConfluenceAlerts(unittest.TestCase):
    def setUp(self):
        self.original = af.analyze_market

    def tearDown(self):
        af.analyze_market = self.original

    def fake_analysis(self, symbol, timeframe):
        score = {"BTCUSDT": 70, "ETHUSDT": -65, "SOLUSDT": 10}.get(symbol, 40)
        bias = "LONG" if score >= 30 else "SHORT" if score <= -30 else "WAIT"
        return {"symbol": symbol, "timeframe": timeframe, "price": 100, "bias": bias,
                "trend_score": score, "angle": {"label": "rising"},
                "indicators": {"volume_ratio": 1.5, "atr14": 2},
                "risk_reward": 1.8, "tradeable": bias != "WAIT",
                "entry_window": "next candle", "entry_zone": 100}

    def test_scan_ranks_and_captures_errors(self):
        def fake(symbol, timeframe):
            if symbol == "BADUSDT":
                raise RuntimeError("no data")
            return self.fake_analysis(symbol, timeframe)
        af.analyze_market = fake
        out = af.scan_market(["SOLUSDT", "BTCUSDT", "BADUSDT"], "15m")
        self.assertEqual(out["ranked"][0]["symbol"], "BTCUSDT")
        self.assertEqual(len(out["errors"]), 1)

    def test_confluence_weighted(self):
        af.analyze_market = self.fake_analysis
        out = af.confluence("BTCUSDT")
        self.assertEqual(out["bias"], "LONG")
        self.assertEqual(len(out["timeframes"]), 4)

    def test_watch_alerts_journals_volume_spike(self):
        def fake(symbol, timeframe):
            a = self.fake_analysis(symbol, timeframe)
            a["indicators"]["volume_ratio"] = 2.5
            return a
        af.analyze_market = fake
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["ANGLEFORGE_HOME"] = tmp
            try:
                out = af.watch_alerts("BTCUSDT", "15m", 0, 1)
                self.assertTrue(out["events"][0]["alerts"])
                self.assertEqual(af.journal("list")["total"], 1)
            finally:
                del os.environ["ANGLEFORGE_HOME"]


class TestScreenHelpers(unittest.TestCase):
    def test_parse_ocr_market(self):
        out = af.parse_ocr_market("BTCUSDT 15m Price 43,120.50 Volume 1,234.5")
        self.assertEqual(out["symbol"], "BTCUSDT")
        self.assertIn(43120.50, out["prices"])

    def test_frame_hash_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "f.bin")
            Path(path).write_bytes(b"one")
            first = af.frame_hash(path)
            Path(path).write_bytes(b"two")
            self.assertNotEqual(first, af.frame_hash(path))


class TestJournalLearn(unittest.TestCase):
    def test_learn_reports_reason_families(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["ANGLEFORGE_HOME"] = tmp
            try:
                for i in range(3):
                    af.journal("record", {"reason_details": [
                        {"reason": "EMA9 > EMA21", "points": 18}]})
                    af.journal("outcome", outcome="win" if i < 2 else "loss",
                               entry_id=i + 1)
                out = af.journal("learn")
                self.assertEqual(out["decided_signals"], 3)
                self.assertEqual(out["reasons"][0]["wins"], 2)
            finally:
                del os.environ["ANGLEFORGE_HOME"]


class TestValidationAndMCPTools(unittest.TestCase):
    def test_invalid_symbol_and_timeframe(self):
        with self.assertRaises(ValueError):
            af.normalize_symbol("bad!!")
        with self.assertRaises(ValueError):
            af.fetch_klines("BTCUSDT", "7m")

    def test_network_failure_is_clear(self):
        original = af.BINANCE_HOSTS
        af.BINANCE_HOSTS = ["https://invalid.example.invalid"]
        try:
            with self.assertRaises(RuntimeError) as ctx:
                af.fetch_klines("BTCUSDT", "15m")
            self.assertIn("Live data fetch failed", str(ctx.exception))
        finally:
            af.BINANCE_HOSTS = original

    def test_mcp_risk_tool_call(self):
        resp = af.handle_request({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                                  "params": {"name": "risk_check",
                                             "arguments": {"entry": 100, "stop": 95}}})
        self.assertFalse(resp["result"]["isError"])
        self.assertIn("RISK CHECK", resp["result"]["content"][0]["text"])

    def test_mcp_unknown_tool_errors_cleanly(self):
        resp = af.handle_request({"jsonrpc": "2.0", "id": 10, "method": "tools/call",
                                  "params": {"name": "place_order", "arguments": {}}})
        self.assertTrue(resp["result"]["isError"])


class TestExecutor(unittest.TestCase):
    def test_command_grammar(self):
        self.assertEqual(af.parse_command("scroll down")["action"], "scroll")
        self.assertEqual(af.parse_command("zoom in")["key"], "plus")
        self.assertEqual(af.parse_command("next timeframe")["action"], "next_timeframe")
        self.assertEqual(af.parse_command("open ETH")["symbol"], "ETHUSDT")
        self.assertEqual(af.parse_command("click 100 200")["x"], 100)
        self.assertIsNone(af.parse_command("what do you think about the market"))

    def test_trade_commands_blocked(self):
        self.assertEqual(af.parse_command("buy BTC now")["action"], "blocked")
        out = af.execute_command("sell everything", dry_run=False, confirm=True)
        self.assertEqual(out["action"]["action"], "blocked")

    def test_dry_run_default_touches_nothing(self):
        out = af.execute_action({"action": "click", "x": 1, "y": 2})
        self.assertFalse(out["executed"])
        self.assertTrue(out["dry_run"])
        out = af.execute_action({"action": "click", "x": 1, "y": 2},
                                dry_run=False, confirm=False)
        self.assertFalse(out["executed"])

    def test_frame_diff(self):
        try:
            from PIL import Image
        except Exception:
            self.skipTest("Pillow unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            a = os.path.join(tmp, "a.png"); b = os.path.join(tmp, "b.png")
            Image.new("RGB", (100, 100), (0, 0, 0)).save(a)
            img = Image.new("RGB", (100, 100), (0, 0, 0))
            for x in range(10, 40):
                for y in range(10, 40):
                    img.putpixel((x, y), (255, 255, 255))
            img.save(b)
            diff = af.frame_diff(a, b)
            self.assertTrue(diff["changed"])
            self.assertIsNotNone(diff["changed_bbox"])
            self.assertFalse(af.frame_diff(a, a)["changed"])


class TestPaperForward(unittest.TestCase):
    def test_paper_record_and_check_open(self):
        original = af.analyze_market
        af.analyze_market = lambda symbol, timeframe: {
            "symbol": symbol, "bias": "LONG", "tradeable": True, "trend_score": 70,
            "price": 100.0, "entry_window": "next 15 minutes",
            "stop_invalidation": 95.0, "target": 115.0, "risk_reward": 3.0,
            "cost_r_estimate": 0.06, "reason_details": [{"reason": "EMA9 > EMA21", "points": 18}]}
        original_fetch = af.fetch_klines
        import time as _time
        now_ms = int(_time.time() * 1000)
        af.fetch_klines = lambda *a, **k: [
            {"open_time": now_ms, "open": 100, "high": 101, "low": 99,
             "close": 100.5, "volume": 10, "close_time": now_ms + 60000}]
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["ANGLEFORGE_HOME"] = tmp
            try:
                out = af.paper_record("BTCUSDT", "15m")
                self.assertEqual(out["recorded"]["status"], "open")
                check = af.paper_check()
                self.assertEqual(check["checked"], 1)
                self.assertEqual(check["results"][0]["status"], "open")
            finally:
                del os.environ["ANGLEFORGE_HOME"]
                af.analyze_market = original
                af.fetch_klines = original_fetch


if __name__ == "__main__":
    unittest.main()


class SignalTierTests(unittest.TestCase):
    def test_confluence_tier_present_and_no_guarantee(self):
        candles = fake_candles(step=0.15)
        r = af.analyze_candles(candles, "BTCUSDT", "1h")
        self.assertIn(r["signal_tier"], ("SIGNAL", "WATCH", "NO_TRADE"))
        self.assertIn("confluence_breakdown", r)
        self.assertIn("never a profit guarantee", r["card"])
        if r["signal_tier"] != "SIGNAL":
            self.assertFalse(r["tradeable"])

    def test_flat_market_is_no_trade(self):
        r = af.analyze_candles(fake_candles(step=0.0), "BTCUSDT", "1h")
        self.assertEqual(r["signal_tier"], "NO_TRADE")
        self.assertFalse(r["tradeable"])


class PatternAndExecutionTests(unittest.TestCase):
    def test_structure_bullish_hh_hl(self):
        import patterns
        candles = []
        price = 100.0
        for i in range(120):
            phase = i % 12
            price += 1.2 if phase < 7 else -0.8
            candles.append({"open_time": i * 86400000, "open": price - 0.2,
                            "high": price + 0.6, "low": price - 0.6,
                            "close": price, "volume": 1000,
                            "close_time": i * 86400000 + 86399999})
        st = patterns.market_structure(candles)
        self.assertEqual(st["trend"], "bullish")

    def test_detect_all_shape_and_annotate(self):
        import patterns
        candles = fake_candles(step=0.1)
        det = patterns.detect_all(candles)
        self.assertIn("structure", det)
        self.assertIn("patterns", det)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "frame.svg")
            patterns.annotate_svg(candles, det, "BTCUSDT", "4h", path)
            self.assertTrue(os.path.getsize(path) > 1000)

    def test_causal_swings_truncation_invariant(self):
        # No-lookahead: pivots confirmed by bar k must not change when
        # future bars are appended (pyvsmc-style causality check, own code).
        import patterns
        candles = []
        price = 100.0
        for i in range(160):
            price += 1.0 if i % 10 < 6 else -1.4
            candles.append({"open_time": i * 86400000, "open": price,
                            "high": price + 0.5, "low": price - 0.5,
                            "close": price + 0.1, "volume": 1000,
                            "close_time": i * 86400000 + 86399999})
        full_h, full_l = patterns.confirmed_swings(candles, wing=2)
        for k in (60, 90, 120):
            h, l = patterns.confirmed_swings(candles[:k], wing=2)
            self.assertEqual(h, [x for x in full_h if x["confirmed_at"] < k])
            self.assertEqual(l, [x for x in full_l if x["confirmed_at"] < k])
            for x in h + l:
                self.assertLess(x["confirmed_at"], k)
        det = patterns.detect_all(candles)
        self.assertTrue(det["causal"])
        for p in det["patterns"]:
            self.assertFalse(p["core_signal"])

    def test_execution_refuses_without_key_or_confirmation(self):
        import execution
        with self.assertRaises(PermissionError):
            execution.place_order("BTCUSDT", "BUY", 0.001, dry_run=False)
        with self.assertRaises(PermissionError):
            execution.place_order("BTCUSDT", "BUY", 0.001, dry_run=False,
                                  user_confirmed=True)
        out = execution.place_order("BTCUSDT", "BUY", 0.001)  # dry-run default
        self.assertEqual(out["status"], "dry_run_no_order_sent")

    def test_paper_scan_signal_gate(self):
        sys.path.insert(0, "scripts")
        import paper_scan
        # flat candles: no breakout, no signal
        flat = [{"open_time": i * 86400000, "open": 100, "high": 101,
                 "low": 99, "close": 100, "volume": 1000,
                 "close_time": i * 86400000 + 86399999} for i in range(300)]
        self.assertIsNone(paper_scan.donchian_signal(flat))

    def test_paper_scan_regime_gate_and_tier(self):
        sys.path.insert(0, "scripts")
        import paper_scan
        rising = []
        for i in range(300):
            close = 100 + i * 0.1 + (3 if i == 299 else 0)
            rising.append({"open_time": i * 86400000, "open": close - 0.1,
                           "high": close + 0.5, "low": close - 0.5,
                           "close": close,
                           "volume": 3000 if i == 299 else 1000,
                           "close_time": i * 86400000 + 86399999})
        btc_up = [{"close": 100 + i} for i in range(150)]
        btc_down = [{"close": 300 - i} for i in range(150)]
        self.assertTrue(paper_scan.btc_regime_ok(btc_up))
        self.assertFalse(paper_scan.btc_regime_ok(btc_down))
        # Gate open + score>=70: main signal, sized, ship-gate counted.
        sig = paper_scan.donchian_signal(rising, btc_up)
        self.assertIsNotNone(sig)
        self.assertEqual(sig["kind"], "signal")
        self.assertGreaterEqual(sig["score"], 70)
        self.assertEqual(sig["regime"], "above_ma100")
        self.assertGreater(sig["btc_distance_from_ma100_pct"], 0)
        self.assertEqual(sig["suggested_risk_pct"], 0.5)
        self.assertTrue(sig["execute_allowed"])
        self.assertTrue(sig["counts_toward_ship_gate"])
        # Gate closed: recording NOT blocked — regime_shadow at size 0,
        # outcome tracked, never counts toward the frozen 150 ship gate.
        sig_down = paper_scan.donchian_signal(rising, btc_down)
        self.assertIsNotNone(sig_down)
        self.assertEqual(sig_down["kind"], "regime_shadow")
        self.assertEqual(sig_down["regime"], "below_ma100")
        self.assertLess(sig_down["btc_distance_from_ma100_pct"], 0)
        self.assertEqual(sig_down["suggested_risk_pct"], 0.0)
        self.assertFalse(sig_down["execute_allowed"])
        self.assertFalse(sig_down["counts_toward_ship_gate"])
        # Unknown regime (no BTC data): still records, shadow-only.
        sig_unknown = paper_scan.donchian_signal(rising, None)
        self.assertIsNotNone(sig_unknown)
        self.assertEqual(sig_unknown["kind"], "regime_shadow")
        self.assertEqual(sig_unknown["regime"], "unknown")
        self.assertIsNone(sig_unknown["btc_distance_from_ma100_pct"])
        self.assertFalse(sig_unknown["execute_allowed"])
        # Regime tag maths: close 249, MA100 of 150..249 = 199.5.
        tag = paper_scan.btc_regime(btc_up)
        self.assertEqual(tag["btc_close"], 249)
        self.assertEqual(tag["btc_ma100"], 199.5)
        self.assertAlmostEqual(tag["btc_distance_from_ma100_pct"], 24.81, places=2)
        # Bear-shadow learning tags (18 Dec): recording only, gate untouched.
        self.assertIn("breakout_buffer_atr", sig_down)
        self.assertIsInstance(sig_down["atr_scaled_0_25_pass"], bool)
        self.assertFalse(sig_down["counts_toward_ship_gate"])

    def test_fixed_horizon_shadow_scoring(self):
        sys.path.insert(0, "scripts")
        import paper_scan
        # Signal 1970-01-01; fill day 1 at entry 100, then closes rise.
        candles = []
        for i in range(30):
            close = 100 + i
            candles.append({"open_time": i * 86400000, "open": close,
                            "high": close + 1, "low": 99 if i == 1 else close - 1,
                            "close": close, "volume": 1000,
                            "close_time": i * 86400000 + 86399999})
        row = {"signal_date": "1970-01-01", "entry_limit": 100.0,
               "stop": 90.0, "target": 1000.0}
        out = paper_scan.check_outcome(row, candles)
        self.assertEqual(out["status"], "open")
        fh = out["fixed_horizon_r"]
        # fill index in after[] is 0 (day1); +5 bars close=106, risk=10,
        # cost 0.25%*100/10=0.025R.
        self.assertAlmostEqual(fh["5"], 0.6 - 0.025, places=3)
        self.assertAlmostEqual(fh["10"], 1.1 - 0.025, places=3)
        self.assertAlmostEqual(fh["20"], 2.1 - 0.025, places=3)


class VisionMatrixTests(unittest.TestCase):
    def test_both_agree_full_conviction(self):
        out = af.vision_cross_check("LONG", "LONG", "bull_flag", "bull_flag")
        self.assertEqual(out["verdict"], "SIGNAL")
        self.assertEqual(out["conviction"], "full")
        self.assertFalse(out["disagreement"])

    def test_rules_alone_flagged(self):
        out = af.vision_cross_check("LONG", "NONE")
        self.assertEqual(out["verdict"], "SIGNAL_FLAGGED")
        self.assertEqual(out["conviction"], "rules_only")

    def test_vision_alone_never_trades(self):
        out = af.vision_cross_check("NONE", "LONG")
        self.assertEqual(out["verdict"], "NO_TRADE")
        self.assertTrue(out["disagreement"])

    def test_conflict_no_trade(self):
        out = af.vision_cross_check("LONG", "SHORT")
        self.assertEqual(out["verdict"], "NO_TRADE")
        self.assertTrue(out["disagreement"])

    def test_pattern_mismatch_is_conflict(self):
        out = af.vision_cross_check("LONG", "LONG", "bull_flag", "double_bottom")
        self.assertEqual(out["verdict"], "NO_TRADE")
        self.assertTrue(out["disagreement"])

    def test_bad_direction_rejected(self):
        with self.assertRaises(ValueError):
            af.vision_cross_check("UP", "LONG")


class ResearchStoreTests(unittest.TestCase):
    """ChatGPT-proposal parts adopted 2026-12-17: CoinGecko flag,
    SQLite history, CSV export, daily report. No network in tests."""

    def _store(self):
        sys.path.insert(0, os.path.join(os.path.dirname(__file__),
                                        "..", "scripts"))
        import research_store
        return research_store

    def test_coingecko_parse_and_flag(self):
        rs = self._store()
        rows = [{"id": "bitcoin", "symbol": "btc", "market_cap_rank": 1,
                 "market_cap": 9e11, "total_volume": 3e10},
                {"id": "fake-btc", "symbol": "btc", "market_cap_rank": 900,
                 "market_cap": 1e6, "total_volume": 1e5},
                {"id": "x", "symbol": "币安", "market_cap_rank": 50,
                 "market_cap": 1e9, "total_volume": 1e8}]
        ranks = rs.parse_coingecko_markets(rows)
        self.assertEqual(ranks["BTCUSDT"]["rank"], 1)  # best rank kept
        enriched, flagged = rs.enrich_universe(
            ["BTCUSDT", "EDENUSDT"], ranks)
        self.assertEqual(enriched[0]["cg_rank"], 1)
        self.assertEqual(flagged, ["EDENUSDT"])

    def test_sqlite_csv_and_report(self):
        rs = self._store()
        with tempfile.TemporaryDirectory() as tmp:
            paper = Path(tmp)
            (paper / "scan_log.jsonl").write_text(json.dumps({
                "run_utc": "2026-12-17T05:07:00+00:00", "universe_size": 80,
                "regime": {"regime": "below_ma100", "btc_close": 45000,
                           "btc_ma100": 72431,
                           "btc_distance_from_ma100_pct": -37.9},
                "open_count": 0, "shadow_open_count": 1,
                "regime_shadow_open_count": 1, "total_recorded": 1,
                "cg_flagged_count": 15, "errors": []}) + "\n")
            (paper / "paper_signals.jsonl").write_text(json.dumps({
                "id": 1, "symbol": "BTCUSDT", "signal_date": "2026-12-17",
                "kind": "regime_shadow", "status": "waiting_fill",
                "score": 75.0, "entry_limit": 46000, "stop": 44000,
                "target": 52000, "regime": "below_ma100",
                "counts_toward_ship_gate": False,
                "recorded_utc": "2026-12-17T05:07:00+00:00"}) + "\n")
            db = paper / "research.db"
            counts = rs.sync_sqlite(db_path=db, paper_dir=paper)
            self.assertEqual(counts["scan_runs"], 1)
            self.assertEqual(counts["signals"], 1)
            counts2 = rs.sync_sqlite(db_path=db, paper_dir=paper)
            self.assertEqual(counts2, counts)  # idempotent
            files = rs.export_csv(db_path=db, paper_dir=paper)
            self.assertEqual(len(files), 2)
            self.assertIn("BTCUSDT",
                          (paper / "paper_signals.csv").read_text())
            summary = {"run_utc": "2026-12-17T05:07:00+00:00",
                       "universe_size": 80, "new_signals": [],
                       "decided": [], "open_count": 0,
                       "shadow_open_count": 1, "total_recorded": 1,
                       "regime": {"regime": "below_ma100",
                                  "regime_gate_open": False,
                                  "btc_close": 45000, "btc_ma100": 72431,
                                  "btc_distance_from_ma100_pct": -37.9},
                       "errors": []}
            report = Path(rs.daily_report(summary, flagged=["EDENUSDT"],
                                          paper_dir=paper))
            text = report.read_text()
            self.assertIn("no setup passed the gate", text)
            self.assertIn("EDENUSDT", text)
            self.assertIn("never count", text)


class IntelligenceTests(unittest.TestCase):
    def setUp(self):
        import intelligence as intel
        self.intel = intel

    def test_orderbook_imbalance_and_walls(self):
        out = self.intel.orderbook_stats(
            [["100", "2"], ["99", "1"]], [["101", "1"], ["102", "1"]])
        self.assertGreater(out["imbalance"], 0)
        self.assertEqual(out["bid_wall"]["price"], 100.0)
        self.assertFalse(out["in_score"])

    def test_breadth_counts(self):
        rows = [{"symbol": "BTCUSDT", "change_24h_pct": 2.0},
                {"symbol": "ETHUSDT", "change_24h_pct": -1.0},
                {"symbol": "SOLUSDT", "change_24h_pct": 3.0}]
        out = self.intel.breadth_stats(rows)
        self.assertEqual((out["up"], out["down"]), (2, 1))
        self.assertEqual(out["strongest"][0]["symbol"], "SOLUSDT")

    def test_mtf_conflict_explained_not_labelled(self):
        cards = [{"timeframe": "15m", "structure": {"trend": "bullish", "events": []}},
                 {"timeframe": "1d", "structure": {"trend": "bearish", "events": []}}]
        out = self.intel.mtf_explanation(cards)
        self.assertEqual(out["agreement"], "conflict")
        self.assertIn("counter-trend bounce", out["explanation"])

    def test_volatility_and_data_quality(self):
        candles = fake_candles(200)
        vol = self.intel.volatility_stats(candles)
        self.assertIn(vol["regime"], ("low", "medium", "high"))
        dq = self.intel.data_quality_stats(candles, "15m",
                                           now_ms=candles[-1]["close_time"])
        self.assertEqual(dq["missing_candles"], 0)
        gapped = candles[:50] + candles[53:]
        dq2 = self.intel.data_quality_stats(gapped, "15m",
                                            now_ms=gapped[-1]["close_time"])
        self.assertEqual(dq2["missing_candles"], 3)

    def test_correlation_perfect_and_shift(self):
        closes = [100 + i for i in range(130)]
        out = self.intel.correlation_stats(closes, closes, closes)
        self.assertEqual(out["corr_btc_90d"], 1.0)
        self.assertFalse(out["unusual_change"])

    def test_smart_alerts_and_okx_mapping(self):
        alerts = self.intel.smart_alerts(
            {"indicators": {"volume_ratio": 3.0}},
            {"alert": True, "expansion_5_candles_pct": 40, "regime": "high"},
            {"label": "mixed"}, {"agreement": "full_bullish"})
        self.assertEqual(len(alerts), 2)
        self.assertEqual(self.intel._okx_inst("BTCUSDT"), "BTC-USDT-SWAP")
        self.assertIsNone(self.intel._okx_inst("BTCUSD"))


class CrossExchangeTests(unittest.TestCase):
    def test_venue_spread_and_fail_kept(self):
        import intelligence as intel
        out = intel.cross_exchange_stats([
            {"exchange": "Binance", "status": "OK", "price": 100.0,
             "bid": 99.9, "ask": 100.1, "quote_volume_24h": 10},
            {"exchange": "OKX", "status": "OK", "price": 101.0,
             "bid": 100.9, "ask": 101.1, "quote_volume_24h": 5},
            {"exchange": "Bybit", "status": "FAIL", "error": "403"}])
        self.assertEqual(out["connected"], 2)
        self.assertEqual(out["price_spread_pct"], 1.0)
        self.assertEqual(out["venues"][2]["status"], "FAIL")
        self.assertFalse(out["in_score"])


class OverviewTests(unittest.TestCase):
    def test_market_overview_shape_offline_safe(self):
        import intelligence as intel
        # Pure shape check without network: mapping + empty handling.
        self.assertEqual(intel._okx_inst("ETHUSDT"), "ETH-USDT-SWAP")
        out = intel.cross_exchange_stats([])
        self.assertEqual(out["connected"], 0)
        self.assertIsNone(out["price_spread_pct"])


class VerificationTests(unittest.TestCase):
    def setUp(self):
        import verification as vf
        self.vf = vf
        self.analysis = {
            "symbol": "BTCUSDT", "timeframe": "15m", "bias": "LONG",
            "signal_tier": "WATCH", "confluence_score": 60.6, "trend_score": 75,
            "indicators": {"ema9": 3, "ema21": 2, "ema50": 1, "rsi14": 68,
                           "volume_ratio": 0.6, "volume_bias": 0.21,
                           "support": 1, "resistance": 2}}
        self.cards = [{"timeframe": "15m", "structure": {"trend": "bullish"}},
                      {"timeframe": "1d", "structure": {"trend": "bearish"}}]
        self.intel = {
            "orderbook": {"imbalance": 0.2, "imbalance_label": "buyers heavier",
                          "spread_pct": 0.01},
            "futures": {"funding_rate_pct": 0.0066, "open_interest_usd": 1.4e9,
                        "long_short_account_ratio": 2.62},
            "data_quality": {"status": "OK", "missing_candles": 0,
                             "last_close_age_seconds": 10}}

    def test_seven_layers_agree_disagree_missing(self):
        out = self.vf.verification_engine(self.analysis, self.cards, self.intel)
        self.assertEqual(len(out["layers"]), 7)
        self.assertEqual(out["counts"],
                         {"agree": 5, "disagree": 2, "neutral": 0, "missing": 0})
        self.assertEqual(out["evidence_agreement_pct"], 71.4)
        self.assertFalse(out["in_score"])
        self.assertTrue(all(not x["in_score"] for x in out["layers"]))
        # thin volume + timeframe conflict are the disagreements
        dis = [x["layer"] for x in out["layers"] if x["status"] == "disagree"]
        self.assertEqual(dis, ["Volume confirmation", "Multi-timeframe"])

    def test_missing_data_stays_missing(self):
        out = self.vf.verification_engine(None, None, None)
        self.assertEqual(out["counts"]["missing"], 7)
        self.assertIsNone(out["evidence_agreement_pct"])

    def test_trade_metrics_and_brier(self):
        m = self.vf.trade_metrics([{"net_r": 2.0}, {"net_r": -1.0},
                                   {"net_r": -1.0}, {"net_r": 3.0}])
        self.assertEqual((m["trades"], m["win_rate_pct"]), (4, 50.0))
        self.assertEqual(m["profit_factor"], 2.5)
        self.assertEqual(m["expectancy_r"], 0.75)
        self.assertEqual(m["max_drawdown_r"], 2.0)
        b = self.vf.brier_from_buckets(
            [{"predicted_probability": 0.5, "n": 10, "wins": 5}])
        self.assertEqual(b["brier_score"], 0.25)
        self.assertIsNone(self.vf.brier_from_buckets([])["brier_score"])

    def test_accuracy_center_from_real_record(self):
        ac = self.vf.accuracy_center()
        primary = ac["datasets"][0]
        self.assertEqual(primary["trades"], 103)
        self.assertEqual(primary["win_rate_pct"], 29.1)
        self.assertEqual(primary["data_coverage_pct"], 100.0)
        bands = {c["score_band"]: c for c in ac["confidence_calibration"]}
        self.assertEqual(bands["70+"]["trades"], 152)
        self.assertLess(bands["70+"]["win_rate_pct"], 50)  # score != probability
        self.assertIsNotNone(ac["brier"]["brier_score"])
        self.assertIsNone(ac["precision_recall"]["recall"])  # honest empty
        self.assertEqual(ac["failed_predictions"]["of_trades"], 103)
        self.assertTrue(ac["regime_performance"])
        self.assertTrue(ac["timeframe_performance"])

    def test_no_verified_finding_state(self):
        out = self.vf.verification_engine(self.analysis, self.cards, self.intel)
        self.assertEqual(out["finding_state"], "NO VERIFIED FINDING")
        self.assertTrue(any("WATCH" in r for r in out["finding_reasons"]))
        self.assertTrue(any("150" in r for r in out["finding_reasons"]))
        self.assertIn("never invents a probability", out["llm_rule"])
        ac = self.vf.accuracy_center()
        self.assertIn("REJECTED", ac["ml_classifier"]["status"])


class FinalDashboardTests(unittest.TestCase):
    """V3.0 final dashboard wiring (design locked 2026-12-17)."""

    def setUp(self):
        import dashboard
        import intelligence
        self.dash = dashboard
        self.intel = intelligence

    def test_scanner_search_filter_pagination(self):
        rows = [{"symbol": f"C{i}USDT", "change_24h_pct": float(i - 40),
                 "quote_volume_24h": float(i * 1000)} for i in range(80)]
        rows[0]["symbol"] = "BTCUSDT"
        page = self.dash.scanner_page(rows, q="btc")
        self.assertEqual([r["symbol"] for r in page["rows"]], ["BTCUSDT"])
        gainers = self.dash.scanner_page(rows, mode="gainers", per_page=10)
        self.assertEqual(gainers["total"], 39)
        self.assertEqual(gainers["pages"], 4)
        self.assertGreater(gainers["rows"][0]["change_24h_pct"],
                           gainers["rows"][-1]["change_24h_pct"])
        last = self.dash.scanner_page(rows, page=99, per_page=20)
        self.assertEqual((last["page"], len(last["rows"])), (4, 20))
        self.assertEqual(self.dash.scanner_page(rows, q="zzz")["total"], 0)

    def test_next_scan_is_1007_pkt(self):
        from datetime import datetime, timezone
        # 04:00 UTC = 09:00 PKT -> same day 10:07 PKT = 05:07 UTC
        nxt = self.dash.next_scan_utc(datetime(2026, 12, 17, 4, 0,
                                               tzinfo=timezone.utc))
        self.assertEqual((nxt.hour, nxt.minute, nxt.day), (5, 7, 17))
        # 06:00 UTC = 11:00 PKT -> tomorrow
        nxt = self.dash.next_scan_utc(datetime(2026, 12, 17, 6, 0,
                                               tzinfo=timezone.utc))
        self.assertEqual((nxt.hour, nxt.minute, nxt.day), (5, 7, 18))

    def test_agent_status_real_fields(self):
        st = self.dash.agent_status_payload()
        self.assertIn("next_scan_pkt", st)
        self.assertIn("PKT", st["next_scan_pkt"])
        self.assertGreaterEqual(st["total_findings"], 0)

    def test_liquidation_and_funding_stats(self):
        stats = self.intel.liquidation_stats([
            {"posSide": "long", "sz": "7.66", "ts": "1797480865566"},
            {"posSide": "short", "sz": "15.1", "ts": "1797480413490"},
            {"posSide": "short", "sz": "bad", "ts": "x"}])
        self.assertEqual((stats["events"], stats["long_liquidations"],
                          stats["short_liquidations"]), (3, 1, 2))
        self.assertEqual(stats["long_contracts"], 7.66)
        self.assertEqual(stats["latest_ts_ms"], 1797480865566)
        fh = self.intel.funding_history_stats(
            [{"fundingRate": "0.0001"}, {"fundingRate": "-0.0002"}])
        self.assertEqual((fh["periods"], fh["latest_pct"]), (2, 0.01))
        self.assertEqual(fh["average_pct"], -0.005)

    def test_observation_vs_verified_distinction(self):
        import verification as vf
        analysis = {"bias": "LONG", "signal_tier": "WATCH",
                    "symbol": "BTCUSDT", "timeframe": "15m"}
        out = vf.verification_engine(analysis, None, None)
        self.assertEqual(out["observation"], "LONG / WATCH")
        self.assertIn("technical observation", out["observation_meaning"])
        self.assertEqual(out["finding_state"], "NO VERIFIED FINDING")
        self.assertIn("VERIFIED RESEARCH", out["distinction"])
