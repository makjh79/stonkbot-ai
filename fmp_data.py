#!/usr/bin/env python3
"""FMP (Financial Modeling Prep) data wrapper for STONK.AI.

Fetches company profile, key metrics, income statements, earnings, analyst
estimates, insider trading, and economic calendar.  All data is cached locally
in data/fmp_cache.json with a configurable TTL so the hot signal engine never
blocks on the network.

API docs: https://site.financialmodelingprep.com/developer/docs/stable
"""

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import requests

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
logger = logging.getLogger('fmp_data')

CONFIG_FILE = Path(__file__).parent / 'fmp_config.json'
CACHE_FILE = Path(__file__).parent / 'data' / 'fmp_cache.json'
BASE_URL = 'https://financialmodelingprep.com/stable'

# Default cache TTLs in seconds
TTL_PROFILE = 24 * 3600
TTL_METRICS_TTM = 24 * 3600
TTL_INCOME = 7 * 24 * 3600
TTL_EARNINGS = 24 * 3600
TTL_ESTIMATES = 24 * 3600
TTL_INSIDER = 24 * 3600
TTL_ANALYST = 24 * 3600
TTL_ECONOMIC = 24 * 3600


def load_config() -> Dict:
    if not CONFIG_FILE.exists():
        raise FileNotFoundError(f'FMP config not found at {CONFIG_FILE}')
    return json.loads(CONFIG_FILE.read_text())


def load_cache() -> Dict:
    if not CACHE_FILE.exists():
        return {}
    try:
        return json.loads(CACHE_FILE.read_text())
    except Exception as e:
        logger.warning(f'Failed to read FMP cache: {e}')
        return {}


def save_cache(cache: Dict):
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE_FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps(cache, indent=2, default=str))
    tmp.replace(CACHE_FILE)


def _key(symbol: str, endpoint: str) -> str:
    return f'{symbol}:{endpoint}'


def _get(endpoint: str, params: Optional[Dict] = None, timeout: int = 30, retries: int = 3) -> Optional[List]:
    cfg = load_config()
    params = dict(params or {})
    params['apikey'] = cfg['api_key']
    url = f'{BASE_URL}/{endpoint}'
    for attempt in range(retries + 1):
        try:
            resp = requests.get(url, params=params, timeout=timeout)
            if resp.status_code == 429:
                sleep = min(2 ** attempt, 60)
                logger.warning(f'FMP rate limit (429) on {endpoint}, backing off {sleep:.1f}s')
                time.sleep(sleep)
                continue
            if resp.status_code != 200:
                logger.warning(f'FMP {endpoint} -> {resp.status_code}: {resp.text[:200]}')
                return None
            data = resp.json()
            if isinstance(data, list):
                return data
            if isinstance(data, dict):
                return [data]
            return []
        except Exception as e:
            logger.warning(f'FMP {endpoint} error: {e}')
            if attempt < retries:
                time.sleep(1)
                continue
            return None
    return None


def _fetch_cached(symbol: str, endpoint: str, ttl: int, fetch_fn) -> Optional[Dict]:
    cache = load_cache()
    key = _key(symbol, endpoint)
    now = datetime.now(timezone.utc).timestamp()
    entry = cache.get(key)
    if entry and (now - entry.get('ts', 0)) < ttl:
        return entry.get('data')
    data = fetch_fn()
    if data is not None:
        cache[key] = {'ts': now, 'data': data}
        save_cache(cache)
    return data


def get_profile(symbol: str) -> Optional[Dict]:
    def fetch():
        rows = _get('profile', {'symbol': symbol})
        return rows[0] if rows else None
    return _fetch_cached(symbol, 'profile', TTL_PROFILE, fetch)


def get_key_metrics_ttm(symbol: str) -> Optional[Dict]:
    def fetch():
        rows = _get('key-metrics-ttm', {'symbol': symbol})
        return rows[0] if rows else None
    return _fetch_cached(symbol, 'key-metrics-ttm', TTL_METRICS_TTM, fetch)


