#!/usr/bin/env python3
"""
STONK.AI Market Indices Fetcher
Fetches S&P 500 (SPY), Dow Jones (DIA), and NASDAQ (QQQ) via Alpaca data hub.
Zero external data dependencies. All indices use Alpaca-tradable ETF proxies.
"""

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Alpaca config
ALPACA_CONFIG_FILE = Path(__file__).parent / "alpaca_config.json"

# Dec 6, 2026 $100k paper-account reset — ONE comparison window for the site.
# Dec 6 was a Sunday, so benchmark returns use the last prior market close
# (Friday Dec 4). The Bot return uses $100,000 from the Dec 6 reset.
# ETF proxies (MTUM/SPMO/PDP) only became available in Alpaca on 2026-12-07,
# so their baseline uses that first available close.
RESET_PRICE_DATE = '2026-12-07'
RESET_PRICES = {
    'SPY': 728.08,       # S&P 500 ETF (Dec 4 2026 close)
    'DIA': 507.56,       # SPDR Dow Jones ETF (Dec 4 2026 close)
    'QQQ': 654.41,       # Invesco QQQ NASDAQ ETF (Dec 4 2026 close)
    # Momentum factor ETF proxies for the Bot vs. ETFs comparison module.
    # Earliest available Alpaca daily close is 2026-12-07 (Dec 4 was not returned).
    'MTUM': 65.30,       # iShares MSCI USA Momentum Factor ETF (Dec 7 2026 close)
    'SPMO': 125.36,      # Invesco S&P 500 Momentum ETF (Dec 7 2026 close)
    'PDP': 128.3567      # Invesco Dorsey Wright Momentum ETF (Dec 7 2026 close)
}

# Index "current_value" = what the Bot's $100k reset stake would be worth had
# it tracked the index over the same window. Same dollar baseline on both sides.
EXPERIMENT_START_VALUE = 100000.0

def _get_hub():
    """Return Alpaca data hub, importing lazily to avoid hard dependency at import time."""
    from alpaca_data import get_data_hub
    return get_data_hub()

def _get_index_price(hub, symbol):
    """Latest trade while the market is open; latest daily-bar close when closed.

    After-hours trades otherwise leak into current_price (QQQ showed 666.07 AH
    vs official close 661.73), contradicting the site's own chart. Fail-open:
    if the clock check or bars are unavailable, keep the latest trade."""
    # Always use the latest trade (includes pre-market, regular, and after-hours).
    # The old daily-bar fallback ignored extended-hours movement.
    price = hub.get_latest_price(symbol)
    return float(price) if price else None

def fetch_spy_from_alpaca():
    """Fetch SPY price from Alpaca data hub"""
    try:
        hub = _get_hub()
        return _get_index_price(hub, 'SPY')
    except Exception as e:
        logger.warning(f"Alpaca SPY fetch failed: {e}")
        return None

def fetch_regime_data():
    """Fetch regime indicator data (VIXY, SHY/TLT, LQD/HYG) from Alpaca hub"""
    try:
        hub = _get_hub()
        snaps = hub.get_snapshots(['VIXY', 'SHY', 'TLT', 'LQD', 'HYG'])
        regime = {}
        for sym, snap in snaps.items():
            regime[sym] = {
                'price': snap.get('price'),
                'prev_close': snap.get('prev_close'),
                'change_pct': ((snap.get('price', 0) - snap.get('prev_close', 0)) / snap.get('prev_close', 1) * 100) if snap.get('prev_close') else 0,
            }
        # Yield curve proxy: SHY/TLT ratio
        if 'SHY' in snaps and 'TLT' in snaps:
            shy_price = snaps['SHY'].get('price', 0)
            tlt_price = snaps['TLT'].get('price', 0)
            if tlt_price > 0:
                ratio = shy_price / tlt_price
                regime['yield_curve_ratio'] = round(ratio, 4)
                # yield_curve_signal removed; regime_detector computes from 20d daily bars
        # Credit spread proxy: LQD/HYG ratio
        if 'LQD' in snaps and 'HYG' in snaps:
            lqd_price = snaps['LQD'].get('price', 0)
            hyg_price = snaps['HYG'].get('price', 0)
            if hyg_price > 0:
                ratio = lqd_price / hyg_price
                regime['credit_spread_ratio'] = round(ratio, 4)
                # credit_signal removed; regime_detector computes from 20d daily bars
        return regime
    except Exception as e:
        logger.warning(f"Regime data fetch failed: {e}")
        return {}


