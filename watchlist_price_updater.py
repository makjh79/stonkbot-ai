#!/usr/bin/env python3
"""Lightweight watchlist price refresher.

Reads the current ai_watchlist_live.json and dm_paper/sleeve_watchlist.json,
fetches live Alpaca SIP snapshots for every watchlist symbol, updates only the
price-related fields, and writes the files back to /opt/stonk-ai and the web
root.  Runs on a 30-second loop during US extended hours (04:00-20:00 ET) and
idles outside that window.

This is intentionally separate from dynamic_watchlist_manager.py: it does NOT
recompute readiness, tiers, or buy status.  It only refreshes live prices so
watchlist cards stay current during pre-market and after-hours.
"""

import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from alpaca_data import get_data_hub
from fetch_data_simple import is_market_open, is_extended_hours

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
)
logger = logging.getLogger('watchlist_price_updater')

SRC_DIR = Path('/opt/stonk-ai')
WEB_DIR = Path('/var/www/hedge-fund-website')
POLL_SEC = 30
IDLE_SEC = 300

WATCH_FILES = [
    ('ai_watchlist_live.json', 'watchlist'),
    ('dm_paper/sleeve_watchlist.json', 'watchlist'),
]


def _load_json(path: Path):
    try:
        return json.loads(path.read_text())
    except Exception as e:
        logger.warning(f"Could not load {path}: {e}")
        return None


def _write_json(path: Path, data):
    try:
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(data, indent=2, default=str))
        tmp.replace(path)
        return True
    except Exception as e:
        logger.error(f"Failed to write {path}: {e}")
        return False


def update_watchlist_prices(hub, filename, key):
    opt_path = SRC_DIR / filename
    web_path = WEB_DIR / filename
    data = _load_json(opt_path)
    if data is None:
        return False

    items = data.get(key, [])
    if not items:
        return False

    symbols = [item['symbol'] for item in items if item.get('symbol')]
    snaps = hub.get_snapshots(symbols)

    updated = 0
    for item in items:
        symbol = item.get('symbol')
        if not symbol:
            continue
        snap = snaps.get(symbol) or {}
        price = snap.get('price') or snap.get('daily_close')
        if not price:
            continue
        prev_close = snap.get('prev_close') or item.get('prev_close')
        daily_vwap = snap.get('daily_vwap') or item.get('daily_vwap')

        change_pct = item.get('change_pct', 0)
        change_amount = item.get('change_amount', 0)
        if prev_close and prev_close > 0:
            change_pct = round((price - prev_close) / prev_close * 100, 2)
            change_amount = round(price - prev_close, 2)

        item['price'] = round(price, 4)
        item['change_pct'] = change_pct
        item['change_amount'] = change_amount
        item['prev_close'] = prev_close
        item['bid'] = snap.get('bid') or round(price * 0.999, 2)
        item['ask'] = snap.get('ask') or round(price * 1.001, 2)
        item['daily_high'] = snap.get('daily_high')
        item['daily_low'] = snap.get('daily_low')
        item['daily_vwap'] = daily_vwap
        item['volume'] = snap.get('daily_volume') or item.get('volume')
        item['live_updated_at'] = datetime.now(timezone.utc).isoformat()
        updated += 1

    data['live_updated_at'] = datetime.now(timezone.utc).isoformat()
    data['market_open'] = is_market_open()
    data['extended_hours'] = is_extended_hours()

    ok1 = _write_json(opt_path, data)
    ok2 = _write_json(web_path, data)
    if ok1 or ok2:
        logger.info(f"Updated {updated}/{len(items)} prices in {filename}")
    return ok1 or ok2


def run_cycle(hub):
    for filename, key in WATCH_FILES:
        try:
            update_watchlist_prices(hub, filename, key)
        except Exception as e:
            logger.error(f"Cycle error for {filename}: {e}")


def main():
    logger.info('Watchlist price updater starting (30s during US extended hours 04:00-20:00 ET)')
    hub = get_data_hub()

    if '--once' in sys.argv:
        run_cycle(hub)
        return

    while True:
        try:
            if is_market_open() or is_extended_hours():
                run_cycle(hub)
                time.sleep(POLL_SEC)
            else:
                logger.debug('Outside extended hours - idle')
                time.sleep(IDLE_SEC)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            logger.error(f'Main loop error: {e}')
            time.sleep(60)


if __name__ == '__main__':
    main()
