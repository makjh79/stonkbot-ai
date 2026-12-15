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
    required_top = ["timestamp", "fear_greed_index", "fear_greed_label", "regime_engine"]
    for key in required_top:
        if key not in data:
            ok = log_issue(ok, failures, warnings, f"Missing top-level key: {key}")

    re = data.get("regime_engine", {})
    required_re = ["regime", "regime_score", "raw_score", "components", "weights", "breakdown"]
    for key in required_re:
        if key not in re:
            ok = log_issue(ok, failures, warnings, f"Missing regime_engine.{key}")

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

    re = data.get("regime_engine", {})
    for key in ["regime_score", "raw_score"]:
        score = re.get(key)
        if isinstance(score, (int, float)) and (score < 0 or score > 100):
            ok = log_issue(ok, failures, warnings, f"regime_engine.{key} out of range: {score}")

    for key, value in (re.get("breakdown") or {}).items():
        if isinstance(value, (int, float)) and (value < 0 or value > 100):
            ok = log_issue(ok, failures, warnings, f"breakdown.{key} out of range: {value}")

    components = re.get("components", {})
    for comp_key, comp in components.items():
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
    core_weights = ["trend_stress", "breadth", "credit_rates", "options_sentiment"]
    w_sum = sum(weights.get(k, 0) for k in core_weights)
    if abs(w_sum - 1.0) > 0.01:
        ok = log_issue(ok, failures, warnings, f"legacy lens weights sum to {w_sum:.3f}, expected 1.0")

    re_weights = re.get("weights", {})
    re_keys = ["trend", "breadth", "vol_credit", "sentiment"]
    re_sum = sum(re_weights.get(k, 0) for k in re_keys)
    if abs(re_sum - 1.0) > 0.01:
        ok = log_issue(ok, failures, warnings, f"regime_engine weights sum to {re_sum:.3f}, expected 1.0")

    return ok, failures, warnings


def validate_consistency(data: Dict[str, Any]) -> Tuple[bool, Failures, Warnings]:
    failures, warnings = [], []
    ok = True

    re = data.get("regime_engine", {})
    components = re.get("components", {})

    # 1) Breakdown weighted average should equal raw_score.
    bd = re.get("breakdown", {})
    weights = re.get("weights", {})
    re_keys = ["trend", "breadth", "vol_credit", "sentiment"]
    if all(k in bd for k in re_keys):
        weighted = sum(weights.get(k, 0) * bd.get(k, 0) for k in re_keys)
        raw_score = re.get("raw_score")
        if raw_score is not None and abs(weighted - raw_score) > BREAKDOWN_TOLERANCE:
            ok = log_issue(
                ok,
                failures,
                warnings,
                f"breakdown weighted avg ({weighted:.2f}) != raw_score ({raw_score:.2f})",
            )

    # 2) FGI should approximate legacy lens weighted average.
    lenses = data.get("lenses", {})
    weights = data.get("weights", {})
    legacy_keys = ["trend_stress", "breadth", "credit_rates", "options_sentiment"]
    if all(k in lenses for k in legacy_keys):
        weighted = sum(weights.get(k, 0) * lenses[k].get("score", 50) for k in legacy_keys)
        fgi = data.get("fear_greed_index")
        if fgi is not None and abs(weighted - fgi) > BREAKDOWN_TOLERANCE:
            ok = log_issue(
                ok,
                failures,
                warnings,
                f"legacy lens weighted avg ({weighted:.2f}) != fear_greed_index ({fgi:.2f})",
            )

    # 3) FGI label matches zone.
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

    # 5) Internal breadth overall_score should match weighted ema50/ema200.
    ema50_pct = ib.get("ema50", {}).get("pct")
    ema200_pct = ib.get("ema200", {}).get("pct")
    overall = ib.get("overall_score")
    if ema50_pct is not None and ema200_pct is not None and overall is not None:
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
            for fn in (validate_schema, validate_ranges, validate_consistency):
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
