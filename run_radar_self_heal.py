#!/usr/bin/env python3
"""
Radar audit + self-healing runner.

Runs the three Market Radar quality guards (radar_guard, narrative_guard,
site_coherence_check) on a schedule and tries to heal predictable failures:

  - stale market_regime.json  -> rerun market_analyzer.py
  - sleeve signal misalignment -> rerun dm_paper/dm_tracker.py
  - stale/drifted narratives   -> rerun run_narrative_pipeline.py
  - stale web mirror           -> rerun sync_market_analyzer.sh

It NEVER executes live trades. It logs every decision and exits non-zero only
if a problem could not be auto-healed.
"""
import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Tuple

BASE = Path("/opt/stonk-ai")
DATA = BASE / "dm_paper"
ENV_FILE = BASE / ".env"


def _load_dotenv(path: Path = ENV_FILE) -> None:
    """Read env file so downstream guards/analyzers get API keys even if cron does not export them."""
    try:
        if not path.exists():
            return
        needed = {"FRED_API_KEY", "ALPACA_API_KEY", "ALPACA_SECRET_KEY",
                  "STONKBOT_LLM_BASE", "STONKBOT_LLM_MODEL", "STONKBOT_LLM_KEY_FILE"}
        missing = {k for k in needed if not os.getenv(k)}
        if not missing:
            return
        content = path.read_text(encoding="utf-8")
        for line in content.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            if key in missing and val:
                os.environ[key] = val.strip()
    except Exception:
        pass


_load_dotenv()
LOG = BASE / "logs"
STATE_FILE = LOG / "radar_self_heal_state.json"
STATUS_FILE = LOG / "radar_self_heal_latest.json"
DATED_FILE = LOG / "radar_self_heal_{date}.json"

MARKET_REGIME = DATA / "market_regime.json"
SLEEVE_SIGNAL = DATA / "sleeve_rebalance_signal.json"
WEB_DIR = Path("/var/www/hedge-fund-website/dm_paper")

# Tunables
STALE_MARKET_SECONDS = 4 * 3600
NARRATIVE_STALE_SECONDS = 3600
HEAL_COOLDOWN_SECONDS = 3600
MAX_HEAL_ATTEMPTS = 2


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _is_trading_day() -> bool:
    """Return True if today is a weekday. Does not model exchange holidays."""
    return datetime.now(timezone.utc).weekday() < 5


def file_age_seconds(path: Path) -> float:
    if not path.exists():
        return float("inf")
    return (datetime.now(timezone.utc).timestamp() - path.stat().st_mtime)


def load_state() -> Dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: Dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def cooled_down(state: Dict, key: str) -> bool:
    last = state.get("last_heal", {}).get(key)
    if not last:
        return True
    try:
        elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(last.replace("Z", "+00:00"))).total_seconds()
        return elapsed > HEAL_COOLDOWN_SECONDS
    except Exception:
        return True


def record_heal(state: Dict, key: str) -> None:
    state.setdefault("last_heal", {})[key] = now_iso()


def run_cmd(cmd: List[str], timeout: int = 300, env: Dict[str, str] = None) -> Tuple[int, str, str]:
    """Run a command and return (exit_code, stdout, stderr)."""
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(BASE),
            env=merged_env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        return 124, exc.stdout or "", f"timeout after {timeout}s"


def parse_json_guard(stdout: str) -> Dict:
    """Extract the JSON object emitted by radar_guard / narrative_guard."""
    text = stdout.strip()
    if not text:
        return {"ok": False, "failures": ["empty guard output"], "warnings": []}
    # Some scripts may emit extra prints; grab the last/top-level JSON object.
    for block in reversed(text.split("\n\n")):
        block = block.strip()
        if block.startswith("{") and block.endswith("}"):
            try:
                return json.loads(block)
            except Exception:
                continue
    return {"ok": False, "failures": ["could not parse guard output"], "warnings": []}


