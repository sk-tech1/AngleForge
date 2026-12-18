import dataclasses, os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import astra_detector as a

def rows(closes):
    return [{"open_time": i * 900000, "open": c, "high": c + 1,
             "low": c - 1, "close": c, "volume": 100.0}
            for i, c in enumerate(closes)]

class AstraDetector(unittest.TestCase):
    def test_candle_frozen(self):
        c = a.to_candles(rows([100]))[0]
        with self.assertRaises(dataclasses.FrozenInstanceError):
            c.close = 1
    def test_pivots_confirmed_later_no_lookahead(self):
        cs = a.to_candles(rows([1,2,3,9,3,2,1,2,3,4,5]))
        highs, _ = a.pivots(cs)
        self.assertTrue(all(p["confirmed_at"] == p["index"] + 2 for p in highs))
    def test_truncation_invariant(self):
        cs = a.to_candles(rows([100+i%7 for i in range(80)]))
        full = a.pivots(cs)
        for k in (30, 50, 70):
            part = a.pivots(cs[:k])
            for side in (0, 1):
                self.assertEqual(part[side],
                                 [p for p in full[side] if p["confirmed_at"] < k])
    def test_regime(self):
        cs = a.to_candles(rows([100.0]*120))
        self.assertEqual(a.btc_regime(cs)["regime"], "below_ma100")
        cs = a.to_candles(rows([100.0]*119 + [200.0]))
        self.assertEqual(a.btc_regime(cs)["regime"], "above_ma100")
    def test_detect_all_never_core_signal(self):
        cs = a.to_candles(rows([100 + (i % 9) for i in range(120)]))
        self.assertTrue(all(d["core_signal"] is False for d in a.detect_all(cs)))

if __name__ == "__main__":
    unittest.main()
