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

import concurrent.futures
import json
import logging
import os
import signal
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, List

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


def _score_one(symbol_data: tuple) -> tuple:
    symbol, s = symbol_data
    try:
        import yfinance as yf
        # Force yfinance to use a fresh session per process to reduce crumb/auth failures
        yf.set_tz_cache_location(os.path.expanduser("~/.cache/py-yfinance"))
    except Exception:
        pass

    try:
        from smart_money_factors import compute_smart_money_score

        def _timeout_handler(signum, frame):
            raise TimeoutError("smart-money")

        old = signal.signal(signal.SIGALRM, _timeout_handler)
        signal.alarm(8)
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
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)
        return symbol, result
    except Exception as e:
        logger.debug("Smart-money failed for %s: %s", symbol, e)
        return symbol, None


def apply_smart_money(input_path: Path, output_path: Path, max_workers: int = 4) -> None:
    raw = json.load(open(input_path))
    signals = raw.get("signals", [])
    logger.info(f"Applying smart-money scoring to {len(signals)} signals...")

    # Work in batches to reduce yfinance auth pressure
    results: Dict[str, dict] = {}
    batch_size = 50
    for i in range(0, len(signals), batch_size):
        batch = [(s["symbol"], s) for s in signals[i:i + batch_size]]
        logger.info(f"Batch {i // batch_size + 1}/{(len(signals) - 1) // batch_size + 1} ({len(batch)} symbols)")
        with concurrent.futures.ProcessPoolExecutor(max_workers=max_workers) as ex:
            futures = [ex.submit(_score_one, item) for item in batch]
            for future in concurrent.futures.as_completed(futures):
                try:
                    symbol, result = future.result(timeout=30)
                    if result:
                        results[symbol] = result
                except Exception as e:
                    logger.warning("Batch scoring error: %s", e)

    changed = 0
    for s in signals:
        symbol = s["symbol"]
        result = results.get(symbol)
        if not result:
            continue
        sms = result.get("smart_money_score", 0)
        s["smart_money_score"] = sms
        s["smart_money_breakdown"] = result.get("factor_breakdown", {})
        s["smart_money_tags"] = result.get("tags", [])
        # Replace total_score with smart-money score when it's meaningful
        if sms > 0:
            s["total_score"] = round(sms, 2)
            s["momentum_score"] = round(sms, 2)  # legacy consumers key off momentum_score sometimes
            changed += 1

    raw["generated_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    raw["count"] = len(signals)
    raw["scoring_model"] = "smart_money_v1"

    output_path.parent.mkdir(parents=True, exist_ok=True)
    json.dump(raw, open(output_path, "w"), indent=2, default=str)
    logger.info(f"Wrote {output_path} — replaced total_score for {changed}/{len(signals)} symbols")


if __name__ == "__main__":
    in_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("signals.json")
    out_path = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("signals_smart.json")
    apply_smart_money(in_path, out_path)