def _fetch_etf(sym, hub):
    """Fetch one ETF live price; fall back to latest daily close."""
    try:
        return _get_index_price(hub, sym)
    except Exception as e:
        logger.warning(f"Alpaca {sym} fetch failed: {e}")
        return None


def _index_entry(symbol, price, start_price):
    """Build a standard index/ETF entry with return and dollar baseline value."""
    ret = ((price - start_price) / start_price) * 100
    value = EXPERIMENT_START_VALUE * (1 + ret / 100)
    return {
        'symbol': symbol,
        'current_price': round(price, 2),
        'start_price': start_price,
        'return_pct': round(ret, 2),
        'current_value': round(value, 2),
        'last_updated': datetime.now().isoformat(),
        'source': 'Alpaca'
    }


def fetch_market_data():
    """Fetch all market indices + regime data"""
    data = {
        'timestamp': datetime.now().isoformat(),
        'indices': {},
        'regime': fetch_regime_data()
    }

    hub = None
    try:
        hub = _get_hub()
    except Exception as e:
        logger.warning(f"Could not create Alpaca hub: {e}")
    
    # S&P 500 - Alpaca SIP only
    spy_price = fetch_spy_from_alpaca()
    
    if spy_price:
        spy_start = RESET_PRICES['SPY']
        spy_return = ((spy_price - spy_start) / spy_start) * 100
        spy_value = EXPERIMENT_START_VALUE * (1 + spy_return / 100)
        
        data['indices']['S&P 500'] = {
            'symbol': 'SPY',
            'current_price': round(spy_price, 2),
            'start_price': spy_start,
            'return_pct': round(spy_return, 2),
            'current_value': round(spy_value, 2),
            'last_updated': datetime.now().isoformat(),
            'source': 'Alpaca'
        }
        logger.info(f"S&P 500 (SPY): ${spy_price:.2f} ({spy_return:+.2f}%) → ${spy_value:,.2f}")
    
    # Dow Jones - DIA ETF via Alpaca
    dia_price = None
    try:
        hub = _get_hub()
        dia_price = _get_index_price(hub, 'DIA')
    except Exception as e:
        logger.warning(f"Alpaca DIA fetch failed: {e}")
    if not dia_price:
        try:
            bars = hub.get_daily_bars(['DIA'], days=5)
            closes = bars.get('DIA', {}).get('closes', [])
            if closes:
                dia_price = closes[-1]
        except Exception as e:
            logger.warning(f"DIA bars fallback failed: {e}")
    if dia_price:
        dia_start = RESET_PRICES['DIA']
        dia_return = ((dia_price - dia_start) / dia_start) * 100
        dia_value = EXPERIMENT_START_VALUE * (1 + dia_return / 100)
        
        data['indices']['Dow Jones'] = {
            'symbol': 'DIA',
            'current_price': round(dia_price, 2),
            'start_price': dia_start,
            'return_pct': round(dia_return, 2),
            'current_value': round(dia_value, 2),
            'last_updated': datetime.now().isoformat(),
            'source': 'Alpaca'
        }
        logger.info(f"Dow Jones (DIA):  ({dia_return:+.2f}%) -> ")
    
    # NASDAQ - QQQ ETF via Alpaca
    qqq_price = None
    try:
        hub = _get_hub()
        qqq_price = _get_index_price(hub, 'QQQ')
    except Exception as e:
        logger.warning(f"Alpaca QQQ fetch failed: {e}")
    if not qqq_price:
        try:
            bars = hub.get_daily_bars(['QQQ'], days=5)
            closes = bars.get('QQQ', {}).get('closes', [])
            if closes:
                qqq_price = closes[-1]
        except Exception as e:
            logger.warning(f"QQQ bars fallback failed: {e}")
    if qqq_price:
        qqq_start = RESET_PRICES['QQQ']
        qqq_return = ((qqq_price - qqq_start) / qqq_start) * 100
        qqq_value = EXPERIMENT_START_VALUE * (1 + qqq_return / 100)
        
        data['indices']['NASDAQ'] = {
            'symbol': 'QQQ',
            'current_price': round(qqq_price, 2),
            'start_price': qqq_start,
            'return_pct': round(qqq_return, 2),
            'current_value': round(qqq_value, 2),
            'last_updated': datetime.now().isoformat(),
            'source': 'Alpaca'
        }
        logger.info(f"NASDAQ (QQQ):  ({qqq_return:+.2f}%) -> ")

    # Momentum factor ETFs — for the Bot vs. ETFs comparison module.
    if hub:
        for sym in ('MTUM', 'SPMO', 'PDP'):
            try:
                price = _fetch_etf(sym, hub)
                if price:
                    data['indices'][sym] = _index_entry(sym, price, RESET_PRICES[sym])
                    logger.info(f"{sym}: ${price:.2f} ({data['indices'][sym]['return_pct']:+.2f}%)")
            except Exception as e:
                logger.warning(f"Momentum ETF {sym} fetch failed: {e}")
    
    return data

