#!/usr/bin/env python3
"""Fetch Alpaca clock and write market_status.json to /opt/stonk-ai and web root."""
import json
import os
import stat
from datetime import datetime, timezone, timedelta
from pathlib import Path
import requests

import market_calendar

BASE = Path('/opt/stonk-ai')
WEB = Path('/var/www/hedge-fund-website')
import pwd

# Resolve dynamically: stonkai's uid/gid changed when the account was recreated
# (was hardcoded 1001, actual is now 999:988) -> root cron chowned output files to a
# deleted uid every minute and the stonkai-side writer hit EACCES.
try:
    _pw = pwd.getpwnam("stonkai")
    STONKAI_UID, STONKAI_GID = _pw.pw_uid, _pw.pw_gid
except KeyError:
    STONKAI_UID = STONKAI_GID = 1001  # last-resort fallback

with open(BASE / 'alpaca_config.json') as f:
    cfg = json.load(f)

url = cfg.get('base_url', 'https://paper-api.alpaca.markets').rstrip('/') + '/v2/clock'
headers = {
    'APCA-API-KEY-ID': cfg['api_key'],
    'APCA-API-SECRET-KEY': cfg['api_secret'],
}

def _et_date_label(iso: str) -> str:
    """Return a friendly ET weekday label like 'Mon' or 'today'."""
    try:
        dt = datetime.fromisoformat(iso.replace('Z', '+00:00')).astimezone(timezone(timedelta(hours=-5)))
        et_now = datetime.now(timezone(timedelta(hours=-5)))
        if dt.date() == et_now.date():
            return 'today'
        return dt.strftime('%a')
    except Exception:
        return ''


try:
    r = requests.get(url, headers=headers, timeout=10)
    r.raise_for_status()
    data = r.json()
    today = datetime.now(timezone.utc).date()
    next_trading = market_calendar.next_trading_day(today)
    out = {
        'is_open': bool(data.get('is_open')),
        'mode': 'open' if data.get('is_open') else 'closed',
        'next_open': data.get('next_open'),
        'next_close': data.get('next_close'),
        'is_trading_day': market_calendar.is_trading_day(today),
        'next_trading_day': next_trading.isoformat(),
        'next_open_local_label': _et_date_label(data.get('next_open')) if data.get('next_open') else _et_date_label(next_trading.isoformat()),
        'timestamp': data.get('timestamp') or datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
    }
except Exception as exc:
    today = datetime.now(timezone.utc).date()
    next_trading = market_calendar.next_trading_day(today)
    out = {
        'is_open': False,
        'mode': 'error',
        'error': str(exc),
        'is_trading_day': market_calendar.is_trading_day(today),
        'next_trading_day': next_trading.isoformat(),
        'next_open_local_label': _et_date_label(next_trading.isoformat()),
        'timestamp': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
    }

def safe_chown(path: Path) -> None:
    """Only chown if we are root and the file is not already stonkai:stonkai."""
    try:
        st = path.stat()
        if st.st_uid == STONKAI_UID and st.st_gid == STONKAI_GID:
            return
        os.chown(path, STONKAI_UID, STONKAI_GID)
    except PermissionError:
        import logging
        logging.warning(f"Could not chown {path} to stonkai:stonkai; future updates may fail")

for dest in [BASE / 'market_status.json', WEB / 'market_status.json']:
    try:
        with open(dest, 'w') as f:
            json.dump(out, f, indent=2)
        os.chmod(dest, 0o644)
        safe_chown(dest)
    except PermissionError as exc:
        import logging
        logging.error(f"Failed to write {dest}: {exc}")

print(out['timestamp'], 'is_open=' + str(out['is_open']), 'mode=' + out['mode'])
