#!/usr/bin/env python3
"""
Apply smart-money scoring to an existing signals.json file offline.

Why offline?
- yfinance blocks / throttles bulk requests and can hang the hot signal pipeline.
- Running this as a separate job lets us set a long timeout, retry per-symbol,
  and avoid destabilizing signal_engine.py.

Usage:
  python3 apply_smart_money_to_signals.py signals.json signals_smart.json

The script reads the old total_score as a baseline, computes smart-money scores
for each symbol, and replaces total_score with smart_money_score if available.
It also writes smart_money_score / smart_money_tags / smart_money_breakdown
into each signal dict so downstream consumers can see the factor breakdown.
"""

import json
import logging
import os
import signal
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, List

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


SMART_MONEY_BLEND = float(os.environ.get("SMART_MONEY_BLEND", "0.40"))


def _score_one(symbol, s: Dict) -> tuple:
    from smart_money_factors import compute_smart_money_score

    def _timeout_handler(signum, frame):
        raise TimeoutError("smart-money")

    old = signal.signal(signal.SIGALRM, _timeout_handler)
    signal.alarm(5)
    try:
        result = compute_smart_money_score(
            symbol=symbol,
            price=s.get("price", 0) or 100,
            closes=s.get("closes") or [s.get("price", 100)] * 130,
            volumes=s.get("volumes") or [1e6] * 30,
            momentum_20d=s.get("momentum_20d", 0),
            momentum_50d=s.get("momentum_50d", 0),
            momentum_126d=s.get("momentum_126d", 0),
            sector_20d_roc=s.get("sector_20d_roc", 0),
            sector_50d_roc=s.get("sector_50d_roc", 0),
            sector_126d_roc=s.get("sector_126d_roc", 0),
            volatility_20d=s.get("volatility_20d", 0.2),
            atr14=s.get("atr14", 2),
            spy_corr_20d=s.get("spy_corr_20d", 0.6),
            options_flow=None,
            spread_ok=True,
        )
        return symbol, result
    except Exception as e:
        logger.debug("Smart-money failed for %s: %s", symbol, e)
        return symbol, None
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def apply_smart_money(input_path: Path, output_path: Path) -> None:
    raw = json.load(open(input_path))
    signals = raw.get("signals", [])
    logger.info(f"Applying smart-money scoring to {len(signals)} signals...")

    # Refresh FMP cache for the full universe first.
    import fmp_data
    symbols = [s["symbol"] for s in signals]
    logger.info(f"Warming FMP cache for {len(symbols)} symbols at 300/min")
    refresh_summary = fmp_data.refresh_symbols(symbols, requests_per_min=300)
    logger.info(f"FMP refresh summary: {refresh_summary}")

    changed = 0
    for idx, s in enumerate(signals, 1):
        symbol = s["symbol"]
        result = _score_one(symbol, s)[1]
        if not result:
            continue
        sms = result.get("smart_money_score", 0)
        s["smart_money_score"] = sms
        s["smart_money_breakdown"] = result.get("factor_breakdown", {})
        s["smart_money_tags"] = result.get("tags", [])
        # Blend smart-money score into total_score so momentum engine isn't discarded.
        legacy = s.get("total_score", 0)
        if sms > 0:
            s["total_score"] = round(SMART_MONEY_BLEND * sms + (1.0 - SMART_MONEY_BLEND) * legacy, 2)
            s["momentum_score"] = round(s["total_score"], 2)
            changed += 1
        if idx % 50 == 0:
            logger.info(f"Scored {idx}/{len(signals)} symbols")

    raw["generated_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    raw["count"] = len(signals)
    raw["scoring_model"] = "smart_money_fmp_blend"

    output_path.parent.mkdir(parents=True, exist_ok=True)
    json.dump(raw, open(output_path, "w"), indent=2, default=str)
    logger.info(f"Wrote {output_path} — blended total_score for {changed}/{len(signals)} symbols")


if __name__ == "__main__":
    in_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("signals.json")
    out_path = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("signals_smart.json")
    apply_smart_money(in_path, out_path)