def parse_coherence(stdout: str) -> Dict:
    failures = [ln[5:].strip() for ln in stdout.splitlines() if ln.startswith("FAIL ")]
    warnings = [ln[5:].strip() for ln in stdout.splitlines() if ln.startswith("WARN ")]
    ok = not failures
    return {"ok": ok, "failures": failures, "warnings": warnings}


def guard_env() -> Dict[str, str]:
    env = {
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    # Backstop: ensure env is populated before any guard/analyzer subprocess.
    _load_dotenv()
    for k in ("FRED_API_KEY", "ALPACA_API_KEY", "STONKBOT_LLM_BASE",
              "STONKBOT_LLM_MODEL", "STONKBOT_LLM_KEY_FILE"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def run_market_analyzer() -> Tuple[int, str]:
    env = guard_env()
    env.setdefault("STONKBOT_LLM_BASE", "https://api.deepinfra.com/v1/openai")
    env.setdefault("STONKBOT_LLM_MODEL", "deepseek-ai/DeepSeek-V4-Flash")
    env.setdefault("STONKBOT_LLM_KEY_FILE", str(BASE / ".secrets" / "deepinfra_narrative.key"))
    rc, out, err = run_cmd(
        [sys.executable, "market_analyzer.py", str(DATA)],
        timeout=180,
        env=env,
    )
    return rc, (out + "\n" + err).strip()


def run_dm_tracker() -> Tuple[int, str]:
    rc, out, err = run_cmd(
        [sys.executable, "dm_tracker.py"],
        timeout=600,
        env=guard_env(),
    )
    return rc, (out + "\n" + err).strip()


def run_refresh_universe() -> Tuple[int, str]:
    rc, out, err = run_cmd(
        [sys.executable, "refresh_sleeve_universe.py"],
        timeout=300,
        env=guard_env(),
    )
    return rc, (out + "\n" + err).strip()


def _su_env_prefix(env: Dict[str, str]) -> str:
    """Build env var exports for su command strings (su - strips parent env)."""
    return " ".join([f'{k}={shlex.quote(v)}' for k, v in env.items()])


def run_narrative_pipeline() -> Tuple[int, str]:
    env = guard_env()
    env["HOME"] = str(Path.home())
    env.setdefault("STONKBOT_LLM_BASE", "https://api.deepinfra.com/v1/openai")
    env.setdefault("STONKBOT_LLM_MODEL", "deepseek-ai/DeepSeek-V4-Flash")
    env.setdefault("STONKBOT_LLM_KEY_FILE", str(BASE / ".secrets" / "deepinfra_narrative.key"))
    if os.geteuid() == 0:
        quoted = ' '.join([sys.executable, "run_narrative_pipeline.py"])
        env_prefix = _su_env_prefix(env)
        cmd = ["su", "-", "stonkai", "-s", "/bin/bash", "-c", f"cd /opt/stonk-ai && {env_prefix} {quoted}"]
    else:
        cmd = [sys.executable, "run_narrative_pipeline.py"]
    rc, out, err = run_cmd(cmd, timeout=600, env=env)
    return rc, (out + "\n" + err).strip()


def run_sync() -> Tuple[int, str]:
    quoted = f"bash {BASE / 'sync_market_analyzer.sh'}"
    if os.geteuid() == 0:
        cmd = ["su", "-", "stonkai", "-s", "/bin/bash", "-c", f"cd /opt/stonk-ai && {quoted}"]
    else:
        cmd = ["bash", str(BASE / "sync_market_analyzer.sh")]
    rc, out, err = run_cmd(cmd, timeout=60)
    return rc, (out + "\n" + err).strip()


def run_macro_calendar_fact_check(state: Dict, report: Dict) -> None:
    """Run deterministic macro-calendar fact-check.

    Self-heal only if a safe weekday correction exists; otherwise record a
    hard-fail for human review."""
    key = "macro_calendar_fact_check"
    if not cooled_down(state, key):
        report.setdefault("heal_notes", []).append(f"{key}: cooldown active")
        return
    rc, out, err = run_cmd(["python3", str(BASE / "macro_calendar_fact_check.py")], timeout=60)
    if rc != 0:
        try:
            parsed = json.loads(out)
            failures = parsed.get("failures", [])
        except Exception:
            failures = ["macro_calendar_fact_check returned invalid JSON"]
        report.setdefault("heal_notes", []).append(
            f"{key}: detected {len(failures)} issue(s): {failures}"
        )
        # Hardcoded macro dates cannot be safely auto-corrected without human
        # verification; surface them as hard-fails instead of silently changing
        # market_analyzer.py.
        report.setdefault("hard_fails", []).extend(failures)
        record_heal(state, key)
    else:
        report.setdefault("heal_notes", []).append(f"{key}: ok")


def run_guard(name: str, cmd: List[str], timeout: int = 120) -> Dict:
    env = guard_env()
    rc, out, err = run_cmd(cmd, timeout=timeout, env=env)
    if name in ("radar_guard", "narrative_guard"):
        result = parse_json_guard(out)
    else:
        result = parse_coherence(out)
    result["command"] = " ".join(cmd)
    result["exit_code"] = rc
    result["stderr_tail"] = err[-500:] if err else ""
    return result


def any_contains(strings: List[str], *needles: str) -> bool:
    lowered = [s.lower() for s in strings]
    for needle in needles:
        if needle.lower() in lowered:
            return True
    # Fallback: check each failure for any needle substring
    for s in strings:
        sl = s.lower()
        for needle in needles:
            if needle.lower() in sl:
                return True
    return False


def run_refresh_earnings_seed() -> Tuple[int, str]:
    if os.geteuid() == 0:
        quoted = ' '.join([sys.executable, "refresh_earnings_seed.py"])
        cmd = ["su", "-", "stonkai", "-s", "/bin/bash", "-c", f"cd /opt/stonk-ai && {quoted}"]
    else:
        cmd = [sys.executable, "refresh_earnings_seed.py"]
    rc, out, err = run_cmd(cmd, timeout=1800, env=guard_env())
    return rc, (out + "\n" + err).strip()


def heal_market_regime(report: Dict, state: Dict) -> bool:
    age = file_age_seconds(MARKET_REGIME)
    rg = report.get("checks", {}).get("radar_guard", {})
    stale_by_age = age > STALE_MARKET_SECONDS
    stale_by_guard = not rg.get("ok") and any_contains(
        rg.get("failures", []), "stale", "market_regime", "timestamp",
        "macro_snapshot", "umcsent", "mcClellan", "hyg_lqd", "spy_tlt",
        "earnings_momentum", "new_highs", "new_lows", "earnings_calendar",
        "story-ahead", "already-reported", "market_brief"
    )
    # Thin-calendar warning with a stale seed: refresh the seed first, then
    # re-run the analyzer so the page picks it up (seed job is the fix, the
    # analyzer re-run is just the pickup).
    seed_stale_warning = any_contains(rg.get("warnings", []), "earnings_calendar thin")
    if not (stale_by_age or stale_by_guard or seed_stale_warning):
        return False
    if seed_stale_warning and cooled_down(state, "refresh_earnings_seed"):
        report.setdefault("heal_log", []).append(
            "earnings_calendar thin with stale seed -> running refresh_earnings_seed.py"
        )
        rc_s, msg_s = run_refresh_earnings_seed()
        record_heal(state, "refresh_earnings_seed")
        report["heal_log"].append(f"refresh_earnings_seed exit={rc_s}")
        if rc_s != 0:
            report["heal_log"].append(f"refresh_earnings_seed stderr: {msg_s[-300:]}")
    if not (stale_by_age or stale_by_guard or seed_stale_warning):
        return False
    if not cooled_down(state, "market_analyzer"):
        report.setdefault("heal_log", []).append(
            f"market_regime stale ({age/3600:.1f}h) but heal on cooldown; skipped"
        )
        return False
    report.setdefault("heal_log", []).append(
        f"market_regime stale ({age/3600:.1f}h) -> running market_analyzer.py"
    )
    if not _is_trading_day():
        report.setdefault("heal_log", []).append(
            f"market_regime stale but {datetime.now(timezone.utc).date().isoformat()} is a market holiday; skipping analyzer heal"
        )
        return False
    rc, msg = run_market_analyzer()
    record_heal(state, "market_analyzer")
    report["heal_log"].append(f"market_analyzer exit={rc}")
    if rc != 0:
        report["heal_log"].append(f"market_analyzer stderr: {msg[-300:]}")
    return rc == 0


def _signal_data_ok(report: Dict) -> bool:
    """Return True if a fresh, well-formed sleeve signal exists.

    An empty incoming list is valid after a rebalance has executed; we only
    fail if the file is missing or malformed.
    """
    if not SLEEVE_SIGNAL.exists():
        return False
    try:
        sig = json.loads(SLEEVE_SIGNAL.read_text())
        if not isinstance(sig.get("incoming"), list) or "current" not in sig:
            return False
    except Exception:
        return False
    if not (DATA / "sleeve_watchlist.json").exists():
        return False
    return True


def _rank_regression(report: Dict) -> Tuple[bool, str]:
    """Detect incoming rank >8 or non-outgoing current holding rank >12.
    Forced risk exits (trailing stop, 21d threshold) are exempt: the engine
    intentionally overrides rank retention for risk management."""
    try:
        sig = json.loads(SLEEVE_SIGNAL.read_text())
        sw = json.loads((DATA / "sleeve_watchlist.json").read_text())
        ranks = {it.get("symbol"): it.get("rank") for it in sw.get("watchlist", []) if it.get("symbol")}
        outgoing = set(sig.get("outgoing") or [])
        forced = {item[0] if isinstance(item, (list, tuple)) else item
                  for item in (sig.get("forced_exits") or [])}
        for s in sig.get("incoming") or []:
            r = ranks.get(s)
            if r is None:
                return True, f"incoming {s} missing from watchlist"
            if r > 8:
                return True, f"incoming {s} at rank {r} > 8"
        for s in sig.get("current") or []:
            if s in ("CASH", "SHY", "QQQ", "GLD", "TLT") or s in outgoing or s in forced:
                continue
            r = ranks.get(s)
            if r is None:
                return True, f"current {s} missing from watchlist"
            if r > 12:
                return True, f"current {s} at rank {r} > 12"
    except Exception as exc:
        return True, f"rank regression check failed: {exc}"
    return False, ""


def _universe_regression(report: Dict) -> Tuple[bool, str]:
    """Detect a shrunken watchlist or stale universe (should cover the full ~500-name S&P 500 universe)."""
    try:
        sw = json.loads((DATA / "sleeve_watchlist.json").read_text())
        wl_len = len(sw.get("watchlist", []))
        if wl_len < 25:
            return True, f"watchlist has only {wl_len} entries"
    except Exception as exc:
        return True, f"universe size check failed: {exc}"
    try:
        p = DATA / "ndx_universe.json"
        if p.exists() and p.stat().st_mtime:
            age_days = (time.time() - p.stat().st_mtime) / 86400
            if age_days > 14:
                return True, f"sleeve universe file is {age_days:.1f} days old"
    except Exception as exc:
        return True, f"universe freshness check failed: {exc}"
    return False, ""


def heal_signal_alignment(report: Dict, state: Dict) -> bool:
    """Re-run dm_tracker.py when the sleeve signal is stale, misaligned, or
    violates the published entry/exit rules. Refreshes the universe first if it
    is stale or shrunk.
    """
    triggers = []
    rg = report.get("checks", {}).get("radar_guard", {})
    if not rg.get("ok") and any_contains(rg.get("failures", []), "Sleeve signal alignment", "exposure", "stock_pct"):
        triggers.append("radar guard signal alignment failure")
    if not _signal_data_ok(report):
        triggers.append("missing or empty sleeve signal/watchlist")
    rank_bad, rank_reason = _rank_regression(report)
    if rank_bad:
        triggers.append(rank_reason)
    uni_bad, uni_reason = _universe_regression(report)
    if uni_bad:
        triggers.append(uni_reason)
    # Stale signal: if market_regime is fresh but sleeve signal is older than
    # 6 hours during trading hours, recompute so they stay lockstep.
    mr_age = file_age_seconds(MARKET_REGIME)
    sig_age = file_age_seconds(SLEEVE_SIGNAL)
    if SLEEVE_SIGNAL.exists() and mr_age < 2 * 3600 and sig_age > 6 * 3600:
        triggers.append(f"sleeve signal stale ({sig_age/3600:.1f}h)")

    # Missing/empty watchlist for the full universe coverage.
    try:
        sw = json.loads((DATA / "sleeve_watchlist.json").read_text())
        if sw.get("universe_size", 0) < 400:
            triggers.append(f"sleeve universe shrunk to {sw.get('universe_size')} names")
    except Exception:
        pass

    if not triggers:
        return False

    # Refresh the universe first if it is stale/shrunk, then regenerate the signal.
    if any("universe" in t.lower() for t in triggers):
        if cooled_down(state, "refresh_universe"):
            report.setdefault("heal_log", []).append("refreshing sleeve universe before dm_tracker")
            rc_u, msg_u = run_refresh_universe()
            record_heal(state, "refresh_universe")
            report["heal_log"].append(f"refresh_sleeve_universe exit={rc_u}")
            if rc_u != 0:
                report["heal_log"].append(f"refresh_sleeve_universe stderr: {msg_u[-300:]}")
                # continue anyway; dm_tracker will still fail hard if universe is bad
        else:
            report.setdefault("heal_log", []).append("universe refresh on cooldown, skipped")

    if not cooled_down(state, "dm_tracker"):
        report.setdefault("heal_log", []).append(
            f"dm_tracker triggers: {triggers}; on cooldown, skipped"
        )
        return False
    report.setdefault("heal_log", []).append(f"dm_tracker triggers: {triggers}")
    if not _is_trading_day():
        report.setdefault("heal_log", []).append(
            f"sleeve signal drift but {datetime.now(timezone.utc).date().isoformat()} is a market holiday; skipping dm_tracker heal"
        )
        return False
    rc, msg = run_dm_tracker()
    record_heal(state, "dm_tracker")
    report["heal_log"].append(f"dm_tracker exit={rc}")
    if rc != 0:
        report["heal_log"].append(f"dm_tracker stderr: {msg[-300:]}")
        return False
    # Mirror the outputs that sync_market_analyzer.sh handles.
    rc2, _ = run_sync()
    report["heal_log"].append(f"sync_market_analyzer exit={rc2}")
    return rc2 == 0


def heal_sleeve_watchlist(report: Dict, state: Dict) -> bool:
    """Re-run dm_tracker.py when site_coherence detects a sleeve_watchlist
    source mismatch (e.g. source=None, source=market_regime.json) or
    universe regression. dm_tracker is the only writer that stamps
    source='sleeve' and produces a full-coverage watchlist."""
    sc = report.get("checks", {}).get("site_coherence", {})
    if sc.get("ok"):
        return False
    failures = sc.get("failures", [])
    triggers = []
    for f in failures:
        if "sleeve_watchlist source=" in f and "expected sleeve" in f:
            triggers.append(f"watchlist source mismatch: {f}")
        if "sleeve_watchlist has only" in f and "universe regression" in f:
            triggers.append(f"watchlist universe regression: {f}")
        if "sleeve_watchlist: unreadable" in f:
            triggers.append(f"watchlist corrupt/unreadable: {f}")
    if not triggers:
        return False
    if not cooled_down(state, "dm_tracker"):
        report.setdefault("heal_log", []).append(
            f"sleeve_watchlist triggers: {triggers}; on cooldown, skipped"
        )
        return False
    report.setdefault("heal_log", []).append(f"sleeve_watchlist triggers: {triggers}")
    if not _is_trading_day():
        report.setdefault("heal_log", []).append(
            f"sleeve_watchlist mismatch but {datetime.now(timezone.utc).date().isoformat()} is a market holiday; skipping dm_tracker heal"
        )
        return False
    rc, msg = run_dm_tracker()
    record_heal(state, "dm_tracker")
    report["heal_log"].append(f"dm_tracker exit={rc}")
    if rc != 0:
        report["heal_log"].append(f"dm_tracker stderr: {msg[-300:]}")
        return False
    rc2, _ = run_sync()
    report["heal_log"].append(f"sync_market_analyzer exit={rc2}")
    return rc2 == 0


def narrative_files_age() -> float:
    files = [
        BASE / "website" / "watchlist_narratives.json",
        BASE / "website" / "thinking_stream.json",
        BASE / "website" / "popup_content.json",
    ]
    ages = [file_age_seconds(p) for p in files if p.exists()]
    return max(ages) if ages else float("inf")


def heal_narratives(report: Dict, state: Dict) -> bool:
    ng = report.get("checks", {}).get("narrative_guard", {})
    sc = report.get("checks", {}).get("site_coherence", {})
    failures = ng.get("failures", [])
    warnings = ng.get("warnings", [])
    drift = any_contains(warnings, "radar FGI drift")
    stale_narrative = narrative_files_age() > NARRATIVE_STALE_SECONDS
    # Site coherence can catch a missing decision entry when trades happened
    # after the last narrative pipeline run. This is a data-integrity issue,
    # so bypass the normal cooldown rather than leave the site incoherent.
    missing_decision = any_contains(
        sc.get("failures", []),
        "thinking_stream: trades happened but no decision entry",
    )
    if not failures and not drift and not stale_narrative and not missing_decision:
        return False
    on_cooldown = not cooled_down(state, "narrative_pipeline")
    if on_cooldown and not missing_decision:
        report.setdefault("heal_log", []).append("narrative stale/drift but pipeline on cooldown; skipped")
        return False
    if failures:
        reason = "narrative_guard failures"
    elif missing_decision:
        reason = "site_coherence missing decision entry -> force narrative pipeline (cooldown bypassed)"
    elif drift:
        reason = "narrative FGI drift"
    else:
        reason = "narrative stale"
    report.setdefault("heal_log", []).append(f"{reason} -> running run_narrative_pipeline.py")
    rc, msg = run_narrative_pipeline()
    record_heal(state, "narrative_pipeline")
    report["heal_log"].append(f"run_narrative_pipeline exit={rc}")
    if rc != 0:
        report["heal_log"].append(f"narrative stderr: {msg[-300:]}")
        return False
    rc2, _ = run_sync()
    report["heal_log"].append(f"sync_market_analyzer exit={rc2}")
    return rc2 == 0


def run_refresh_company_names() -> Tuple[int, str]:
    # company_names.py refuses root; run via su if we are root.
    if os.geteuid() == 0:
        quoted = ' '.join([sys.executable, "refresh_company_names.py"])
        cmd = ["su", "-", "stonkai", "-s", "/bin/bash", "-c", f"cd /opt/stonk-ai && {quoted}"]
    else:
        cmd = [sys.executable, "refresh_company_names.py"]
    rc, out, err = run_cmd(cmd, timeout=120, env=guard_env())
    return rc, (out + "\n" + err).strip()


def heal_company_names(report: Dict, state: Dict) -> bool:
    """Re-run refresh_company_names.py if site_coherence warns that universe
    tickers are missing from company_names.json."""
    sc = report.get("checks", {}).get("site_coherence", {})
    warnings = sc.get("warnings", [])
    if not any_contains(warnings, "company_names"):
        return False
    if not cooled_down(state, "refresh_company_names"):
        report.setdefault("heal_log", []).append("company_names gaps but refresh on cooldown; skipped")
        return False
    report.setdefault("heal_log", []).append("company_names gaps -> running refresh_company_names.py")
    rc, msg = run_refresh_company_names()
    record_heal(state, "refresh_company_names")
    report["heal_log"].append(f"refresh_company_names exit={rc}")
    if rc != 0:
        report["heal_log"].append(f"refresh_company_names stderr: {msg[-300:]}")
        return False
    # Re-sync web root so the updated names are served immediately.
    rc2, msg2 = run_sync()
    report["heal_log"].append(f"sync exit={rc2}")
    return rc2 == 0


def heal_web_mirror(report: Dict, state: Dict) -> bool:
    sc = report.get("checks", {}).get("site_coherence", {})
    if sc.get("ok"):
        return False
    if not any_contains(sc.get("failures", []), "web", "mirror", "sync"):
        return False
    if not cooled_down(state, "sync"):
        report.setdefault("heal_log", []).append("web mirror failure but sync on cooldown; skipped")
        return False
    report.setdefault("heal_log", []).append("web mirror failure -> running sync_market_analyzer.sh")
    rc, msg = run_sync()
    record_heal(state, "sync")
    report["heal_log"].append(f"sync exit={rc}")
    if rc != 0:
        report["heal_log"].append(f"sync stderr: {msg[-300:]}")
    return rc == 0


RADAR_MATERIAL_PATTERNS = [
    "market_brief hallucinated",
    "sleeve_watchlist source=",
    "sleeve_watchlist has only",
    "sleeve universe size",
    "popup missing holdings",
    "thinking digest allocation mismatch",
    "JS syntax error",
    "could not read sleeve universe",
    "sleeve universe file dm_paper/ndx_universe.json is missing",
]


def _radar_failure_is_material(failure: str) -> bool:
    """Return True if a radar/self-heal failure is material enough to alert on."""
    # Cache-buster mismatches and data-mirror diffs are usually transient.
    if "Cache buster mismatch" in failure or "content differs from web root" in failure:
        return False
    for pat in RADAR_MATERIAL_PATTERNS:
        if pat in failure:
            return True
    return False


def _material_unresolved(report: Dict) -> Dict[str, list]:
    """Filter unresolved failures to material ones only."""
    result: Dict[str, list] = {}
    for name, failures in report.get("unresolved_failures", {}).items():
        if not isinstance(failures, list):
            continue
        mats = [f for f in failures if _radar_failure_is_material(f)]
        if mats:
            result[name] = mats
    return result


def send_alert(report: Dict) -> None:
    """Telegram alert if self-heal left unresolved material failures."""
    try:
        env_file = Path("/opt/stonk-ai/.secrets/telegram.env")
        token = ""
        chat_id = ""
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line.startswith("TELEGRAM_BOT_TOKEN="):
                token = line.split("=", 1)[1].strip().strip('"')
            elif line.startswith("TELEGRAM_CHAT_ID="):
                chat_id = line.split("=", 1)[1].strip().strip('"')
        if not token or not chat_id:
            return
        unresolved = _material_unresolved(report)
        if not unresolved:
            return
        summary = "; ".join(f"{k}: {v}" for k, v in unresolved.items())
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        message = (
            f"🚨 radar self-heal UNRESOLVED at {ts}\n"
            f"{summary}\n"
            f"Check /opt/stonk-ai/logs/radar_self_heal_latest.json for details."
        )
        import requests
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        requests.post(url, json={"chat_id": chat_id, "text": message}, timeout=15)
    except Exception:
        pass


def main() -> int:
    state = load_state()
    report = {
        "started_at": now_iso(),
        "market_regime_age_hours": round(file_age_seconds(MARKET_REGIME) / 3600, 2),
        "checks": {},
        "heal_log": [],
    }

    # Initial guard run.
    report["checks"]["radar_guard"] = run_guard(
        "radar_guard", [sys.executable, "radar_guard.py"], timeout=120
    )
    report["checks"]["narrative_guard"] = run_guard(
        "narrative_guard", [sys.executable, "narrative_guard.py"], timeout=120
    )
    report["checks"]["site_coherence"] = run_guard(
        "site_coherence", [sys.executable, "site_coherence_check.py"], timeout=120
    )

    # Self-heal loop.
    attempts = 0
    while attempts < MAX_HEAL_ATTEMPTS:
        attempts += 1
        did_heal = False
        if heal_market_regime(report, state):
            did_heal = True
            report["checks"]["radar_guard"] = run_guard(
                "radar_guard", [sys.executable, "radar_guard.py"], timeout=120
            )
        if heal_signal_alignment(report, state):
            did_heal = True
            report["checks"]["radar_guard"] = run_guard(
                "radar_guard", [sys.executable, "radar_guard.py"], timeout=120
            )
        if heal_sleeve_watchlist(report, state):
            did_heal = True
            report["checks"]["site_coherence"] = run_guard(
                "site_coherence", [sys.executable, "site_coherence_check.py"], timeout=120
            )
        if heal_narratives(report, state):
            did_heal = True
            report["checks"]["narrative_guard"] = run_guard(
                "narrative_guard", [sys.executable, "narrative_guard.py"], timeout=120
            )
            # Narrative pipeline affects site_coherence (thinking_stream entries)
            report["checks"]["site_coherence"] = run_guard(
                "site_coherence", [sys.executable, "site_coherence_check.py"], timeout=120
            )
        if heal_company_names(report, state):
            did_heal = True
            report["checks"]["site_coherence"] = run_guard(
                "site_coherence", [sys.executable, "site_coherence_check.py"], timeout=120
            )
        if heal_web_mirror(report, state):
            did_heal = True
            report["checks"]["site_coherence"] = run_guard(
                "site_coherence", [sys.executable, "site_coherence_check.py"], timeout=120
            )
        # Macro calendar fact-check is not auto-healable (dates are hardcoded).
        # Run it once per pass and surface hard-fails for human review.
        if attempts == 1:
            run_macro_calendar_fact_check(state, report)
        if not did_heal:
            break

    # Final status.
    report["ok"] = report.get("ok", True) and not report.get("hard_fails", [])
    all_ok = all(c.get("ok") for c in report["checks"].values())
    report["ok"] = all_ok
    report["healed"] = bool(report["heal_log"])
    report["finished_at"] = now_iso()
    report["unresolved_failures"] = {
        name: c.get("failures", [])
        for name, c in report["checks"].items()
        if not c.get("ok")
    }
    report["unresolved_warnings"] = {
        name: c.get("warnings", [])
        for name, c in report["checks"].items()
        if c.get("warnings")
    }

    save_state(state)
    LOG.mkdir(parents=True, exist_ok=True)
    tmp = STATUS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=2), encoding="utf-8")
    tmp.replace(STATUS_FILE)

    dated = Path(str(DATED_FILE).format(date=datetime.now(timezone.utc).strftime("%Y-%m-%d")))
    history = []
    if dated.exists():
        try:
            history = json.loads(dated.read_text(encoding="utf-8"))
            if not isinstance(history, list):
                history = []
        except Exception:
            history = []
    history.append(report)
    tmp2 = dated.with_suffix(".tmp")
    tmp2.write_text(json.dumps(history[-365:], indent=2), encoding="utf-8")
    tmp2.replace(dated)

    print(json.dumps(report, indent=2))
    if not all_ok:
        send_alert(report)
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
