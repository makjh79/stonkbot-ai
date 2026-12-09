#!/usr/bin/env python3
"""
STONK.AI Health Check Script
Monitors cron-based bot pipeline and data freshness.
"""

import subprocess
import json
import os
import re
from datetime import datetime, timezone, timedelta

# Configuration
BOT_DIR = '/opt/stonk-ai'
WEB_DIR = '/var/www/hedge-fund-website'
ALPACA_CONFIG = f'{BOT_DIR}/alpaca_config.json'

# Cron jobs to monitor. Critical ones must have run within max_age_seconds.
# 'script' is matched against cron entries and ps output.
CRON_JOBS = {
    'market_analyzer.py': {'name': 'Market Analyzer', 'critical': True, 'max_age': 21600, 'market_hours_only': True},
    'sync_bot_state.py': {'name': 'Bot State Sync', 'critical': True, 'max_age': 4200},
    'dynamic_watchlist_manager.py': {'name': 'Watchlist Rotation', 'critical': False, 'max_age': 900},
    'live_price_updater.py': {'name': 'Live Price Updater', 'critical': False, 'max_age': 900, 'market_hours_only': True},
    'enrich_watchlist_with_alpaca.py': {'name': 'Watchlist Enricher', 'critical': False, 'max_age': 86400},
    'generate_sleeve_narratives.py': {'name': 'Sleeve Narratives', 'critical': False, 'max_age': 86400},
    'update_market_status.py': {'name': 'Market Status', 'critical': False, 'max_age': 300},
}

# Long-running / ad-hoc daemons that are still expected
OPTIONAL_DAEMONS = {
    'fetch_data_simple.py': {'name': 'Legacy Data Fetcher', 'critical': False},
}

CROWD_SENTIMENT_FILE = f'{WEB_DIR}/crowd_sentiment.json'
CROWD_SENTIMENT_MAX_AGE = 3600  # 1 hour

MARKET_STATUS_FILE = f'{WEB_DIR}/market_status.json'
SLEEVE_STATE_FILE = f'{BOT_DIR}/dm_paper/sleeve_state.json'


def now():
    return datetime.now(timezone.utc)


def parse_iso(ts):
    if not ts:
        return None
    try:
        ts = ts.strip().replace('Z', '+00:00')
        return datetime.fromisoformat(ts)
    except Exception:
        return None


def find_process_by_script(script_name):
    """Find a running process by script name."""
    try:
        result = subprocess.run(
            ['pgrep', '-f', script_name],
            capture_output=True, text=True
        )
        if result.returncode == 0:
            for pid in result.stdout.strip().split('\n'):
                if pid and pid.isdigit():
                    return int(pid)
    except Exception:
        pass
    return None


# Map script base names to their actual log file names when they differ.
LOG_NAME_MAP = {
    'dynamic_watchlist_manager': 'watchlist_rotation',
    'enrich_watchlist_with_alpaca': 'watchlist_enrich',
    'generate_sleeve_narratives': 'sleeve_narratives',
    'update_market_status': 'market_status',
}

# Some jobs write no log; we infer freshness from their output file.
OUTPUT_FILE_MAP = {
    'update_market_status.py': f'{WEB_DIR}/market_status.json',
}

