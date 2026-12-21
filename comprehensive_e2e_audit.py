#!/usr/bin/env python3
"""
StonkBOT.AI Comprehensive End-to-End Audit
Verifies system health, strategy alignment, and trading readiness.
Run this before market open or after any deployment.
"""

import json, os,sqlite3, subprocess, sys, time
from datetime import datetime, timezone
from pathlib import Path

BASE = Path("/opt/stonk-ai")
DB = BASE / "stonkbot.db"
RED, GRN, YEL, BLU, RST = "\033[91m", "\033[92m", "\033[93m", "\033[94m", "\033[0m"

def section(title):
    print(f"\n{BLU}{'='*70}{RST}")
    print(f"  {BLU}{title}{RST}")
    print(f"{BLU}{'='*70}{RST}")

def ok(msg): print(f"  {GRN}✓{RST} {msg}")
def warn(msg): print(f"  {YEL}⚠{RST} {msg}")
def fail(msg): print(f"  {RED}✗{RST} {msg}")

def _load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except:
        return None

issues = []
warnings = []

# 1. INFRASTRUCTURE & SYSTEM HEALTH
section("1. INFRASTRUCTURE & SYSTEM HEALTH")

# Database
if not DB.exists():
    fail("stonkbot.db MISSING")
    issues.append("MISSING_DB")
else:
    stat = DB.stat()
    ok(f"Database: {DB.stat().st_size//1024}K")
    import pwd, grp
    try:
        uname = pwd.getpwuid(stat.st_uid).pw_name
        if uname == "stonkai":
            ok(f"Owner: {uname}")
        else:
            warn(f"Owner: {uname} (expected stonkai)")
            warnings.append("DB_OWNER")
    except: pass

# Critical tables
try:
    conn = sqlite3.connect(str(DB))
    cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = {r[0] for r in cur.fetchall()}
    expected = {'signals','watchlist','holdings','portfolio_snapshots','portfolio_history','trading_halt','system_log','heartbeats'}
    if expected.issubset(tables):
        ok(f"All {len(expected)} tables present")
    else:
        fail(f"Missing tables: {expected - tables}")
        issues.append("MISSING_TABLES")
except Exception as e:
    fail(f"DB error: {e}")
    issues.append("DB_ERROR")

# Circuit breaker
try:
    sys.path.insert(0, str(BASE))
    from circuit_breaker import CircuitBreaker
    cb = CircuitBreaker()
    if not cb.is_open():
        ok("Circuit breaker: CLOSED")
    else:
        fail(f"Circuit breaker: OPEN - {cb.status().get('reason')}")
        issues.append("BREAKER_OPEN")
except Exception as e:
    fail(f"Circuit breaker: {e}")
    issues.append("CB_ERROR")

# Systemd timers
for svc in ["stonkbot-healthcheck.timer", "stonkbot-healthcheck.service"]:
    result = subprocess.run(["systemctl", "is-active", svc], capture_output=True, text=True)
    if result.stdout.strip() in ("active", "activating"):
        ok(f"{svc}: active")
    else:
        warn(f"{svc}: {result.stdout.strip()}")
        warnings.append(f"SYSTEMD_{svc}")

# File ownership - critical trading files
for pattern in ["trading_bot.py", "signal_engine.py", "signals.json", "ai_watchlist_live.json", "stonkbot_db.py", "circuit_breaker.py"]:
    f = BASE / pattern
    if f.exists():
        s = f.stat()
        if s.st_uid == 0:
            warn(f"{pattern}: root-owned")
            warnings.append(f"ROOT_{pattern}")
        else:
            ok(f"{pattern}: owned by uid {s.st_uid}")

# 2. DATA FRESHNESS & PIPELINE
section("2. DATA FRESHNESS & PIPELINE")

now = time.time()

# Phase-4 sleeve signals (replaces legacy signals.json screen)
sleeve_signal_path = BASE / "dm_paper" / "sleeve_rebalance_signal.json"
sleeve_watchlist_path = BASE / "dm_paper" / "sleeve_watchlist.json"
sleeve_state_path = BASE / "dm_paper" / "sleeve_state.json"

