#!/usr/bin/env python3
"""Guardrails for Market Radar data quality and frontend consistency.

Run after market_analyzer.py produces dm_paper/market_regime.json. On failure,
block downstream sync and alert so bad radar data cannot be published.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

# Macro calendar fact-check helper
sys.path.insert(0, str(Path(__file__).parent))
import macro_calendar_fact_check as macro_fc
sys.path.pop(0)

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None

BASE = Path("/opt/stonk-ai")
WEB = Path("/var/www/hedge-fund-website")
LOG_DIR = BASE / "logs"
REPO_HTML = BASE / "website" / "market-analyzer.html"
DATA_FILE = BASE / "dm_paper" / "market_regime.json"

MAX_AGE_HOURS = 4
SCORE_TOLERANCE = 0.5
BREAKDOWN_TOLERANCE = 0.5

Failures = List[str]
Warnings = List[str]


def log_issue(
    ok: bool,
    failures: Failures,
    warnings: Warnings,
    fail_msg: str | None = None,
    warn_msg: str | None = None,
) -> bool:
    if fail_msg:
        failures.append(fail_msg)
        return False
    if warn_msg:
        warnings.append(warn_msg)
    return ok


def validate_schema(data: Dict[str, Any]) -> Tuple[bool, Failures, Warnings]:
    failures, warnings = [], []
    ok = True
    required_top = ["timestamp", "fear_greed_index", "fear_greed_label", "regime", "bot_regime"]
    for key in required_top:
        if key not in data:
            ok = log_issue(ok, failures, warnings, f"Missing top-level key: {key}")

    br = data.get("bot_regime", {})
    required_br = ["regime", "exposure_target", "confirmed", "persistence_days", "persistence_required", "reason", "details"]
    for key in required_br:
        if key not in br:
            ok = log_issue(ok, failures, warnings, f"Missing bot_regime.{key}")

    return ok, failures, warnings


def validate_ranges(data: Dict[str, Any]) -> Tuple[bool, Failures, Warnings]:
    failures, warnings = [], []
    ok = True

    fgi = data.get("fear_greed_index")
    if not isinstance(fgi, (int, float)) or fgi < 0 or fgi > 100:
        ok = log_issue(ok, failures, warnings, f"fear_greed_index out of range: {fgi}")

    ts = data.get("timestamp")
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        hours_old = (datetime.now(timezone.utc) - dt).total_seconds() / 3600
        if hours_old > MAX_AGE_HOURS:
            ok = log_issue(ok, failures, warnings, f"market_regime.json is {hours_old:.1f}h old")
    except Exception as exc:
        ok = log_issue(ok, failures, warnings, f"Invalid timestamp: {ts} ({exc})")

    br = data.get("bot_regime", {})
    exposure = br.get("exposure_target")
    if isinstance(exposure, (int, float)) and (exposure < 0 or exposure > 1):
        ok = log_issue(ok, failures, warnings, f"bot_regime.exposure_target out of range: {exposure}")

    for comp_key, comp in (data.get("components") or {}).items():
        if isinstance(comp, dict) and "score" in comp:
            score = comp["score"]
            if isinstance(score, (int, float)) and (score < 0 or score > 100):
                ok = log_issue(ok, failures, warnings, f"components.{comp_key}.score out of range: {score}")

    lenses = data.get("lenses", {})
    for lens_key, lens in lenses.items():
        if isinstance(lens, dict):
            score = lens.get("score")
            if isinstance(score, (int, float)) and (score < 0 or score > 100):
                ok = log_issue(ok, failures, warnings, f"lenses.{lens_key}.score out of range: {score}")

    weights = data.get("weights", {})
    core_weights = ["primary_trend", "internal_breadth", "volatility_credit", "options_sentiment", "fundamentals"]
    if all(k in weights for k in core_weights):
        w_sum = sum(weights.get(k, 0) for k in core_weights)
        if abs(w_sum - 1.0) > 0.01:
            ok = log_issue(ok, failures, warnings, f"FGI lens weights sum to {w_sum:.3f}, expected 1.0")

    return ok, failures, warnings


def validate_signal_alignment(data: Dict[str, Any]) -> Tuple[bool, Failures, Warnings]:
    """Ensure the live sleeve signal is sized to the same Bot Regime exposure target.

    The website and the trading engine must agree: if market_regime.json says
    Accumulate = 70% stocks, sleeve_rebalance_signal.json must not still be at 35%.
    """
    failures, warnings = [], []
    ok = True

    signal_path = BASE / "dm_paper" / "sleeve_rebalance_signal.json"
    if not signal_path.exists():
        return ok, failures, warnings

    try:
        signal = json.loads(signal_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return log_issue(ok, failures, warnings, warn_msg=f"Could not read sleeve signal for alignment check: {exc}"), failures, warnings

    br = data.get("bot_regime", {})
    exposure_target = br.get("exposure_target")

    # Derive the sleeve's actual stock percentage from explicit weights.
    weights = signal.get("weights") or {}
    if not weights and isinstance(signal.get("target"), dict):
        weights = signal["target"]
    defensive_tickers = {"SHY", "QQQ", "GLD", "TLT"}
    total = sum(float(v) for v in weights.values()) or 0.0
    stock_pct = 0.0
    if total > 0:
        stock_pct = sum(
            float(v) / total for k, v in weights.items()
            if k not in defensive_tickers
        )
    # Fallback for older signals that wrote an explicit stock_pct.
    if stock_pct == 0.0 and signal.get("stock_pct") is not None:
        stock_pct = float(signal["stock_pct"])

    if exposure_target is None:
        warnings.append("Skipping signal alignment check: missing exposure_target in market_regime")
        return ok, failures, warnings

    diff = abs(float(exposure_target) - float(stock_pct))
    if diff > 0.05:
        ok = log_issue(
            ok,
            failures,
            warnings,
            fail_msg=(
                f"Sleeve signal alignment mismatch: market_regime exposure={exposure_target:.2%}, "
                f"sleeve stock_pct={stock_pct:.2%} (diff={diff:.2%}). "
                f"sleeve_rebalance_signal.json is stale; self-heal should re-run dm_tracker."
            ),
        )

    return ok, failures, warnings


def validate_story_ahead_freshness(data: Dict[str, Any]) -> Tuple[bool, Failures, Warnings]:
    """The 'Story Ahead' calendar and market brief must not advertise already-reported events.

    Mirrors the roll-forward rule in market_analyzer.compute_earnings_calendar:
    at/after 19:00 ET the window starts tomorrow; at/after 13:00 ET today's
    pre-market reporters are done. Catches the 2026-12-18 failure where the
    brief and calendar still framed Micron (reported Dec 17 AH) as upcoming.
    """
    failures, warnings = [], []
    ok = True

    if ZoneInfo is None:
        warnings.append("ZoneInfo unavailable; skipping story-ahead freshness check")
        return ok, failures, warnings
    ny_now = datetime.now(ZoneInfo("America/New_York"))
    start = ny_now.date()
    premarket_done = ny_now.hour >= 13
    if ny_now.hour >= 19:
        from datetime import timedelta as _td
        start = start + _td(days=1)
    start_str = start.isoformat()
    today_str = ny_now.date().isoformat()

    components = data.get("components", {})
    ec = components.get("earnings_calendar", {}) or {}

    stale_events = []
    all_events = list(ec.get("watchlist") or []) + list(ec.get("top_sp500") or [])
    for e in all_events:
        d = e.get("date") or ""
        sym = e.get("symbol") or "?"
        if d and d < start_str:
            stale_events.append(f"{sym} {d}")
        elif d == today_str and premarket_done and e.get("time") == "time-pre-market":
            stale_events.append(f"{sym} {d} (pre-market, already reported)")
    if stale_events:
        ok = log_issue(
            ok,
            failures,
            warnings,
            fail_msg=(
                "story-ahead earnings_calendar lists already-reported events: "
                + ", ".join(sorted(set(stale_events)))
                + f" (effective window start {start_str}); market_analyzer needs a re-run"
            ),
        )

    # Sparsity warning: with the live Nasdaq feed unreliable, the seed is the
    # backstop. Since 2026-12-22 the seed auto-refreshes via
    # refresh_earnings_seed.py (yfinance, Sun+Wed), so a thin calendar is only
    # suspicious when the seed itself is stale; late-Dec/early-Jan is genuinely
    # the quietest stretch of the earnings calendar and must not page anyone.
    total = ec.get("total_count")
    if isinstance(total, int) and total < 3:
        seed_age_days = None
        try:
            seed = json.loads(Path("/opt/stonk-ai/dm_paper/earnings_calendar_seed.json").read_text())
            gen = (seed.get("generated_at") or "").replace("Z", "+00:00")
            if gen:
                seed_age_days = (datetime.now(timezone.utc) - datetime.fromisoformat(gen)).total_seconds() / 86400
        except Exception:
            pass
        if seed_age_days is None or seed_age_days > 10:
            warnings.append(
                f"earnings_calendar thin ({total} events in next {ec.get('week_range', {}).get('days', 7)}d) "
                f"and seed is {'missing' if seed_age_days is None else f'{seed_age_days:.0f}d old'} — refresh earnings_calendar_seed.json"
            )
        elif total == 0:
            warnings.append("earnings_calendar empty despite fresh seed — investigate refresh_earnings_seed.py")
        # else: fresh seed + thin window = seasonal quiet; no warning.

    # Brief date mentions: warn on explicit past dates; fail if the brief cites
    # a date the calendar itself says has already been reported.
    brief = data.get("market_brief") or ""
    if isinstance(brief, str) and brief:
        mentioned: List[str] = []
        for m in re.finditer(r"\b(\d{4})-(\d{2})-(\d{2})\b", brief):
            mentioned.append(m.group(0))
        month_re = re.compile(
            r"\b(January|February|March|April|May|June|July|August|September|October|November|December|"
            r"Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b"
        )
        month_map = {
            "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
            "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
            "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9, "october": 10,
            "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
        }
        ref_year = ny_now.year
        for mm in month_re.finditer(brief):
            mon = month_map[mm.group(1).lower()]
            day = int(mm.group(2))
            year = ref_year
            # Roll to the most plausible occurrence near now (±6 months).
            if mon > ny_now.month + 6:
                year -= 1
            elif mon < ny_now.month - 6:
                year += 1
            mentioned.append(f"{year:04d}-{mon:02d}-{day:02d}")
        past_mentions = sorted({d for d in mentioned if d < today_str})
        if past_mentions:
            stale_cal_dates = {e.get("date") for e in all_events if e.get("date") and e["date"] < start_str}
            hard = [d for d in past_mentions if d in stale_cal_dates]
            if hard:
                ok = log_issue(
                    ok,
                    failures,
                    warnings,
                    fail_msg=(
                        "market_brief references already-reported event dates as current: "
                        + ", ".join(hard)
                        + "; market_analyzer needs a re-run"
                    ),
                )
            else:
                warnings.append(
                    "market_brief mentions past dates (verify past-tense context): " + ", ".join(past_mentions)
                )

    # Macro releases never land on weekends — a Sat/Sun date in the hardcoded
    # MACRO_CALENDAR means the entry is wrong (caught 2026-12-18: PCE listed
    # Sat Dec 19; real BEA slot was Tue Dec 23). Warn so a human fixes the seed;
    # re-running the analyzer can't repair a hardcoded date, so don't fail.
    md = components.get("macro_dates", {}) or {}
    weekend_events = []
    for e in list(md.get("events") or []) + list(md.get("next_after") or []):
        d = e.get("date") or ""
        try:
            if datetime.strptime(d, "%Y-%m-%d").weekday() >= 5:
                weekend_events.append(f"{e.get('label', '?')} {d}")
        except ValueError:
            continue
    if weekend_events:
        warnings.append(
            "macro_dates entries fall on a weekend (likely wrong dates in MACRO_CALENDAR_2026): "
            + ", ".join(sorted(set(weekend_events)))
        )

    # 3) Macro calendar fact-check against official release schedules. We run the
    #    rule-based validator and surface its failures as radar warnings because
    #    re-running market_analyzer alone cannot fix a hardcoded bad date.
    try:
        fc_failures, fc_warnings = macro_fc.fact_check()
        if fc_failures:
            failures.extend([f"macro_calendar_fact_check: {f}" for f in fc_failures])
            ok = False
        if fc_warnings:
            warnings.extend([f"macro_calendar_fact_check: {w}" for w in fc_warnings])
    except Exception as exc:
        warnings.append(f"macro_calendar_fact_check: validator failed ({exc})")

    return ok, failures, warnings


def validate_macro_snapshot_completeness(data: Dict[str, Any]) -> Tuple[bool, Failures, Warnings]:
    """Fail if critical macro_snapshot fields are missing/null so self-heal notices."""
    failures, warnings = [], []
    ok = True
    components = data.get("components", {})
    ms = components.get("macro_snapshot", {})
    required = {
        "umcsent": lambda v: v is not None and v.get("value") is not None,
        "mcClellan_oscillator": lambda v: v is not None,
        "spy_tlt_correlation_60d": lambda v: v is not None,
        "hyg_lqd_ratio_change_20d": lambda v: v is not None,
        "new_highs": lambda v: v is not None,
        "new_lows": lambda v: v is not None,
    }
    for key, check in required.items():
        if not check(ms.get(key)):
            ok = log_issue(ok, failures, warnings, f"macro_snapshot.{key} is missing; market_analyzer may need to rerun")
    em = ms.get("earnings_momentum", {})
    if em.get("overall_score") is None:
        ok = log_issue(ok, failures, warnings, "macro_snapshot.earnings_momentum.overall_score is missing")
    return ok, failures, warnings


def validate_consistency(data: Dict[str, Any]) -> Tuple[bool, Failures, Warnings]:
    failures, warnings = [], []
    ok = True

    components = data.get("components", {})

    # 1) FGI should approximate the weighted five-lens average.
    lenses = data.get("lenses", {})
    weights = data.get("weights", {})
    fgi_keys = ["primary_trend", "internal_breadth", "volatility_credit", "options_sentiment", "fundamentals"]
    if all(k in lenses and k in weights for k in fgi_keys):
        weighted = sum(weights.get(k, 0) * lenses[k].get("score", 50) for k in fgi_keys)
        fgi = data.get("fear_greed_index")
        if fgi is not None and abs(weighted - fgi) > BREAKDOWN_TOLERANCE:
            ok = log_issue(
                ok,
                failures,
                warnings,
                f"five-lens weighted avg ({weighted:.2f}) != fear_greed_index ({fgi:.2f})",
            )

    # 2) FGI label matches zone.
    fgi = data.get("fear_greed_index")
    label = data.get("fear_greed_label")
    if fgi is not None and label:
        expected = _fgi_label(fgi)
        if label != expected:
            # Allow compound labels like "Neutral / Caution" to match either part.
            if expected not in label:
                ok = log_issue(
                    ok,
                    failures,
                    warnings,
                    f"fear_greed_label '{label}' does not match FGI {fgi} (expected '{expected}')",
                )

    # 3) Bot Regime mapping is consistent with FGI.
    br = data.get("bot_regime", {})
    bot_regime = br.get("regime")
    if fgi is not None and bot_regime:
        expected_regime = _expected_bot_regime_from_fgi(fgi, br)
        if bot_regime != expected_regime:
            ok = log_issue(
                ok,
                failures,
                warnings,
                f"bot_regime '{bot_regime}' does not match expected '{expected_regime}' for FGI {fgi}",
            )

    # 4) Internal breadth counts are internally consistent.
    ib = components.get("internal_breadth", {})
    for window in ["ema50", "ema200"]:
        w = ib.get(window, {})
        if w.get("above", 0) > w.get("total", 0):
            ok = log_issue(ok, failures, warnings, f"{window}.above ({w.get('above')}) > {window}.total ({w.get('total')})")
    universe_size = ib.get("universe_size")
    ema50_total = ib.get("ema50", {}).get("total")
    if universe_size and ema50_total and ema50_total > universe_size:
        ok = log_issue(
            ok,
            failures,
            warnings,
            f"ema50 total ({ema50_total}) > universe_size ({universe_size})",
        )

    # 5) Internal breadth overall_score should match the published sub-score weights.
    sub_scores = ib.get("sub_scores", {})
    ema = sub_scores.get("ema")
    mc = sub_scores.get("mcClellan")
    nh_nl = sub_scores.get("new_highs_lows")
    overall = ib.get("overall_score")
    if ema is not None and mc is not None and nh_nl is not None and overall is not None:
        expected = 0.50 * ema + 0.25 * mc + 0.25 * nh_nl
        if abs(expected - overall) > SCORE_TOLERANCE:
            ok = log_issue(
                ok,
                failures,
                warnings,
                f"internal_breadth overall ({overall}) != 0.5·ema + 0.25·mcClellan + 0.25·nh_nl ({expected:.2f})",
            )
    # Legacy fallback: older JSON without sub_scores.
    elif ema50_pct is not None and ema200_pct is not None and overall is not None:
        expected = 0.6 * ema50_pct + 0.4 * ema200_pct
        if abs(expected - overall) > SCORE_TOLERANCE:
            ok = log_issue(
                ok,
                failures,
                warnings,
                f"internal_breadth overall ({overall}) != 0.6·ema50 + 0.4·ema200 ({expected:.2f})",
            )

    # 6) Primary trend composite must lie between SPY and QQQ scores.
    pt = components.get("primary_trend", {})
    spy_score = pt.get("SPY", {}).get("score")
    qqq_score = pt.get("QQQ", {}).get("score")
    composite = pt.get("composite_score")
    if spy_score is not None and qqq_score is not None and composite is not None:
        lo, hi = min(spy_score, qqq_score), max(spy_score, qqq_score)
        if composite < lo - SCORE_TOLERANCE or composite > hi + SCORE_TOLERANCE:
            ok = log_issue(
                ok,
                failures,
                warnings,
                f"primary_trend composite ({composite}) outside SPY/QQQ range [{lo:.2f}, {hi:.2f}]",
            )

    return ok, failures, warnings


def _expected_bot_regime_from_fgi(fgi: float, bot_regime: Dict[str, Any]) -> str:
    """
    Reconstruct the expected Bot Regime from FGI, honoring the engine's
    persistence rule. Mirrors the contrarian logic in market_analyzer.py
    derive_bot_regime. Strict > boundaries match the on-page gauge zones.

    The engine parks in "Caution / Hold" for ANY unconfirmed zone (fear or
    greed) until REGIME_PERSISTENCE_DAYS consecutive days in the new zone;
    only the VIX crash override flips regime immediately.
    """
    details = bot_regime.get("details", {})
    if details.get("crash_override"):
        return "Defensive"
    if not bot_regime.get("confirmed", True):
        return "Caution / Hold"
    if fgi > 80:
        return "Defensive"
    if fgi > 60:
        return "Trim"
    if fgi > 40:
        return "Caution / Hold"
    if fgi > 20:
        return "Accumulate"
    return "Aggressive Accumulate"


def _fgi_label(fgi: float) -> str:
    if fgi <= 20:
        return "Extreme Fear"
    if fgi <= 40:
        return "Fear"
    if fgi <= 60:
        return "Neutral"
    if fgi <= 80:
        return "Greed"
    return "Extreme Greed"


def validate_frontend(repo_html: Path = REPO_HTML) -> Tuple[bool, Failures, Warnings]:
    failures, warnings = [], []
    ok = True

    if not repo_html.exists():
        return log_issue(False, failures, warnings, f"{repo_html} not found")

    html = repo_html.read_text(encoding="utf-8")

    # JS syntax check via node.
    node = shutil.which("node")
    if node:
        in_script = False
        script_lines: List[str] = []
        for line in html.splitlines():
            low = line.lower().strip()
            if low.startswith("<script>"):
                in_script = True
                continue
            if low.startswith("</script>"):
                in_script = False
                continue
            if in_script:
                script_lines.append(line)
        script = "\n".join(script_lines)
        tmp = Path(tempfile.gettempdir()) / f"radar_guard_{os.getpid()}.js"
        try:
            tmp.write_text(script, encoding="utf-8")
            result = subprocess.run(
                [node, "--check", str(tmp)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode != 0:
                ok = log_issue(
                    ok,
                    failures,
                    warnings,
                    f"market-analyzer.html JS syntax error: {result.stderr[:200]}",
                )
        except Exception as exc:
            ok = log_issue(ok, failures, warnings, f"JS syntax check failed: {exc}")
        finally:
            try:
                tmp.unlink()
            except Exception:
                pass
    else:
        warnings.append("node not available; skipping JS syntax check")

    # Every getElementById target must exist in HTML.
    ids = set(re.findall(r'id="([^"]+)"', html))
    js_refs = set(re.findall(r"document\.getElementById\('([^']+)'\)", html))
    missing = sorted(js_refs - ids)
    if missing:
        ok = log_issue(ok, failures, warnings, f"JS references missing IDs: {missing}")

    # Cache buster must be consistent between inline script and meta tag.
    script_version = re.search(r"window\.__RADAR_VERSION='([^']+)'", html)
    meta_version = re.search(r'name="stonkbot-cache-buster"\s+content="([^"]+)"', html)
    if script_version and meta_version and script_version.group(1) != meta_version.group(1):
        ok = log_issue(
            ok,
            failures,
            warnings,
            f"Cache buster mismatch: script={script_version.group(1)}, meta={meta_version.group(1)}",
        )

    return ok, failures, warnings


def run_all_checks(data_path: Path = DATA_FILE) -> Dict[str, Any]:
    failures, warnings = [], []
    ok = True

    if not data_path.exists():
        ok = log_issue(ok, failures, warnings, f"{data_path} not found")
    else:
        try:
            data = json.loads(data_path.read_text(encoding="utf-8"))
            for fn in (validate_schema, validate_ranges, validate_signal_alignment, validate_consistency, validate_macro_snapshot_completeness, validate_story_ahead_freshness):
                passed, f, w = fn(data)
                ok = ok and passed
                failures.extend(f)
                warnings.extend(w)
        except Exception as exc:
            ok = log_issue(ok, failures, warnings, f"Failed to load/parse {data_path}: {exc}")

    frontend_ok, f, w = validate_frontend()
    ok = ok and frontend_ok
    failures.extend(f)
    warnings.extend(w)

    return {
        "ok": ok and not failures,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "data_path": str(data_path),
        "failures": failures,
        "warnings": warnings,
    }


def persist_audit_report(report: Dict[str, Any], log_dir: Path = LOG_DIR) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    path = log_dir / f"radar_audit_{date}.json"
    try:
        history = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        if not isinstance(history, list):
            history = []
    except Exception:
        history = []
    history.append(report)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(history[-365:], indent=2), encoding="utf-8")
    tmp.replace(path)


def main() -> int:
    report = run_all_checks()
    print(json.dumps(report, indent=2))
    persist_audit_report(report)
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