def last_cron_run(script_name, max_age):
    """
    Check whether a cron-managed script has run recently by looking at its log
    file mtime or output file mtime. Falls back to syslog and process list.
    """
    # 1. Dedicated output file (for scripts that don't log to logs/)
    output_file = OUTPUT_FILE_MAP.get(script_name)
    if output_file and os.path.exists(output_file):
        mtime = datetime.fromtimestamp(os.path.getmtime(output_file), tz=timezone.utc)
        age = (now() - mtime).total_seconds()
        return {'ran': age <= max_age, 'age_seconds': age, 'source': output_file}

    # 2. Log file in logs/ named after the script (with mapping override)
    log_base = os.path.splitext(os.path.basename(script_name))[0]
    log_base = LOG_NAME_MAP.get(log_base, log_base)
    log_path = f'{BOT_DIR}/logs/{log_base}.log'
    if os.path.exists(log_path):
        mtime = datetime.fromtimestamp(os.path.getmtime(log_path), tz=timezone.utc)
        age = (now() - mtime).total_seconds()
        return {'ran': age <= max_age, 'age_seconds': age, 'source': f'logs/{log_base}.log'}

    # 3. Try to find last run via syslog for the script name
    try:
        result = subprocess.run(
            ['grep', '-E', rf'{re.escape(script_name)}', '/var/log/syslog'],
            capture_output=True, text=True
        )
        if result.returncode == 0 and result.stdout:
            syslog_mtime = datetime.fromtimestamp(os.path.getmtime('/var/log/syslog'), tz=timezone.utc)
            age = (now() - syslog_mtime).total_seconds()
            return {'ran': age <= max_age, 'age_seconds': age, 'source': 'syslog'}
    except Exception:
        pass

    # 4. Process currently running
    pid = find_process_by_script(script_name)
    if pid:
        return {'ran': True, 'age_seconds': 0, 'source': f'process PID {pid}'}

    return {'ran': False, 'age_seconds': None, 'source': 'not found'}


def check_pipeline():
    """Check cron-based pipeline jobs."""
    status = {}
    healthy = True
    for script, info in CRON_JOBS.items():
        max_age = info['max_age']
        # Jobs marked market_hours_only are not expected to run when US market is closed.
        if info.get('market_hours_only') and not check_market_hours():
            run_info = {'ran': True, 'age_seconds': 0, 'source': 'market closed'}
        else:
            run_info = last_cron_run(script, max_age)
        is_ok = run_info['ran']
        age_text = f"{run_info['age_seconds'] / 60:.0f} min ago" if run_info['age_seconds'] is not None else 'never'
        status[script] = {
            'ok': is_ok,
            'name': info['name'],
            'critical': info['critical'],
            'source': run_info['source'],
            'age': age_text,
        }
        if not is_ok and info['critical']:
            healthy = False
    return status, healthy


def check_optional_daemons():
    """Check legacy optional daemons without affecting overall status."""
    status = {}
    for script, info in OPTIONAL_DAEMONS.items():
        pid = find_process_by_script(script)
        status[script] = {
            'ok': pid is not None,
            'pid': pid,
            'name': info['name'],
            'critical': info['critical'],
        }
    return status


def check_data_freshness():
    """Check if key data files are fresh, accounting for market hours."""
    issues = []

    files_to_check = {
        'portfolio_data.json': 600,        # 10 minutes
        'market_indices.json': 3900,         # 65 minutes
        'watchlist_changes.json': 900,       # 15 minutes
    }

    for filename, max_age in files_to_check.items():
        filepath = f'{WEB_DIR}/{filename}'
        if os.path.exists(filepath):
            mtime = datetime.fromtimestamp(os.path.getmtime(filepath), tz=timezone.utc)
            age_seconds = (now() - mtime).total_seconds()
            if age_seconds > max_age:
                issues.append(f"{filename} is stale ({age_seconds / 60:.0f} min old)")
        else:
            issues.append(f"{filename} is missing")

    # sleeve_state.json lives in dm_paper/ now, not web root
    sleeve_path = f'{BOT_DIR}/dm_paper/sleeve_state.json'
    if os.path.exists(sleeve_path):
        mtime = datetime.fromtimestamp(os.path.getmtime(sleeve_path), tz=timezone.utc)
        age_seconds = (now() - mtime).total_seconds()
        if age_seconds > 3900:
            issues.append(f"dm_paper/sleeve_state.json is stale ({age_seconds / 60:.0f} min old)")
    else:
        issues.append("dm_paper/sleeve_state.json is missing")

    return issues


def check_market_hours():
    """Return True if US equity market should be open now (Mon-Fri 09:30-16:00 ET)."""
    # Approximate: ET = UTC-5 (ignoring DST for simplicity)
    et = now() - timedelta(hours=5)
    if et.weekday() >= 5:
        return False
    market_open = et.replace(hour=9, minute=30, second=0, microsecond=0)
    market_close = et.replace(hour=16, minute=0, second=0, microsecond=0)
    return market_open <= et <= market_close