# Legacy signals.json - still monitored but no longer critical for Phase-4 trading
sig_path = BASE / "signals.json"
if sig_path.exists():
    age = (now - sig_path.stat().st_mtime) / 60
    if age < 1440:
        ok(f"signals.json (legacy): {age:.0f} min old")
    else:
        warn(f"signals.json (legacy): {age:.0f} min old - Phase-4 uses sleeve_rebalance_signal.json")
        warnings.append("STALE_LEGACY_SIGNALS")
else:
    ok("signals.json (legacy): not present - Phase-4 uses sleeve_rebalance_signal.json")

# Sleeve signal freshness (primary trading signal)
if sleeve_signal_path.exists():
    age = (now - sleeve_signal_path.stat().st_mtime) / 60
    if age < 1440:
        ok(f"sleeve_rebalance_signal.json: {age:.0f} min old")
    else:
        warn(f"sleeve_rebalance_signal.json: {age:.0f} min old")
        warnings.append("STALE_SLEEVE_SIGNAL")
else:
    fail("sleeve_rebalance_signal.json missing")
    issues.append("MISSING_SLEEVE_SIGNAL")

# Sleeve watchlist freshness
if sleeve_watchlist_path.exists():
    age = (now - sleeve_watchlist_path.stat().st_mtime) / 60
    if age < 30:
        ok(f"sleeve_watchlist.json: {age:.0f} min old")
    else:
        warn(f"sleeve_watchlist.json: {age:.0f} min old")
        warnings.append("STALE_SLEEVE_WATCHLIST")
else:
    fail("sleeve_watchlist.json missing")
    issues.append("MISSING_SLEEVE_WATCHLIST")

# Watchlist freshness (legacy page feed)
wl_path = Path("/var/www/hedge-fund-website/ai_watchlist_live.json")
if wl_path.exists():
    age = (now - wl_path.stat().st_mtime) / 60
    if age < 30:
        ok(f"ai_watchlist_live.json: {age:.0f} min old")
    else:
        warn(f"ai_watchlist_live.json: {age:.0f} min old")
        warnings.append("STALE_WATCHLIST")

# Portfolio data (web root is source of truth; repo copy is mirror)
pf_path_web = Path("/var/www/hedge-fund-website/portfolio_data.json")
pf_path_repo = BASE / "portfolio_data.json"
for label, pf_path in [("web", pf_path_web), ("repo", pf_path_repo)]:
    if pf_path.exists():
        age = (now - pf_path.stat().st_mtime) / 60
        if age < 20:
            ok(f"portfolio_data.json ({label}): {age:.0f} min old")
        else:
            warn(f"portfolio_data.json ({label}): {age:.0f} min old")
            warnings.append(f"STALE_PF_{label.upper()}")
    else:
        warn(f"portfolio_data.json ({label}): missing")
        warnings.append(f"MISSING_PF_{label.upper()}")

# Market status
ms_path = BASE / "market_status.json"
is_open = False
mode = "unknown"
if ms_path.exists():
    ms = _load_json(ms_path)
    if ms:
        mode = ms.get("mode", "unknown")
        is_open = "open" in mode.lower()
        ok(f"Market status: {mode}")
    else:
        warn("market_status.json unreadable")
else:
    warn("market_status.json missing")

# 3. SIGNAL QUALITY & STRATEGY ALIGNMENT
section("3. SIGNAL QUALITY & STRATEGY ALIGNMENT")

# Phase-4 sleeve signal validation
try:
    with open(sleeve_signal_path) as f:
        ss = json.load(f)
    incoming = set(ss.get("incoming", []))
    outgoing = set(ss.get("outgoing", []))
    target_stock_pct = ss.get("target_stock_pct")
    ok(f"Sleeve signal: {len(incoming)} incoming, {len(outgoing)} outgoing")
    if target_stock_pct is not None:
        ok(f"Sleeve target stock %: {target_stock_pct}")
    if incoming & outgoing:
        fail(f"Overlapping incoming/outgoing tickers: {incoming & outgoing}")
        issues.append("SLEEVE_SIGNAL_OVERLAP")