def get_income_statement(symbol: str, period: str = 'quarter', limit: int = 8) -> List[Dict]:
    def fetch():
        rows = _get('income-statement', {'symbol': symbol, 'period': period, 'limit': limit})
        return rows or []
    data = _fetch_cached(symbol, f'income-statement-{period}-{limit}', TTL_INCOME, fetch)
    return data or []


def get_earnings_surprises(symbol: str, limit: int = 8) -> List[Dict]:
    def fetch():
        rows = _get('earnings-surprises', {'symbol': symbol})
        return rows or []
    data = _fetch_cached(symbol, 'earnings-surprises', TTL_EARNINGS, fetch)
    return data or []


def get_analyst_estimates(symbol: str) -> Optional[Dict]:
    def fetch():
        # Annual estimates are available on Starter; quarterly is premium-only.
        rows = _get('analyst-estimates', {'symbol': symbol, 'period': 'annual'})
        return rows[0] if rows else None
    return _fetch_cached(symbol, 'analyst-estimates', TTL_ESTIMATES, fetch)


def get_financial_growth(symbol: str, period: str = 'quarter', limit: int = 4) -> List[Dict]:
    def fetch():
        rows = _get('financial-growth', {'symbol': symbol, 'period': period, 'limit': limit})
        return rows or []
    data = _fetch_cached(symbol, f'financial-growth-{period}-{limit}', TTL_INCOME, fetch)
    return data or []


def get_cash_flow_statement(symbol: str, period: str = 'quarter', limit: int = 1) -> List[Dict]:
    def fetch():
        rows = _get('cash-flow-statement', {'symbol': symbol, 'period': period, 'limit': limit})
        return rows or []
    data = _fetch_cached(symbol, f'cash-flow-{period}-{limit}', TTL_INCOME, fetch)
    return data or []


def get_balance_sheet_statement(symbol: str, period: str = 'quarter', limit: int = 1) -> List[Dict]:
    def fetch():
        rows = _get('balance-sheet-statement', {'symbol': symbol, 'period': period, 'limit': limit})
        return rows or []
    data = _fetch_cached(symbol, f'balance-sheet-{period}-{limit}', TTL_INCOME, fetch)
    return data or []


def batch_fetch(symbols: List[str], endpoint: str, params_builder, max_symbols: int = 1, requests_per_min: int = 60) -> Dict[str, List]:
    """Fetch a single endpoint for many symbols using single-symbol requests.

    FMP Starter/trial plans throttle aggressively, so we pace requests to
    `requests_per_min` (default 60/min) with no concurrency.  Already-cached
    symbols are skipped by callers, but we also skip here if a 429 is hit and
    back off for the rest of the batch.
    """
    import time
    results = {}
    min_interval = 60.0 / requests_per_min
    last_request = 0
    consecutive_429 = 0
    for sym in symbols:
        now = time.time()
        wait = min_interval - (now - last_request)
        if wait > 0:
            time.sleep(wait)
        params = params_builder([sym])
        rows = _get(endpoint, params)
        last_request = time.time()
        if rows is None:
            consecutive_429 += 1
            if consecutive_429 >= 3:
                logger.warning(f"Hit 3 consecutive failures on {endpoint}, pausing batch")
                break
            continue
        consecutive_429 = 0
        if rows:
            results[sym] = rows
    return results