def check_market_status():
    """Read market_status.json and confirm it is fresh enough."""
    if not os.path.exists(MARKET_STATUS_FILE):
        return "Market status: market_status.json missing"
    try:
        with open(MARKET_STATUS_FILE, 'r') as f:
            data = json.load(f)
        ts = parse_iso(data.get('timestamp', ''))
        if ts is None:
            return "Market status: missing timestamp"
        age = (now() - ts).total_seconds()
        # During market hours we want updates every minute; otherwise tolerate longer
        max_age = 300 if check_market_hours() else 28800  # 5 min vs 8h
        if age > max_age:
            return f"Market status: stale ({age / 60:.0f} min old)"
    except Exception as e:
        return f"Market status: error reading file ({e})"
    return None


def check_alpaca():
    """Check Alpaca API config."""
    if not os.path.exists(ALPACA_CONFIG):
        return "Alpaca config missing"
    try:
        with open(ALPACA_CONFIG, 'r') as f:
            config = json.load(f)
        if not config.get('api_key') or not (config.get('secret_key') or config.get('api_secret')):
            return "Alpaca credentials incomplete"
    except Exception as e:
        return f"Alpaca config error: {e}"
    return None


def check_disk_space():
    try:
        result = subprocess.run(['df', '-h', '/'], capture_output=True, text=True)
        lines = result.stdout.strip().split('\n')
        if len(lines) > 1:
            parts = lines[1].split()
            percent_used = int(parts[4].replace('%', ''))
            if percent_used > 90:
                return f"CRITICAL: Disk {percent_used}% full"
            elif percent_used > 80:
                return f"WARNING: Disk {percent_used}% full"
    except Exception:
        pass
    return None


def check_watchlist_rotation():
    rotation_file = f'{WEB_DIR}/watchlist_changes.json'
    if not os.path.exists(rotation_file):
        return "Watchlist rotation: file missing"
    try:
        with open(rotation_file, 'r') as f:
            data = json.load(f)
        timestamp = data.get('timestamp', '')
        rotation_time = parse_iso(timestamp)
        if rotation_time is None:
            return "Watchlist rotation: invalid timestamp"
        # Ensure naive-aware comparison by forcing both to UTC
        if rotation_time.tzinfo is None:
            rotation_time = rotation_time.replace(tzinfo=timezone.utc)
        age_minutes = (now() - rotation_time).total_seconds() / 60
        if age_minutes > 15:
            return f"Watchlist rotation: stale ({age_minutes:.0f} min old)"
        symbols = data.get('new_watchlist', [])
        if len(symbols) < 5:
            return f"Watchlist rotation: only {len(symbols)} symbols (should be 8-20)"
    except Exception as e:
        return f"Watchlist rotation error: {e}"
    return None


def check_sleeve_state():
    """Check the live sleeve state from Alpaca sync."""
    if not os.path.exists(SLEEVE_STATE_FILE):
        return "Sleeve state: dm_paper/sleeve_state.json missing"
    try:
        with open(SLEEVE_STATE_FILE, 'r') as f:
            state = json.load(f)
        if state.get('era_baseline') != 100000.0:
            return f"Sleeve state: era_baseline is {state.get('era_baseline')} (expected 100000)"
        if state.get('era_start') != '2026-12-06':
            return f"Sleeve state: era_start is {state.get('era_start')} (expected 2026-12-06)"
    except Exception as e:
        return f"Sleeve state: error ({e})"
    return None


def check_portfolio_history():
    """
    Check portfolio history file exists and is consistent with reset.
    Only 1 unique day is expected immediately after reset; report info,
    not degraded, if that's the only issue.
    """
    history_file = f'{WEB_DIR}/portfolio_history.json'
    if not os.path.exists(history_file):
        return f"Portfolio history: {history_file} missing", True
    try:
        with open(history_file, 'r') as f:
            data = json.load(f)
        checks = data.get('checks', [])
        days = sorted(set(c['timestamp'][:10] for c in checks if len(c.get('timestamp', '')) >= 10))
        if len(days) < 7:
            return f"Portfolio history: only {len(days)} unique days (expected <7 after Dec 6 reset)", False
    except Exception as e:
        return f"Portfolio history: error reading file ({e})", True
    return None, False


