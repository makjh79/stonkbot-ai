#!/usr/bin/env python3
"""Apply smart-money scoring to the current watchlist universe only."""
import json
import logging
import os
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

SMART_MONEY_BLEND = float(os.environ.get("SMART_MONEY_BLEND", "0.40"))

SIGNALS_PATH = Path('/opt/stonk-ai/signals.json')
WATCHLIST_PATH = Path('/opt/stonk-ai/ai_watchlist_live.json')


def load_watchlist_symbols():
    data = json.loads(WATCHLIST_PATH.read_text())
    return sorted({item['symbol'] for item in data.get('watchlist', []) if item.get('symbol')})


def _score_one(symbol, s):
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
        logger.warning("Smart-money failed for %s: %s", symbol, e)
        return symbol, None
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def main():
    symbols = load_watchlist_symbols()
    logger.info(f"Applying smart-money scoring to {len(symbols)} watchlist symbols")

    # Assume FMP cache is already warm from fmp_cache_refresh.py / fmp_data.refresh_symbols.
    # This keeps the hot overlay fast and avoids FMP rate-limit pauses.

    raw = json.loads(SIGNALS_PATH.read_text())
    signals = raw.get("signals", [])
    sig_map = {s['symbol']: s for s in signals}

    changed = 0
    for symbol in symbols:
        s = sig_map.get(symbol)
        if not s:
            continue
        _, result = _score_one(symbol, s)
        if not result:
            continue
        sms = result.get("smart_money_score", 0)
        s["smart_money_score"] = sms
        s["smart_money_breakdown"] = result.get("factor_breakdown", {})
        s["smart_money_tags"] = result.get("tags", [])
        legacy = s.get("total_score", 0)
        if sms > 0:
            s["total_score"] = round(SMART_MONEY_BLEND * sms + (1.0 - SMART_MONEY_BLEND) * legacy, 2)
            s["momentum_score"] = round(s["total_score"], 2)
            changed += 1

    raw["generated_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    raw["scoring_model"] = "smart_money_fmp_blend_watchlist"
    SIGNALS_PATH.write_text(json.dumps(raw, indent=2, default=str))
    logger.info(f"Updated {SIGNALS_PATH} — blended total_score for {changed}/{len(symbols)} watchlist symbols")


if __name__ == '__main__':
    main()