def refresh_symbols(symbols: List[str], requests_per_min: int = 60, include_insider: bool = False) -> Dict[str, Dict]:
    """Warm FMP cache for a list of symbols. Returns summary of fetched records."""
    logger.info(f'Refreshing FMP cache for {len(symbols)} symbols at {requests_per_min}/min')
    summary = {'profile': 0, 'metrics': 0, 'income': 0, 'growth': 0, 'cashflow': 0, 'balance': 0, 'estimates': 0}
    profiles = batch_fetch(symbols, 'profile', lambda b: {'symbol': ','.join(b)}, requests_per_min=requests_per_min)
    metrics = batch_fetch(symbols, 'key-metrics-ttm', lambda b: {'symbol': ','.join(b)}, requests_per_min=requests_per_min)
    income = batch_fetch(symbols, 'income-statement', lambda b: {'symbol': ','.join(b), 'period': 'quarter', 'limit': 4}, requests_per_min=requests_per_min)
    growth = batch_fetch(symbols, 'financial-growth', lambda b: {'symbol': ','.join(b), 'period': 'quarter', 'limit': 4}, requests_per_min=requests_per_min)
    cashflow = batch_fetch(symbols, 'cash-flow-statement', lambda b: {'symbol': ','.join(b), 'period': 'quarter', 'limit': 1}, requests_per_min=requests_per_min)
    balance = batch_fetch(symbols, 'balance-sheet-statement', lambda b: {'symbol': ','.join(b), 'period': 'quarter', 'limit': 1}, requests_per_min=requests_per_min)
    estimates = batch_fetch(symbols, 'analyst-estimates', lambda b: {'symbol': ','.join(b), 'period': 'annual'}, requests_per_min=requests_per_min)

    cache = load_cache()
    now = datetime.now(timezone.utc).timestamp()

    for sym in symbols:
        if sym in profiles:
            cache[_key(sym, 'profile')] = {'ts': now, 'data': profiles[sym][0]}
            summary['profile'] += 1
        if sym in metrics:
            cache[_key(sym, 'key-metrics-ttm')] = {'ts': now, 'data': metrics[sym][0]}
            summary['metrics'] += 1
        if sym in income:
            cache[_key(sym, 'income-statement-quarter-4')] = {'ts': now, 'data': income[sym]}
            summary['income'] += 1
        if sym in growth:
            cache[_key(sym, 'financial-growth-quarter-4')] = {'ts': now, 'data': growth[sym]}
            summary['growth'] += 1
        if sym in cashflow:
            cache[_key(sym, 'cash-flow-quarter-1')] = {'ts': now, 'data': cashflow[sym]}
            summary['cashflow'] += 1
        if sym in balance:
            cache[_key(sym, 'balance-sheet-quarter-1')] = {'ts': now, 'data': balance[sym]}
            summary['balance'] += 1
        if sym in estimates:
            cache[_key(sym, 'analyst-estimates')] = {'ts': now, 'data': estimates[sym][0]}
            summary['estimates'] += 1

    save_cache(cache)
    logger.info(f'FMP refresh summary: {summary}')
    return summary


def get_earnings_calendar(symbol: str) -> Optional[Dict]:
    """Fetch the next earnings date for a single symbol from FMP.

    Returns the first future earnings event dict with keys like:
    {'symbol': 'AAPL', 'date': '2026-01-28', 'epsEstimated': 2.35, ...}
    or None if none found.

    Uses the bulk earnings-calendar endpoint with a 90-day window and
    filters client-side for the requested symbol.
    """
    from datetime import date, timedelta
    cfg = load_config()
    key = cfg.get('api_key')
    if not key:
        return None
    try:
        today = date.today()
        end = today + timedelta(days=90)
        r = requests.get(
            f'{BASE_URL}/earnings-calendar',
            params={
                'from': today.isoformat(),
                'to': end.isoformat(),
                'apikey': key,
            },
            timeout=20,
        )
        if r.status_code != 200:
            return None
        rows = r.json()
        if not isinstance(rows, list):
            return None
        today_s = str(today)
        for row in rows:
            if (row.get('symbol') or '').upper() == symbol.upper():
                ed = row.get('date') or ''
                if ed and ed >= today_s:
                    return row
        return None
    except Exception as exc:
        logger.debug('FMP earnings-calendar failed for %s: %s', symbol, exc)
        return None


def get_cached(symbol: str, endpoint: str) -> Optional[Dict]:
    cache = load_cache()
    entry = cache.get(_key(symbol, endpoint))
    return entry.get('data') if entry else None