def check_sentiment_freshness():
    """
    Check watchlist popup sentiment files. Missing sentiment is expected after
    a reset/weekend; report as info only.
    """
    sentiment_dir = f'{WEB_DIR}/sentiment'
    if not os.path.exists(sentiment_dir):
        return ["News sentiment: sentiment directory missing"]

    expected_tickers = [
        'COIN', 'NET', 'PATH', 'SHOP', 'SQ', 'NIO', 'GM', 'ORCL',
        'AAPL', 'TSLA', 'NVDA', 'META', 'GOOGL', 'TWLO', 'ASAN',
    ]
    max_age_seconds = 7200
    issues = []
    for ticker in expected_tickers:
        filepath = f'{sentiment_dir}/{ticker}.json'
        if not os.path.exists(filepath):
            issues.append(f"News sentiment: missing {ticker}.json")
            continue
        try:
            with open(filepath, 'r') as f:
                payload = json.load(f)
            ts_str = payload.get('updated_at') or payload.get('timestamp')
            updated = parse_iso(ts_str) if ts_str else None
            if updated:
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=timezone.utc)
                age_seconds = (now() - updated).total_seconds()
            else:
                age_seconds = (now() - datetime.fromtimestamp(os.path.getmtime(filepath), tz=timezone.utc)).total_seconds()
            if age_seconds > max_age_seconds:
                issues.append(f"News sentiment: {ticker}.json is stale ({age_seconds / 3600:.1f}h old)")
        except Exception:
            issues.append(f"News sentiment: {ticker}.json unreadable")
    return issues


def check_credit_feed():
    """Guard against silent FRED feed failure (2026-12-09 incident).

    The regime engine and FGI credit legs prefer FRED HY OAS; on FRED failure they
    fall back to HYG/LQD or HYG/IEF ETF proxies. The proxy path is survivable (scores
    are normalized to the same band) but must never go unnoticed. Also flags VIX term
    structure going dark (FRED VXVCLS) since the crash override depends on it.

    Returns (issues, info): issues degrade health status; info is advisory only.
    """
    issues, info = [], []
    path = f'{BOT_DIR}/dm_paper/market_regime.json'
    try:
        with open(path) as f:
            d = json.load(f)
    except Exception as e:
        return [f"market_regime.json unreadable: {e}"], info

    ts = d.get('timestamp')
    if ts:
        try:
            age_h = (now() - datetime.fromisoformat(ts.replace('Z', '+00:00'))).total_seconds() / 3600
            if age_h > 26:
                info.append(f"market_regime.json is {age_h:.0f}h old (analyzer may not be running)")
        except Exception:
            pass

    vc = d.get('regime_engine', {}).get('components', {}).get('vol_credit', {})
    cred = vc.get('credit', {})
    src = cred.get('source') or 'unknown'
    if src != 'fred_hy_oas':
        issues.append(
            f"Regime credit leg NOT on FRED HY OAS (source={src}) - "
            f"check FRED_API_KEY availability in the analyzer cron env / FRED feed health"
        )
    else:
        oas_date = cred.get('date')
        if oas_date:
            try:
                age_d = (now().date() - datetime.fromisoformat(oas_date).date()).days
                if age_d > 5:
                    info.append(f"FRED HY OAS observation is {age_d}d old ({oas_date}) - FRED lagging")
            except Exception:
                pass

    fgi_src = d.get('components', {}).get('credit', {}).get('source') or 'unknown'
    if not fgi_src.startswith('fred'):
        issues.append(f"FGI credit leg on proxy/fallback (source={fgi_src})")

    if vc.get('vix_term_source') == 'unavailable':
        info.append("VIX term structure unavailable (FRED VIXCLS/VXVCLS) - crash override guard degraded")

    return issues, info


def check_crowd_sentiment():
    if not os.path.exists(CROWD_SENTIMENT_FILE):
        return "Crowd sentiment: crowd_sentiment.json missing"
    try:
        mtime = datetime.fromtimestamp(os.path.getmtime(CROWD_SENTIMENT_FILE), tz=timezone.utc)
        age = (now() - mtime).total_seconds()
        if age > CROWD_SENTIMENT_MAX_AGE:
            return f"Crowd sentiment: stale ({age / 3600:.1f}h old)"
    except Exception as e:
        return f"Crowd sentiment: error ({e})"
    return None