except Exception as e:
    fail(f"Sleeve signal analysis failed: {e}")
    issues.append("SLEEVE_SIGNAL_PARSE_ERROR")

# Legacy signal quality (informational only)
try:
    if sig_path.exists():
        with open(sig_path) as f:
            sig_data = json.load(f)
        sigs = sig_data.get("signals", [])
        ok(f"Legacy signals: {len(sigs)} (informational)")
except Exception as e:
    warn(f"Legacy signal analysis skipped: {e}")

# 4. WATCHLIST ALIGNMENT (Phase-4 sleeve universe)
section("4. WATCHLIST ↔ SIGNALS ↔ PORTFOLIO ALIGNMENT")

try:
    with open(sleeve_watchlist_path) as f:
        sw = json.load(f)
    raw_wl = sw.get("watchlist", sw) if isinstance(sw, dict) else sw
    if isinstance(raw_wl, dict):
        wl_symbols = set(raw_wl.keys())
    elif isinstance(raw_wl, list):
        wl_symbols = {x.get("symbol", x) if isinstance(x, dict) else x for x in raw_wl}
    else:
        wl_symbols = set()
    
    # All sleeve signal tickers must be in the watchlist universe
    for sym in incoming | outgoing:
        if sym in wl_symbols:
            pass
        else:
            fail(f"{sym}: sleeve signal ticker but NOT in sleeve_watchlist.json")
            issues.append(f"MISSING_SW_{sym}")
    
    # Portfolio alignment (use web root as truth)
    pf = _load_json(pf_path_web)
    if pf:
        positions = {p["symbol"]: p for p in pf.get("positions", [])}
        cash = float(pf.get("account", {}).get("cash", 0))
        pv = float(pf.get("account", {}).get("portfolio_value", 0))
        
        ok(f"Portfolio: ${pv:,.0f} value, ${cash:,.0f} cash ({cash/pv*100:.1f}%)")
        
        # Check held positions match sleeve watchlist (SHY is the defensive gate ETF, exempt)
        for sym in positions:
            if sym in wl_symbols or sym == "SHY":
                pass
            else:
                warn(f"{sym}: held but NOT in sleeve_watchlist.json")
                warnings.append(f"HELD_NOT_SW_{sym}")
    else:
        warn("portfolio_data.json (web) unreadable")
except Exception as e:
    fail(f"Watchlist/portfolio alignment failed: {e}")
    issues.append("ALIGN_ERROR")

# 5. EXECUTION SAFETY
section("5. EXECUTION SAFETY")

tb_text = (BASE / "trading_bot.py").read_text()

# Flash crash guard
guards = [
    ("Ask + 0.5% cap", "cap_limit = round(fresh_ask * 1.005"),
    ("Flash crash abort", "marketable_limit > mid * 1.02"),
    ("No market fallback", "submit_market_order" not in tb_text.split("# Not filled")[1].split("def ")[0] if "# Not filled" in tb_text else True),
    ("Abort logging", "EXECUTION ABORT"),
]
for name, check in guards:
    if isinstance(check, str):
        present = check in tb_text
    else:
        present = check
    if present:
        ok(f"{name}: present")
    else:
        fail(f"{name}: MISSING")
        issues.append(f"MISSING_{name.replace(' ', '_')}")

# Opening bell guard
if "OPENING BELL" in tb_text and "9 <= et_now.hour < 10" in tb_text:
    ok("Opening bell guard: present")
else:
    fail("Opening bell guard: missing")
    issues.append("MISSING_OPENING_BELL")

# Tiered execution
if "_submit_tiered_single" in tb_text:
    ok("Tiered execution: present")
else:
    fail("Tiered execution: missing")
    issues.append("MISSING_TIERED")

# 6. LLM PIPELINE & REPORTING
section("6. LLM PIPELINE & REPORTING")

