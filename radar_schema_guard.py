#!/usr/bin/env python3
"""Validate market_regime.json schema against what market-analyzer.html expects.

Run this before every deploy. Fail the pipeline if the JSON drifts from the
frontend contract. Catches the silent "—" bug where JS looks for a key that
Python no longer emits.

Usage:
    python3 radar_schema_guard.py /path/to/market_regime.json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

# ── Schema: paths the JS references and their required types ─────────────────
# format: (dotted_path, required_type_or_tuple, description)
# Use "present" type for "must exist but any type is fine"
SCHEMA = [
    # Top-level
    ("timestamp", str, "ISO timestamp for freshness"),
    ("fgi", (int, float), "Fear & Greed Index 0-100"),
    ("regime", str, "Regime label (Accumulate/Hold/Trim/Defend/Crash)"),
    ("regime_label", str, "Human-readable regime"),
    ("signal", str, "Signal label (Buy/Sell/Hold/Cover)"),
    ("signal_label", str, "Human-readable signal"),
    ("signal_strength", (str, int, float), "Signal strength (label or 0-100)"),
    ("confidence", str, "Confidence label"),
    ("confidence_value", (int, float), "Confidence score 0-100"),

    # Components the lens cards depend on
    ("components.primary_trend.SPY.price_vs_sma50_pct", (int, float, type(None)), "SPY vs 50 SMA"),
    ("components.primary_trend.SPY.price_vs_sma200_pct", (int, float, type(None)), "SPY vs 200 SMA"),
    ("components.primary_trend.composite_score", (int, float, type(None)), "Trend composite"),
    ("components.internal_breadth.ema50.above", (int, type(None)), "Stocks above 50 EMA"),
    ("components.internal_breadth.ema50.pct", (int, float, type(None)), "% above 50 EMA"),
    ("components.internal_breadth.ema200.above", (int, type(None)), "Stocks above 200 EMA"),
    ("components.internal_breadth.ema200.pct", (int, float, type(None)), "% above 200 EMA"),
    ("components.internal_breadth.mcClellan_oscillator", (int, float, type(None)), "McClellan"),
    ("components.internal_breadth.new_highs", (int, type(None)), "52W highs"),
    ("components.internal_breadth.new_lows", (int, type(None)), "52W lows"),
    ("components.vol_credit.vix_value", (int, float, type(None)), "VIX level"),
    ("components.vol_credit.spy_realized_annual_pct", (int, float, type(None)), "SPY realized vol"),
    ("components.vol_credit.vix_term_ratio", (int, float, type(None)), "VIX/VIX3M ratio"),
    ("components.vol_credit.vix_term_source", (str, type(None)), "Term source label"),
    ("components.vol_credit.credit", dict, "Credit detail block"),
    # Credit must have ONE of these (enforced below, not via type)
    ("components.vol_credit.score", (int, float, type(None)), "Vol-credit composite"),

    ("components.options_fear.ratio", (int, float, type(None)), "Broad P/C ratio"),
    ("components.options_fear.smoothed_days", (int, type(None)), "Smoothing window"),
    ("components.options_fear.symbols", dict, "Per-symbol ratios"),

    ("components.fmp_fundamental_breadth.aggregate", dict, "Fundamental aggregates"),
    ("components.fmp_fundamental_breadth.aggregate.eps_growth", (int, float, type(None)), "EPS growth"),
    ("components.fmp_fundamental_breadth.aggregate.revenue_growth", (int, float, type(None)), "Revenue growth"),
    ("components.fmp_fundamental_breadth.aggregate.fcf_positive", (int, float, type(None)), "FCF positive %"),
    ("components.fmp_fundamental_breadth.aggregate.low_debt", (int, float, type(None)), "Low debt %"),
    ("components.fmp_fundamental_breadth.aggregate.current_ratio", (int, float, type(None)), "Current ratio %"),

    ("components.fmp_earnings_momentum.overall_score", (int, float, type(None)), "Earnings momentum"),
    ("components.fmp_earnings_momentum.eps_revision_score", (int, float, type(None)), "EPS revision"),
    ("components.fmp_earnings_momentum.revenue_revision_score", (int, float, type(None)), "Revenue revision"),

    ("components.fmp_credit_quality.medians", (dict, type(None)), "Credit quality medians"),

    ("components.bot_universe.score", (int, float, type(None)), "Watchlist health"),
    ("components.bot_positioning", (dict, type(None)), "Bot positioning"),

    # Macro snapshot (lens detail view)
    ("components.macro_snapshot", (dict, type(None)), "Macro snapshot"),

    # Lenses object (lens_name -> lens_data)
    ("lenses", dict, "Lens definitions by name"),
]


def _get(obj: dict, path: str) -> tuple[Any, bool]:
    """Return (value, exists)."""
    parts = path.split(".")
    cur = obj
    for p in parts:
        if isinstance(cur, dict) and p in cur:
            cur = cur[p]
        else:
            return None, False
    return cur, True


def validate(data: dict) -> list[str]:
    """Return list of error messages. Empty = valid."""
    errors = []
    for path, expected_types, desc in SCHEMA:
        val, exists = _get(data, path)
        if not exists:
            errors.append(f"MISSING: {path} ({desc})")
            continue
        if expected_types != "present" and not isinstance(val, expected_types):
            errors.append(f"WRONG TYPE: {path} = {type(val).__name__}, expected {expected_types} ({desc})")

    # ── Cross-field constraints ───────────────────────────────────────────
    # Credit block: must have EITHER ratio OR spread_bp (what JS reads)
    credit, ok = _get(data, "components.vol_credit.credit")
    if ok and isinstance(credit, dict):
        has_ratio = "ratio" in credit and credit["ratio"] is not None
        has_spread = "spread_bp" in credit and credit["spread_bp"] is not None
        if not has_ratio and not has_spread:
            errors.append(
                "CREDIT DATA: components.vol_credit.credit must have either 'ratio' (HYG/IEF) "
                "or 'spread_bp' (HY OAS). Both are missing or null."
            )

    return errors


def main() -> int:
    if len(sys.argv) < 2:
        path = "/opt/stonk-ai/dm_paper/market_regime.json"
    else:
        path = sys.argv[1]

    p = Path(path)
    if not p.exists():
        print(f"[!] File not found: {path}", file=sys.stderr)
        return 2

    with open(p) as f:
        data = json.load(f)

    errors = validate(data)
    if errors:
        print(f"[SCHEMA FAIL] {len(errors)} error(s) in {path}:")
        for e in errors:
            print(f"  • {e}")
        return 1

    print(f"[SCHEMA OK] {path} — all {len(SCHEMA)} fields present and typed correctly.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