def generate_report():
    report = {
        'timestamp': now().isoformat(),
        'status': 'HEALTHY',
        'issues': [],
        'info': [],
        'processes': {},
        'optional_daemons': {},
    }

    # 1. Pipeline / cron jobs
    pipeline_status, pipeline_healthy = check_pipeline()
    report['processes'] = pipeline_status
    if not pipeline_healthy:
        report['status'] = 'DEGRADED'
        for script, info in pipeline_status.items():
            if not info['ok'] and info['critical']:
                report['issues'].append(f"CRITICAL: {info['name']} not run recently ({info['age']}, source: {info['source']})")

    # 2. Optional legacy daemons (informational)
    report['optional_daemons'] = check_optional_daemons()

    # 3. Data freshness
    stale_files = check_data_freshness()
    if stale_files:
        report['status'] = 'DEGRADED'
        report['issues'].extend(stale_files)

    # 4. Market status
    market_issue = check_market_status()
    if market_issue:
        report['status'] = 'DEGRADED'
        report['issues'].append(market_issue)

    # 5. Alpaca
    alpaca_issue = check_alpaca()
    if alpaca_issue:
        report['status'] = 'DEGRADED'
        report['issues'].append(alpaca_issue)

    # 6. Watchlist rotation
    rotation_issue = check_watchlist_rotation()
    if rotation_issue:
        report['status'] = 'DEGRADED'
        report['issues'].append(rotation_issue)

    # 7. Sleeve state
    sleeve_issue = check_sleeve_state()
    if sleeve_issue:
        report['status'] = 'DEGRADED'
        report['issues'].append(sleeve_issue)

    # 8. Portfolio history (info only when <7 days after reset)
    history_issue, history_is_error = check_portfolio_history()
    if history_issue:
        if history_is_error:
            report['status'] = 'DEGRADED'
            report['issues'].append(history_issue)
        else:
            report['info'].append(history_issue)

    # 9. Sentiment (info only)
    sentiment_issues = check_sentiment_freshness()
    if sentiment_issues:
        report['info'].extend(sentiment_issues)

    # 10. Crowd sentiment (info only)
    crowd_issue = check_crowd_sentiment()
    if crowd_issue:
        report['info'].append(crowd_issue)

    # 10b. FRED credit/vol feed guard (credit source flip = real issue, term = info)
    credit_issues, credit_info = check_credit_feed()
    if credit_issues:
        report['status'] = 'DEGRADED'
        report['issues'].extend(credit_issues)
    if credit_info:
        report['info'].extend(credit_info)

    # 11. Disk
    disk_issue = check_disk_space()
    if disk_issue:
        report['status'] = 'CRITICAL' if 'CRITICAL' in disk_issue else 'DEGRADED'
        report['issues'].append(disk_issue)

    return report


def save_health_status(report):
    health_file = f'{WEB_DIR}/health_status.json'
    with open(health_file, 'w') as f:
        json.dump(report, f, indent=2)


if __name__ == '__main__':
    report = generate_report()
    save_health_status(report)

    print("=== STONK.AI Health Check ===")
    print(f"Status: {report['status']}")
    print(f"Time: {report['timestamp']}")
    print()

    print("Pipeline Jobs:")
    for script, info in report['processes'].items():
        icon = "✅" if info['ok'] else "❌"
        crit = " (critical)" if info['critical'] else ""
        print(f"  {icon} {info['name']}{crit}: {info['age']} [{info['source']}]")

    if report['optional_daemons']:
        print("\nOptional Daemons:")
        for script, info in report['optional_daemons'].items():
            icon = "✅" if info['ok'] else "❌"
            pid = info['pid'] or 'NOT RUNNING'
            print(f"  {icon} {info['name']}: PID {pid}")

    if report['issues']:
        print("\nIssues:")
        for issue in report['issues']:
            print(f"  ⚠️  {issue}")

    if report['info']:
        print("\nInfo:")
        for info in report['info']:
            print(f"  ℹ️  {info}")

    if not report['issues'] and not report['info']:
        print("\n✅ All systems healthy!")
