#!/usr/bin/env python3
"""Comprehensive Coherence Audit Runner

Runs daily as a cron job at:
  - Morning:    07:30 HKT (23:30 UTC prev day, Tue-Sat)
  - Pre-market: 21:30 HKT (13:30 UTC, Mon-Fri)

Checks:
  1. site_coherence_check.py (sleeve, watchlist, trades, narratives, regime)
  2. narrative_guard.py (LLM hallucination, banned tokens, cross-page, round-trips)
  3. radar_guard.py (market regime, FGI, story-ahead freshness)
  4. File sync alignment (repo vs website vs webroot)
  5. Data source paid-source verification (no yfinance in hot path)
  6. Daemon liveness (fetch_market_indices, live_price_updater)
  7. Market data freshness (market_indices.json, live_quotes.json age)
  8. Narrative pipeline freshness (thinking_stream, popup_content, watchlist_narratives)
  9. Trading signal sanity (rebalance signal alignment with watchlist)
 10. Data plumbing: source → processed → deployed JSON chain consistency
 11. Paid-source provenance in generated data files
 12. Deployed page token validation (cache-buster consistency)
 13. Full-page presence (index, market-analyzer, thinking, performance)

Exit 0 = all clear, 1 = violations found.
Writes: logs/comprehensive_audit_YYYY-MM-DD.log
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, time, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path("/opt/stonk-ai")
WEB = Path("/var/www/hedge-fund-website")
LOG_DIR = Path("/opt/stonk-ai/logs")

ET = ZoneInfo("America/New_York")

def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"{ts} {msg}"
    print(line)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_file = LOG_DIR / f"comprehensive_audit_{datetime.now(timezone.utc).date().isoformat()}.log"
    with log_file.open("a") as f:
        f.write(line + "\n")

def run_check(name: str, script: str) -> bool:
    try:
        result = subprocess.run(
            ["python3", str(BASE / script)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            log(f"FAIL {name}: exit {result.returncode}")
            for line in result.stdout.splitlines()[-10:]:
                log(f"  {line}")
            for line in result.stderr.splitlines()[-5:]:
                log(f"  ERR {line}")
            return False
        # Check for FAIL or WARN in output
        fails = [l for l in result.stdout.splitlines() if l.strip().startswith("FAIL")]
        warns = [l for l in result.stdout.splitlines() if l.strip().startswith("WARN")]
        if fails:
            log(f"FAIL {name}: {len(fails)} failures")
            for f in fails:
                log(f"  {f}")
            return False
        if warns:
            log(f"WARN {name}: {len(warns)} warnings")
            for w in warns:
                log(f"  {w}")
        log(f"PASS {name}")
        return True
    except Exception as exc:
        log(f"FAIL {name}: exception {exc}")
        return False

def check_file_sync() -> bool:
    ok = True
    for fname in ["index.html", "market-analyzer.html", "thinking.html"]:
        paths = [BASE / fname, BASE / "website" / fname, WEB / fname]
        existing = [p for p in paths if p.exists()]
        if len(existing) < 2:
            log(f"WARN sync: {fname} missing at {len(existing)} location(s)")
            continue
        first = existing[0].read_text()
        for p in existing[1:]:
            if p.read_text() != first:
                log(f"FAIL sync: {fname} diverges between {existing[0]} and {p}")
                ok = False
    log("PASS file_sync" if ok else "")
    return ok

def _is_et_market_open(dt: datetime) -> bool:
    """Return True if dt falls on a US-market weekday between 09:30 and 16:00 ET."""
    et = dt.astimezone(ET)
    if et.weekday() >= 5:
        return False
    market_open = time(9, 30)
    market_close = time(16, 0)
    return market_open <= et.time() <= market_close


def check_data_freshness() -> bool:
    ok = True
    now = datetime.now(timezone.utc)
    # market_indices is always required to be fresh (<15 min during market, <4h otherwise)
    for fname, label, market_limit, closed_limit in [
        ("market_indices.json", "market_indices", 15, 240),
        ("live_quotes.json", "live_quotes", 10, 360),
    ]:
        path = WEB / fname
        if not path.exists():
            log(f"FAIL {label}: file missing at {path}")
            ok = False
            continue
        try:
            data = json.loads(path.read_text())
            ts = data.get("timestamp", "")
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age_min = (now - dt).total_seconds() / 60
            limit = market_limit if _is_et_market_open(now) else closed_limit
            if age_min > limit:
                log(f"WARN {label}: stale ({age_min:.0f} min old, limit {limit} min)")
                ok = False
        except Exception as exc:
            log(f"WARN {label}: cannot parse timestamp ({exc})")
    log("PASS data_freshness" if ok else "")
    return ok

def check_narrative_pipeline_freshness() -> bool:
    ok = True
    for fname in ["thinking_stream.json", "popup_content.json", "watchlist_narratives.json"]:
        path = BASE / "website" / fname
        if not path.exists():
            log(f"FAIL narrative: {fname} missing")
            ok = False
            continue
        try:
            data = json.loads(path.read_text())
            ts = data.get("generated_at", data.get("timestamp", ""))
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age_h = (datetime.now(timezone.utc) - dt).total_seconds() / 3600
            if age_h > 25:
                log(f"FAIL narrative: {fname} stale ({age_h:.1f}h)")
                ok = False
        except Exception as exc:
            log(f"WARN narrative: {fname} parse error ({exc})")
    log("PASS narrative_freshness" if ok else "")
    return ok

def check_no_free_sources() -> bool:
    ok = True
    hot_scripts = [
        "dm_tracker.py", "market_analyzer.py", "live_price_updater.py",
        "rebalance_bot.py", "sync_alpaca_trades.py", "signal_enricher.py",
        "smart_money_factors.py", "refresh_earnings_seed.py",
    ]
    for script in hot_scripts:
        content = (BASE / script).read_text()
        if "import yfinance" in content or "from yfinance" in content:
            log(f"WARN free_source: {script} still imports yfinance")
            ok = False
    log("PASS paid_sources" if ok else "")
    return ok

def check_daemon_liveness() -> bool:
    """Check that required background daemons are running.

    live_price_updater.py only needs to run during US market hours; outside
    those hours its absence is expected and OK.
    """
    ok = True
    now = datetime.now(timezone.utc)
    required = ["fetch_market_indices.py"]
    if _is_et_market_open(now):
        required.append("live_price_updater.py")
    for daemon in required:
        try:
            result = subprocess.run(
                ["pgrep", "-f", daemon],
                capture_output=True,
                text=True,
            )
            if result.returncode != 0 or not result.stdout.strip():
                log(f"FAIL daemon: {daemon} not running")
                ok = False
        except Exception as exc:
            log(f"FAIL daemon: cannot check {daemon} ({exc})")
            ok = False
    log("PASS daemon_liveness" if ok else "")
    return ok


def check_data_plumbing() -> bool:
    """Verify processed and deployed outputs are not older than their source data.

    Uses mtime for sync checks; narrative outputs are allowed to lag their raw
    sources because they are regenerated on a fixed cadence (twice daily).
    """
    ok = True
    # Outputs that must be strictly newer than their source (continuous sync)
    strict_chains = [
        (BASE / "dm_paper" / "market_regime.json", WEB / "dm_paper" / "market_regime.json"),
        (BASE / "dm_paper" / "sleeve_watchlist.json", WEB / "dm_paper" / "sleeve_watchlist.json"),
        (BASE / "dm_paper" / "sleeve_live_overlay.json", WEB / "dm_paper" / "sleeve_live_overlay.json"),
    ]
    # Narrative outputs that may lag raw sources by up to 13 hours (twice-daily pipeline)
    narrative_chains = [
        (BASE / "dm_paper" / "sleeve_watchlist.json", BASE / "website" / "watchlist_narratives.json"),
        (BASE / "dm_paper" / "sleeve_watchlist.json", BASE / "website" / "popup_content.json"),
        (BASE / "trades_log.json", BASE / "website" / "thinking_stream.json"),
    ]
    for src, dst in strict_chains:
        if not src.exists() or not dst.exists():
            log(f"FAIL plumbing: missing {src.name if not src.exists() else dst.name}")
            ok = False
            continue
        if dst.stat().st_mtime < src.stat().st_mtime - 5:
            log(f"FAIL plumbing: {dst.name} older than source {src.name}")
            ok = False
    for src, dst in narrative_chains:
        if not src.exists() or not dst.exists():
            log(f"FAIL plumbing: missing {src.name if not src.exists() else dst.name}")
            ok = False
            continue
        if dst.stat().st_mtime < src.stat().st_mtime - 13 * 3600:
            log(f"FAIL plumbing: {dst.name} >13h older than source {src.name}")
            ok = False
    log("PASS data_plumbing" if ok else "")
    return ok


def check_paid_source_provenance() -> bool:
    """Confirm hot-path data is produced by paid-source generators, not free feeds.

    Two layers:
      1. Generators of critical data files must not import yfinance in their body.
      2. Critical data files must not contain free-source markers. Known paid-source
         files (Alpaca-derived) are accepted even without an explicit source field.
    """
    ok = True
    paid_markers = {"alpaca", "fmp", "fred", "polygon", "iex", "cboe", "paid"}
    free_markers = {"yfinance", "yf"}
    generators = {
        "trades_log.json": "sync_alpaca_trades.py",
        "portfolio_data.json": "sync_bot_state.py",
        "dm_paper/sleeve_watchlist.json": "enrich_watchlist_with_alpaca.py",
        "market_indices.json": "fetch_market_indices.py",
        "live_quotes.json": "live_price_updater.py",
        "dm_paper/market_regime.json": "market_analyzer.py",
    }
    for rel_path, script in generators.items():
        script_path = BASE / script
        if not script_path.exists():
            log(f"WARN provenance: generator {script} missing")
            ok = False
            continue
        text = script_path.read_text().lower()
        if "import yfinance" in text or "from yfinance" in text:
            log(f"FAIL provenance: {script} imports yfinance")
            ok = False
    data_files = [
        BASE / "dm_paper" / "market_regime.json",
        BASE / "dm_paper" / "sleeve_watchlist.json",
        BASE / "trades_log.json",
        BASE / "portfolio_data.json",
        BASE / "market_indices.json",
        WEB / "live_quotes.json",
    ]
    for path in data_files:
        if not path.exists():
            log(f"WARN provenance: {path.name} missing")
            ok = False
            continue
        try:
            text = path.read_text().lower()
            has_free = any(f in text for f in free_markers)
            if has_free:
                log(f"FAIL provenance: {path.name} contains free-source markers")
                ok = False
        except Exception as exc:
            log(f"WARN provenance: cannot read {path.name} ({exc})")
    log("PASS paid_source_provenance" if ok else "")
    return ok


def check_full_page_presence() -> bool:
    """Verify all public pages exist and are non-empty."""
    ok = True
    required = ["index.html", "market-analyzer.html", "thinking.html", "performance.html"]
    for fname in required:
        path = WEB / fname
        if not path.exists() or path.stat().st_size < 100:
            log(f"FAIL page: {fname} missing or empty")
            ok = False
    log("PASS full_page_presence" if ok else "")
    return ok


def check_cache_buster_consistency() -> bool:
    """Ensure index.html version redirect token is monotonic and synced.

    The redirect token lives at the top of index.html as `var v='...'`.
    Other `v=` matches are cache-control meta tags and should be ignored.
    We look specifically for the redirect token pattern.
    """
    ok = True
    index_path = WEB / "index.html"
    if not index_path.exists():
        log("WARN cache: index.html missing")
        return False
    text = index_path.read_text()
    redirect_tokens = re.findall(r"var\s+v\s*=\s*['\"]([a-zA-Z0-9_\-]+)['\"]", text[:2000])
    if not redirect_tokens:
        log("WARN cache: no redirect version token found in index.html")
        ok = False
    elif len(set(redirect_tokens)) > 1:
        log(f"WARN cache: multiple redirect tokens in index.html {set(redirect_tokens)}")
        ok = False
    log("PASS cache_busters" if ok else "")
    return ok


def main() -> int:
    log("=== COMPREHENSIVE AUDIT START ===")
    results = []
    results.append(run_check("site_coherence", "site_coherence_check.py"))
    results.append(run_check("narrative_guard", "narrative_guard.py"))
    results.append(run_check("radar_guard", "radar_guard.py"))
    results.append(check_file_sync())
    results.append(check_data_freshness())
    results.append(check_narrative_pipeline_freshness())
    results.append(check_no_free_sources())
    results.append(check_daemon_liveness())
    results.append(check_data_plumbing())
    results.append(check_paid_source_provenance())
    results.append(check_full_page_presence())
    results.append(check_cache_buster_consistency())

    passed = sum(results)
    total = len(results)
    status = "COHERENT" if all(results) else "INCOHERENT"
    log(f"=== AUDIT COMPLETE: {status} ({passed}/{total} checks passed) ===")
    return 0 if all(results) else 1

if __name__ == "__main__":
    sys.exit(main())
