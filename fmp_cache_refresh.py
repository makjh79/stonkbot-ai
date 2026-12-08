#!/usr/bin/env python3
"""FMP cache warmer for the STONK.AI watchlist.

Refreshes fundamentals for symbols currently in the live watchlist.
Run nightly or pre-market.  Designed to stay within FMP Starter limits
(300 calls/min) by defaulting to a very conservative 30 calls/min.
"""

import json
import sys
from pathlib import Path

import fmp_data

WATCHLIST_FILE = Path('/opt/stonk-ai/ai_watchlist_live.json')


def load_symbols():
    symbols = set()
    try:
        data = json.loads(WATCHLIST_FILE.read_text())
    except Exception as e:
        print(f'Could not load watchlist: {e}')
        return []
    for item in data.get('watchlist', []):
        sym = item.get('symbol')
        if sym:
            symbols.add(sym)
    return sorted(symbols)


def main():
    symbols = load_symbols()
    if not symbols:
        print('No symbols to refresh')
        return
    print(f'Refreshing FMP cache for {len(symbols)} watchlist symbols at 30 calls/min')
    summary = fmp_data.refresh_symbols(symbols, requests_per_min=30)
    print('Summary:', summary)


if __name__ == '__main__':
    main()
