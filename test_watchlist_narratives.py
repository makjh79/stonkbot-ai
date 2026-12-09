#!/usr/bin/env python3
"""Unit tests for deterministic watchlist narrative helpers.

These tests verify that _watchlist_why_text and _watchlist_trigger_text are:
  - deterministic and data-driven (no LLM paraphrase),
  - sourced from real Alpaca + FMP fields without invented numbers,
  - clear about the distinction between watchlist rationale (Alpaca/FMP)
    and actual buy rule (Alpaca dual-momentum top-8),
  - robust to missing FMP data.
"""

import unittest
from website.generate_sleeve_narratives import (
    _watchlist_why_text,
    _watchlist_trigger_text,
    _safe_pct,
    _fmt_pct,
    _plausible_margin,
)


class _TestData:
    """Minimal, controlled watchlist records."""

    @staticmethod
    def _smart_money(trend_raw, earnings_raw, quality_raw=None):
        quality_raw = quality_raw or {}
        return {
            "trend": {"raw": trend_raw},
            "earnings": {"raw": earnings_raw},
            "quality": {"raw": quality_raw},
        }

    @classmethod
    def rich_top8(cls):
        return {
            "symbol": "PTC",
            "company": "PTC Inc.",
            "rank": 3,
            "prev_rank": 5,
            "buy_status": "not_ready",
            "score": 0.425,
            "total_score": 82.5,
            "momentum_20d": 0.008,
            "momentum_50d": 0.424,
            "momentum_126d": 0.445,
            "smart_money_breakdown": cls._smart_money(
                trend_raw={
                    "momentum_20d": 0.0079,
                    "momentum_50d": 0.4235,
                    "momentum_126d": 0.445,
                },
                earnings_raw={
                    "eps_growth": 0.324,
                    "revenue_growth": 0.122,
                    "forward_eps": 12.47,
                    "forward_revenue_avg": 3_451_156_985,
                },
                quality_raw={
                    "roe": 0.283,
                    "roa": 0.154,
                    "gross_margin": 0.136,
                    "operating_margin": 0.277,
                    "profit_margin": None,
                    "fcf": 37_661_000,
                    "market_cap": 21_382_117_538,
                    "debt_to_equity": 52.66,
                    "current_ratio": 1.17,
                },
            ),
            "relative_volume": 0.43,  # below average -> execution caveat
        }

    @classmethod
    def bubble_rank9(cls):
        return {
            "symbol": "GD",
            "company": "General Dynamics Corp",
            "rank": 9,
            "prev_rank": 9,
            "buy_status": "not_ready",
            "score": 0.122,
            "total_score": 66.8,
            "momentum_20d": 0.062,
            "momentum_50d": 0.122,
            "momentum_126d": 0.113,
            "smart_money_breakdown": cls._smart_money(
                trend_raw={
                    "momentum_20d": 0.062,
                    "momentum_50d": 0.122,
                    "momentum_126d": 0.113,
                },
                earnings_raw={
                    "eps_growth": 0.059,
                    "revenue_growth": 0.033,
                    "forward_eps": 23.39,
                    "forward_revenue_avg": 67_557_025_989,
                },
                quality_raw={
                    "roe": 0.176,
                    "roa": 0.077,
                    "gross_margin": 0.030,
                    "operating_margin": 0.046,
                    "profit_margin": None,
                    "fcf": 1_229_000_000,
                    "market_cap": 100_663_844_480,
                    "debt_to_equity": 33.09,
                    "current_ratio": 1.43,
                },
            ),
        }

    @classmethod
    def rank8_gate(cls):
        # Simulated current #8 with a higher score than the bubble name.
        return {
            "symbol": "REGN",
            "company": "Regeneron Pharmaceuticals",
            "rank": 8,
            "buy_status": "hold",
            "score": 0.138,
            "total_score": 67.4,
            "momentum_20d": 0.138,
            "momentum_50d": 0.306,
            "momentum_126d": 0.685,
        }

    @classmethod
    def held_rank11(cls):
        return {
            "symbol": "MO",
            "company": "Altria Group",
            "rank": 11,
            "prev_rank": 10,
            "buy_status": "hold",
            "score": 0.089,
            "total_score": 66.7,
            "momentum_20d": 0.043,
            "momentum_50d": 0.154,
            "momentum_126d": 0.148,
            "smart_money_breakdown": cls._smart_money(
                trend_raw={
                    "momentum_20d": 0.043,
                    "momentum_50d": 0.154,
                    "momentum_126d": 0.148,
                },
                earnings_raw={
                    "eps_growth": 0.096,
                    "revenue_growth": 0.016,
                },
                quality_raw={
                    "roe": -2.80,  # implausible margin -> must be ignored
                    "roa": 0.235,
                    "gross_margin": 0.032,
                    "operating_margin": 0.056,
                },
            ),
        }

    @classmethod
    def missing_fmp(cls):
        return {
            "symbol": "PLTR",
            "company": "Palantir Technologies",
            "rank": 25,
            "prev_rank": 24,
            "buy_status": "not_ready",
            "score": 0.112,
            "total_score": 54.4,
            "momentum_20d": 0.112,
            "momentum_50d": -0.059,
            "momentum_126d": None,
            "smart_money_breakdown": {},
        }