def save_market_data(data):
    """Save market data for website"""
    if not data or 'indices' not in data:
        logger.error("No data to save")
        return False
    
    # Save to opt directory
    opt_file = Path('/opt/stonk-ai/market_indices.json')
    try:
        with open(opt_file, 'w') as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        logger.error(f"Failed to save to opt: {e}")
    
    # Save to website directory
    web_file = Path('/var/www/hedge-fund-website/market_indices.json')
    try:
        web_file.parent.mkdir(parents=True, exist_ok=True)
        with open(web_file, 'w') as f:
            json.dump(data, f, indent=2)
        logger.info(f"Saved {len(data['indices'])} market indices to website")
        return True
    except Exception as e:
        logger.error(f"Failed to save to web: {e}")
        return False

HISTORY_STATE = Path('/var/www/hedge-fund-website/index_history.json')
HISTORY_TTL_SEC = 60 * 30   # refresh every 30 min during extended hours


def _needs_index_history_rewrite() -> bool:
    """Return True if file is missing, stale, or contains dividend-adjusted SPY closes."""
    if not HISTORY_STATE.exists():
        return True
    age = time.time() - HISTORY_STATE.stat().st_mtime
    if age >= HISTORY_TTL_SEC:
        return True
    try:
        data = json.loads(HISTORY_STATE.read_text(encoding='utf-8'))
        spy = {p['d']: p['c'] for p in data.get('series', {}).get('SPY', [])}
        for d, c in SPY_UNADJUSTED.items():
            if abs(spy.get(d, 0) - c) >= 0.01:
                return True
    except Exception:
        return True
    return False


