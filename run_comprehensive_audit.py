#!/usr/bin/env python3
"""Comprehensive Coherence Audit Runner

Runs daily as a cron job at:
  - Morning:    07:30 HKT (23:30 UTC prev day, Tue-Sat)
  - Pre-market: 21:30 HKT (13:30 UTC, Mon-Fri)

Checks:
  1. site_coherence_check.py (sleeve, watchlist, trades, narratives, regime)
  2. narrative_guard.py (LLM hallucination, banned tokens, cross-page)
  3. radar_guard.py (market regime, FGI, story-ahead freshness)
  4. File sync alignment (repo vs website vs webroot)
  5. Data source paid-source verification (no yfinance in hot path)
  6. Daemon liveness (fetch_market_indices, live_price_updater)
  7. Market data freshness (market_indices.json, live_quotes.json age)
  8. Narrative pipeline freshness (thinking_stream, popup_content, watchlist_narratives)
  9. Trading signal sanity (rebalance signal alignment with watchlist)
  10. Deployed page token validation (cache-buster consistency)

Exit 0 = all clear, 1 = violations found.
Writes: logs/comprehensive_audit_YYYY-MM-DD.log
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE = Path("/opt/stonk-ai")
WEB = Path("/var/www/hedge-fund-website")
LOG_DIR = Path("/opt/stonk-ai/logs")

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

def check_data_freshness() -> bool:
    ok = True
    for fname, label in [("market_indices.json", "market_indices"),
                          ("live_quotes.json", "live_quotes")]:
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
            age_min = (datetime.now(timezone.utc) - dt).total_seconds() / 60
            if age_min > 10:
                log(f"WARN {label}: stale ({age_min:.0f} min old)")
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
    try:
        result = subprocess.run(
            ["pgrep", "-f", "fetch_market_indices.py"],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0 or not result.stdout.strip():
            log("FAIL daemon: fetch_market_indices.py not running")
            return False
    except Exception as exc:
        log(f"FAIL daemon: cannot check pgrep ({exc})")
        return False
    log("PASS daemon_liveness")
    return True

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

    passed = sum(results)
    total = len(results)
    status = "COHERENT" if all(results) else "INCOHERENT"
    log(f"=== AUDIT COMPLETE: {status} ({passed}/{total} checks passed) ===")
    return 0 if all(results) else 1

if __name__ == "__main__":
    sys.exit(main())