class TestSafeFormatting(unittest.TestCase):
    def test_safe_pct_rejects_non_finite(self):
        self.assertIsNone(_safe_pct(None))
        self.assertIsNone(_safe_pct(float("nan")))
        self.assertIsNone(_safe_pct(float("inf")))
        self.assertEqual(_safe_pct("0.324"), 0.324)

    def test_fmt_pct_formats_stored_fractions(self):
        self.assertEqual(_fmt_pct(0.324), "32.4%")
        self.assertEqual(_fmt_pct(1.4), "140.0%")
        self.assertEqual(_fmt_pct(-0.5), "-50.0%")

    def test_plausible_margin_filters_outliers(self):
        self.assertIsNone(_plausible_margin(-2.8))
        self.assertIsNone(_plausible_margin(2.8))
        self.assertEqual(_plausible_margin(0.283), 0.283)


class TestWhyOnWatchlist(unittest.TestCase):
    def test_rich_top8_mentions_rank_and_trend_and_fundamentals(self):
        text = _watchlist_why_text("PTC", _TestData.rich_top8())
        self.assertIn("PTC is #3", text)
        self.assertIn("up from #5", text)
        # Should cite the two strongest verified trend windows (126d and 50d).
        self.assertTrue("44.5%" in text or "42.4%" in text)
        self.assertIn("profits up 32.4%", text)
        self.assertIn("revenue up 12.2%", text)
        # Volume caveat because relative_volume is 0.43.
        self.assertIn("Light volume", text)
        # No made-up year-long claims or jargon.
        self.assertNotIn("252-day", text)
        self.assertNotIn("EMA", text)
        self.assertNotIn("RSI", text)

    def test_missing_fmp_falls_back_to_price_strength(self):
        text = _watchlist_why_text("PLTR", _TestData.missing_fmp())
        self.assertIn("PLTR is #25", text)
        self.assertIn("chart-led", text)
        # Must not invent fundamentals.
        self.assertIn("business figures unavailable", text)
        self.assertNotIn("profits", text)
        self.assertNotIn("revenue up", text)

    def test_implausible_margin_is_skipped(self):
        text = _watchlist_why_text("MO", _TestData.held_rank11())
        # ROE of -2.80 is outside the plausible margin window and must be ignored.
        self.assertNotIn("-280%", text)
        # But valid growth facts should still appear.
        self.assertIn("profits up 9.6%", text)