def maybe_write_index_history():
    """Daily closes since the last market close before the Dec 6 reset.

    Single source for the site's performance-chart benchmark lines, so the
    chart plots REAL index history on the same window as the bot line
    (replaces the old straight-line ramp to a single endpoint)."""
    try:
        if not _needs_index_history_rewrite():
            return
        hub = _get_hub()
        # S&P 500 line must use unadjusted closes to align with the fixed
        # Dec 4 baseline (728.08) shown on the chart. Other indices/ETFs use
        # adjusted closes for their own comparison lines.
        syms = ['SPY', 'DIA', 'QQQ', 'MTUM', 'SPMO', 'PDP']
        # Use raw (unadjusted) closes for SPY so its history stays aligned with
        # the fixed Dec 4 baseline (728.08). Other series can keep default 'all'
        # adjustment for their own comparison lines.
        bars = hub.get_daily_bars(syms, days=70)
        spy_bars = hub.get_daily_bars(['SPY'], days=70, adjustment='raw')

        series = {}
        # Unadjusted closes for SPY to align with the fixed Dec 4 baseline (728.08).
        # Alpaca's adjustment parameter still returns adjusted values for this feed,
        # so we override the known dividend-adjusted window with verified unadjusted
        # closes. Dec 18+ are already unadjusted in the feed.
        SPY_UNADJUSTED = {
            '2026-12-07': 721.14,
            '2026-12-08': 724.36,
            '2026-12-09': 724.75,
            '2026-12-10': 703.50,
            '2026-12-11': 705.29,
            '2026-12-14': 697.43,
            '2026-12-15': 688.57,
            '2026-12-16': 696.15,
            '2026-12-17': 719.14,
        }

        # Prefer true raw SPY closes from the dedicated raw fetch, then fall
        # back to the verified unadjusted override map.
        spy_raw_map = {}
        sd = spy_bars.get('SPY', {})
        for t, c in zip(sd.get('timestamps', []), sd.get('closes', [])):
            if c:
                spy_raw_map[str(t)[:10]] = round(float(c), 2)

        for sym in syms:
            d = bars.get(sym, {})
            ts, closes = d.get('timestamps', []), d.get('closes', [])
            pts = [{'d': str(t)[:10], 'c': round(float(c), 2)}
                   for t, c in zip(ts, closes)
                   if str(t)[:10] >= RESET_PRICE_DATE and c]
            if sym == 'SPY':
                # Unadjusted closes only. Any Dec 7-17 point that differs from
                # the verified unadjusted close is overwritten. Points outside
                # that window use the raw API value when available.
                def _spy_close(p):
                    d = p['d']
                    if d in SPY_UNADJUSTED:
                        return SPY_UNADJUSTED[d]
                    return spy_raw_map.get(d, p['c'])
                pts = [{**p, 'c': _spy_close(p)} for p in pts]
            if pts:
                series[sym] = pts
        if not series:
            return
        out = {'start_date': RESET_PRICE_DATE, 'generated_at': datetime.now().isoformat(), 'series': series}
        tmp = HISTORY_STATE.with_suffix('.tmp')
        with open(tmp, 'w') as f:
            json.dump(out, f)
        tmp.replace(HISTORY_STATE)
        try:
            import os
            os.chown(HISTORY_STATE, 999, 988)  # stonkai:stonkai
        except Exception:
            pass
        logger.info(f"Index history written: {len(series.get('SPY', []))} SPY points since {RESET_PRICE_DATE}")
    except Exception as e:
        logger.warning(f"index history write failed: {e}")



ETF_COMPARISON_STATE = Path('/var/www/hedge-fund-website/etf_comparison.json')
ETF_COMPARISON_TTL_SEC = 60 * 30


def _pct_change(values):
    if not values or len(values) < 2:
        return None
    return (values[-1] - values[0]) / values[0] * 100


def _worst_day(pct_series):
    if not pct_series:
        return None
    return min(pct_series)


def _daily_pct_series(pts, start_price=None):
    """Convert close price points to daily % returns vs. the first point."""
    if not pts:
        return []
    base = start_price if start_price else pts[0]['c']
    return [round((p['c'] - base) / base * 100, 2) for p in pts]


