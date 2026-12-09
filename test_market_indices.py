import unittest

import fetch_market_indices as f


class TestMarketComparisonResetWindow(unittest.TestCase):
    def test_reset_uses_dec4_closes_and_dec6_100k_baseline(self):
        self.assertEqual(f.RESET_PRICE_DATE, "2026-12-04")
        self.assertEqual(f.EXPERIMENT_START_VALUE, 100000.0)
        self.assertEqual(f.RESET_PRICES, {
            "SPY": 728.08,
            "DIA": 507.56,
            "QQQ": 654.41,
        })

    def test_dec8_closes_produce_expected_reset_returns(self):
        # Independent Yahoo Finance closes for 2026-12-08.
        closes = {"SPY": 724.36, "DIA": 507.52, "QQQ": 649.73}
        expected = {"SPY": -0.51, "DIA": -0.01, "QQQ": -0.72}
        for symbol, close in closes.items():
            baseline = f.RESET_PRICES[symbol]
            actual = round((close - baseline) / baseline * 100, 2)
            self.assertEqual(actual, expected[symbol], symbol)

    def test_index_values_use_same_100k_dollar_baseline(self):
        close = 724.36
        baseline = f.RESET_PRICES["SPY"]
        return_pct = (close - baseline) / baseline * 100
        current_value = f.EXPERIMENT_START_VALUE * (1 + return_pct / 100)
        self.assertEqual(round(current_value, 2), 99489.07)

    def test_popup_explicitly_labels_reset_window(self):
        html = open("website/index.html", encoding="utf-8").read()
        self.assertIn("Since the Dec 6 reset", html)
        self.assertIn("Dec 4 market close", html)


if __name__ == "__main__":
    unittest.main()