class TestWhatTriggersBuy(unittest.TestCase):
    def test_top8_buy_zone(self):
        watchlist = [_TestData.rich_top8(), _TestData.rank8_gate()]
        text = _watchlist_trigger_text("PTC", _TestData.rich_top8(), watchlist, {"gate": "QQQ"})
        self.assertIn("cleared the bar", text)
        self.assertIn("#3", text)
        self.assertIn("next after-close check", text)
        self.assertIn("ten equal-weight", text)
        self.assertIn("44.5%", text)
        self.assertIn("profits up 32.4%", text)
        self.assertIn("revenue up 12.2%", text)
        self.assertIn("The rank still makes the call", text)
        self.assertNotIn("monthly", text)
        self.assertNotIn("guaranteed", text)

    def test_bubble_rank9_shows_gap_to_number8(self):
        watchlist = [_TestData.rank8_gate(), _TestData.bubble_rank9()]
        text = _watchlist_trigger_text("GD", _TestData.bubble_rank9(), watchlist, {"gate": "QQQ"})
        self.assertIn("knocking on the door", text)
        self.assertIn("#9", text)
        self.assertIn("REGN holds #8 today", text)
        # Gap is (0.138 - 0.122) * 100 = 1.6 blended-momentum points.
        self.assertIn("The score gap is 1.6 points", text)
        self.assertIn("Current holdings can stay through #12", text)
        self.assertIn("12.2%", text)
        self.assertIn("profits up 5.9%", text)

    def test_held_name_retention(self):
        watchlist = [_TestData.rank8_gate(), _TestData.held_rank11()]
        text = _watchlist_trigger_text("MO", _TestData.held_rank11(), watchlist, {"gate": "QQQ"})
        self.assertIn("already in the portfolio", text)
        self.assertIn("#12 or better", text)
        self.assertIn("risk exit", text)
        self.assertNotIn("monthly", text)

    def test_defensive_gate_blocks_new_entries(self):
        watchlist = [_TestData.rank8_gate(), _TestData.bubble_rank9()]
        text = _watchlist_trigger_text("GD", _TestData.bubble_rank9(), watchlist, {"gate": "SHY"})
        self.assertIn("parked in SHY", text)
        self.assertIn("SHY", text)
        self.assertIn("new stock buys are off the table", text)
        self.assertIn("switch back to risk-on", text)
        # It should not promise a buy even though rank is close.
        self.assertNotIn("has already cleared the bar", text)

    def test_rank_outside_bubble(self):
        watchlist = [_TestData.rank8_gate(), _TestData.missing_fmp()]
        text = _watchlist_trigger_text("PLTR", _TestData.missing_fmp(), watchlist, {"gate": "QQQ"})
        self.assertIn("#25", text)
        self.assertIn("has work to do", text)
        self.assertIn("Better business numbers alone will not get it bought", text)


class TestReviewedEdgeCases(unittest.TestCase):
    def test_negative_numbers_use_natural_wording(self):
        data = _TestData.rich_top8()
        data["momentum_50d"] = -0.133
        data["smart_money_breakdown"]["trend"]["raw"]["momentum_50d"] = -0.133
        data["smart_money_breakdown"]["earnings"]["raw"]["eps_growth"] = -0.378
        text = _watchlist_why_text("META", data)
        self.assertIn("down 13.3%", text)
        self.assertNotIn("down -13.3%", text)
        self.assertIn("profits down 37.8%", text)
        self.assertIn("revenue up 12.2%", text)
        self.assertIn("mixed", text)

    def test_buy_narrative_also_uses_natural_mixed_data(self):
        data = _TestData.rich_top8()
        data["momentum_126d"] = 0.02
        data["smart_money_breakdown"]["trend"]["raw"]["momentum_126d"] = 0.02
        data["momentum_50d"] = -0.133
        data["smart_money_breakdown"]["trend"]["raw"]["momentum_50d"] = -0.133
        data["smart_money_breakdown"]["earnings"]["raw"]["eps_growth"] = -0.378
        text = _watchlist_trigger_text("META", data, [data, _TestData.rank8_gate()], {"gate": "QQQ"})
        self.assertIn("The numbers", text)
        self.assertIn("down 13.3%", text)
        self.assertIn("profits down 37.8%", text)
        self.assertIn("revenue up 12.2%", text)

    def test_composite_score_is_not_used_as_buy_gap(self):
        candidate = _TestData.bubble_rank9()
        gate = _TestData.rank8_gate()
        candidate.pop("score")
        gate.pop("score")
        text = _watchlist_trigger_text("GD", candidate, [candidate, gate], {"gate": "QQQ"})
        self.assertIn("REGN holds #8 today", text)
        self.assertNotIn("The score gap is", text)

    def test_defensive_top8_name_already_passes_rank_test(self):
        text = _watchlist_trigger_text(
            "PTC", _TestData.rich_top8(), [_TestData.rich_top8(), _TestData.rank8_gate()], {"gate": "SHY"}
        )
        self.assertIn("has done the hard part at #3", text)
        self.assertIn("cash-like Treasury ETF", text)
        self.assertIn("not a buy", text)

    def test_defensive_gate_overrides_holding_buffer(self):
        text = _watchlist_trigger_text(
            "MO", _TestData.held_rank11(), [_TestData.held_rank11(), _TestData.rank8_gate()], {"gate": "SHY"}
        )
        self.assertIn("held", text)
        self.assertIn("defense mode trumps the usual top-12 buffer", text)