llm_files = {
    "Holdings/popup narratives": "/var/www/hedge-fund-website/popup_content.json",
    "Watchlist narratives": "/var/www/hedge-fund-website/watchlist_narratives.json",
    "Bot day note": "/var/www/hedge-fund-website/thinking_stream.json",
}
for name, path in llm_files.items():
    p = Path(path)
    if p.exists():
        age = (now - p.stat().st_mtime) / 60
        if age < 480:  # narrative pipeline runs at 06:15 and 23:00 HKT
            ok(f"{name}: {age:.0f} min old")
        else:
            warn(f"{name}: {age:.0f} min old")
            warnings.append(f"STALE_LLM_{name.replace(' ', '_')}")
    else:
        warn(f"{name}: file missing")
        warnings.append(f"MISSING_LLM_{name.replace(' ', '_')}")

# 7. RISK ENGINE
section("7. RISK ENGINE")

try:
    from risk_engine import RiskEngine, RiskConfig
    rc = RiskConfig()
    ok(f"Max position: {rc.max_single_position_pct*100:.0f}%")
    ok(f"Sector limit: {rc.max_sector_pct*100:.0f}%")
    ok(f"High-beta cap: {rc.high_beta_basket_pct*100:.0f}%")
    ok(f"Min cash: ${rc.min_cash:,.0f}")
except Exception as e:
    warn(f"Risk engine check failed: {e}")

# 8. END-TO-END DATA FLOW (Phase-4 sleeve)
section("8. END-TO-END DATA FLOW")

flow_checks = [
    ("Alpaca → sync_bot_state.py", pf_path_web.exists()),
    ("sync_bot_state → portfolio_data.json (web)", pf_path_web.exists()),
    ("sync_bot_state → portfolio_data.json (repo mirror)", pf_path_repo.exists()),
    ("dm_tracker → sleeve_rebalance_signal.json", sleeve_signal_path.exists()),
    ("dm_tracker → sleeve_watchlist.json", sleeve_watchlist_path.exists()),
    ("dm_tracker → sleeve_state.json", sleeve_state_path.exists()),
    ("narrative pipeline → thinking_stream.json", Path("/var/www/hedge-fund-website/thinking_stream.json").exists()),
    ("narrative pipeline → watchlist_narratives.json", Path("/var/www/hedge-fund-website/watchlist_narratives.json").exists()),
    ("market_analyzer → market_regime.json", Path(BASE / "dm_paper" / "market_regime.json").exists()),
    ("market_regime.json → website", Path("/var/www/hedge-fund-website/dm_paper/market_regime.json").exists()),
]
for name, check in flow_checks:
    if check:
        ok(f"{name}: ✓")
    else:
        fail(f"{name}: ✗ BROKEN")
        issues.append(f"FLOW_{name.replace(' ', '_').replace('→', '_')}")

# 9. FINAL SUMMARY
section("9. AUDIT SUMMARY")

print(f"\n  {GRN}Time:{RST} {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}")
try:
    sig_data_summary = _load_json(sig_path) if sig_path.exists() else {}
    sigs_summary = sig_data_summary.get("signals", [])
    entry_eligible_summary = [s for s in sigs_summary if s.get("entry_eligible")]
    print(f"  {GRN}Database:{RST} {DB.stat().st_size//1024}K, {len(sigs_summary)} signals, {len(entry_eligible_summary)} entry-eligible")
except Exception:
    print(f"  {GRN}Database:{RST} {DB.stat().st_size//1024}K")
print(f"  {GRN}Market:{RST} {'OPEN' if is_open else 'CLOSED'} ({mode})")
print(f"  {GRN}Circuit Breaker:{RST} {'OPEN' if cb.is_open() else 'CLOSED'}")

print(f"\n  {GRN}Issues:{RST} {len(issues)}")
for i in issues:
    print(f"    {RED}- {i}{RST}")

print(f"\n  {YEL}Warnings:{RST} {len(warnings)}")
for w in warnings:
    print(f"    {YEL}- {w}{RST}")

if not issues and not warnings:
    print(f"\n  {GRN}{'✓ ALL SYSTEMS GO - READY FOR TRADING'}{RST}")
    sys.exit(0)
elif not issues:
    print(f"\n  {YEL}{'⚠ MINOR WARNINGS - SAFE TO TRADE'}{RST}")
    sys.exit(0)
else:
    print(f"\n  {RED}{'✗ CRITICAL ISSUES - DO NOT TRADE'}{RST}")
    sys.exit(1)