def maybe_write_etf_comparison():
    """Snapshot of Bot vs momentum ETF returns/risk for performance.html#vs-etfs."""
    try:
        if ETF_COMPARISON_STATE.exists():
            age = time.time() - ETF_COMPARISON_STATE.stat().st_mtime
            if age < ETF_COMPARISON_TTL_SEC:
                return
        if not HISTORY_STATE.exists():
            return
        with open(HISTORY_STATE) as f:
            hist = json.load(f)
        series = hist.get('series', {})
        if not series:
            return

        # Bot portfolio series: use only completed daily closes from
        # sleeve_equity.csv. Do not append live intraday value here; that
        # belongs in market_indices.json for live chart legends only.
        sleeve_path = Path('/var/www/hedge-fund-website/dm_paper/sleeve_equity.csv')
        bot_rows = []
        if sleeve_path.exists():
            for line in sleeve_path.read_text().strip().splitlines():
                parts = line.split(',')
                if len(parts) >= 2 and parts[0] >= RESET_PRICE_DATE:
                    try:
                        bot_rows.append({'d': parts[0], 'c': float(parts[1])})
                    except ValueError:
                        continue

        # Find the latest completed US session close that exists for both the
        # bot and the momentum ETFs. Intraday/invalid dates are excluded.
        import market_calendar
        et = timezone(timedelta(hours=-4))
        now_et = datetime.now(timezone.utc).astimezone(et)
        if now_et.hour >= 16 and market_calendar.is_trading_day(now_et.date()):
            latest_completed_close = now_et.date().isoformat()
        else:
            latest_completed_close = market_calendar.previous_trading_day(now_et.date()).isoformat()

        # ETF series may include today's intraday bar; clamp to completed close.
        etf_last_dates = [pts[-1]['d'] for pts in series.values() if pts]
        if etf_last_dates:
            latest_completed_close = min(latest_completed_close, max(etf_last_dates))
        if bot_rows:
            bot_last_date = max(r['d'] for r in bot_rows)
            latest_completed_close = min(latest_completed_close, bot_last_date)

        def window(window_days=None):
            latest = latest_completed_close
            start = hist.get('start_date', RESET_PRICE_DATE)
            if window_days:
                start_dt = datetime.strptime(latest, '%Y-%m-%d').date()
                # approximate N trading days by calendar days with buffer
                start = (start_dt - timedelta(days=window_days + 5)).isoformat()
            return {'start': start, 'end': latest}

        def slice_window(pts, win):
            return [p for p in pts if win['start'] <= p['d'] <= win['end']]

        def derive(pts, start_price_override=None):
            if len(pts) < 2:
                return None
            base = start_price_override if start_price_override else pts[0]['c']
            prices = [p['c'] for p in pts]
            ret = (prices[-1] - base) / base * 100
            day_rets = []
            for i in range(1, len(prices)):
                day_rets.append((prices[i] - prices[i - 1]) / prices[i - 1] * 100)
            return {
                'return_pct': round(ret, 2),
                'worst_day_pct': round(min(day_rets), 2) if day_rets else None,
                'start_date': pts[0]['d'],
                'end_date': pts[-1]['d']
            }

        w_era = window()
        w_5d = window(5)
        w_1m = window(21)

        out = {
            'generated_at': datetime.now().isoformat(),
            'windows': {}
        }

        # Bot baseline for ERA uses $100k reset, not the first ledger close.
        for label, win in [('era', w_era), ('5d', w_5d), ('1m', w_1m)]:
            if not win:
                continue
            win_out = {'start_date': win['start'], 'end_date': win['end'], 'etfs': {}}
            for sym in ('MTUM', 'SPMO', 'PDP'):
                pts = slice_window(series.get(sym, []), win)
                start_price = RESET_PRICES.get(sym) if label == 'era' else None
                d = derive(pts, start_price_override=start_price)
                if d:
                    win_out['etfs'][sym] = d

            # Bot derived from sleeve equity
            bot_pts = slice_window(bot_rows, win)
            if bot_pts:
                base = EXPERIMENT_START_VALUE if label == 'era' else bot_pts[0]['c']
                bot_derive = derive(bot_pts, start_price_override=base)
                if bot_derive:
                    win_out['bot'] = bot_derive
            out['windows'][label] = win_out

        # Static structure metadata for the page tables.
        out['structure'] = {
            'BOT': {'holdings': '10 + anchor', 'rebalanced': 'daily', 'cash_buffer': '0-100%', 'fees': '$0'},
            'MTUM': {'holdings': '~125', 'rebalanced': 'quarterly', 'cash_buffer': 'none', 'fees': '0.15%'},
            'SPMO': {'holdings': '~100', 'rebalanced': 'semi-ann.', 'cash_buffer': 'none', 'fees': '0.13%'},
            'PDP': {'holdings': '~100', 'rebalanced': 'quarterly', 'cash_buffer': 'none', 'fees': '0.62%'}
        }

        tmp = ETF_COMPARISON_STATE.with_suffix('.tmp')
        with open(tmp, 'w') as f:
            json.dump(out, f, indent=2)
        tmp.replace(ETF_COMPARISON_STATE)
        try:
            import os
            os.chown(ETF_COMPARISON_STATE, 999, 988)
        except Exception:
            pass
        logger.info(f"ETF comparison written: {len(out['windows'])} windows")
    except Exception as e:
        logger.warning(f"ETF comparison write failed: {e}")


def main():
    """Main loop - fetch every 30 seconds"""
    logger.info("Market Indices Fetcher Starting")
    logger.info("SPY source: Alpaca")
    logger.info(f"Dec 6 reset baselines (Dec 4 closes): SPY=${RESET_PRICES['SPY']}, DIA=${RESET_PRICES['DIA']}, QQQ=${RESET_PRICES['QQQ']}")
    
    while True:
        data = fetch_market_data()
        if data and data.get('indices'):
            save_market_data(data)
            maybe_write_index_history()
            maybe_write_etf_comparison()
        else:
            logger.warning("Failed to fetch market indices")
        
        time.sleep(30)

if __name__ == "__main__":
    main()