class TestIntegrationBuild(unittest.TestCase):
    def test_sources_are_deterministic(self):
        from website.generate_sleeve_narratives import build_watchlist_narrative

        narrative = build_watchlist_narrative(
            "PTC", _TestData.rich_top8(), {}, None, {"gate": "QQQ"}, []
        )
        # Visible narratives explain the data without naming vendors.
        for field in ("whyOnWatchlist", "whatTriggersBuy"):
            self.assertNotIn("Alpaca", narrative[field])
            self.assertNotIn("FMP", narrative[field])
        # Source labels remain only as internal metadata.
        sources = narrative["sources"]
        self.assertEqual(
            sources["whyOnWatchlist"],
            "Alpaca price/volume data + FMP fundamentals (deterministic rules)",
        )
        self.assertEqual(
            sources["whatTriggersBuy"],
            "Alpaca bars + dm_paper sleeve rules (deterministic)",
        )
        # Catalyst/risk still keep their original base source.
        self.assertEqual(sources["catalyst"], "Alpaca news API + Alpaca bars")


class TestLLMNarrativePass(unittest.TestCase):
    def setUp(self):
        from website import generate_sleeve_narratives_llm as llm
        self.llm = llm
        self.data = _TestData.rich_top8()
        self.watchlist = [self.data, _TestData.rank8_gate()]
        self.pack = llm.build_fact_pack(
            "PTC", self.data, None, {"gate": "SHY", "holdings": {}},
            {"PTC": {"note": "PTC makes engineering software.", "risk": "Enterprise spending risk."}},
            watchlist=self.watchlist,
        )

    def test_llm_now_writes_why_and_buy_fields(self):
        self.assertIn("whyOnWatchlist", self.llm.WATCHLIST_FIELDS)
        self.assertIn("whatTriggersBuy", self.llm.WATCHLIST_FIELDS)

    def test_fact_pack_contains_verified_data_and_real_gate(self):
        self.assertEqual(self.pack["rank8_symbol"], "REGN")
        self.assertIsNone(self.pack["true_score_gap_to_rank8_points"])
        bubble = _TestData.bubble_rank9()
        bubble_pack = self.llm.build_fact_pack(
            "GD", bubble, None, {"gate": "QQQ", "holdings": {}},
            {"GD": {"note": "General Dynamics is a defense contractor.", "risk": "Program risk."}},
            watchlist=[_TestData.rank8_gate(), bubble],
        )
        self.assertEqual(bubble_pack["true_score_gap_to_rank8_points"], 1.6)
        self.assertEqual(self.pack["market_mode"], "DEFENSIVE (SHY)")
        self.assertTrue({44.5, 42.4, 32.4, 12.2}.issubset(set(self.pack["allowed_percentages"])))

    def test_valid_punchy_buy_text_passes(self):
        text = (
            "PTC has done the hard part at #3: +44.5% over six months, with profits up 32.4%. "
            "But new buys need risk-on while the strategy is defensive in SHY. Keep a top 8 rank "
            "at the next after-close check and it becomes a buy candidate."
        )
        self.assertTrue(self.llm.validate_field(text, "PTC", 3, 5, "whatTriggersBuy", self.pack))

    def test_invented_percentage_is_rejected(self):
        text = "PTC is #3 because the stock has gained +99.9% over six months."
        self.assertFalse(self.llm.validate_field(text, "PTC", 3, 5, "whyOnWatchlist", self.pack))

    def test_defensive_buy_text_must_acknowledge_risk_on(self):
        text = (
            "PTC is #3 with +44.5% over six months. It can become a buy candidate if it keeps "
            "a top 8 rank at the next after-close check."
        )
        self.assertFalse(self.llm.validate_field(text, "PTC", 3, 5, "whatTriggersBuy", self.pack))

    def test_provider_name_is_rejected(self):
        text = "PTC is #3 with +44.5% over six months, according to Alpaca data."
        self.assertFalse(self.llm.validate_field(text, "PTC", 3, 5, "whyOnWatchlist", self.pack))

    def test_normal_words_do_not_trigger_ema_filter(self):
        text = "PTC is #3 with +44.5% over six months, and demand remains firm."
        self.assertTrue(self.llm.validate_field(text, "PTC", 3, 5, "whyOnWatchlist", self.pack))

    def test_actual_indicator_acronym_is_rejected(self):
        text = "PTC is #3 with +44.5% over six months, and the EMA is supportive."
        self.assertFalse(self.llm.validate_field(text, "PTC", 3, 5, "whyOnWatchlist", self.pack))

    def test_watchlist_pack_has_no_holding_profit_targets(self):
        for key in ("avg_entry", "stop_loss", "profit_target_1", "profit_target_2"):
            self.assertNotIn(key, self.pack)


if __name__ == "__main__":
    unittest.main()
