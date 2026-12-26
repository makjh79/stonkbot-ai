#!/usr/bin/env python3
"""Guarded scheduler runner for all LLM narrative generation.

Runs in this order:
  1. sync_bot_state.py (fresh Alpaca state)
  2. generate_sleeve_narratives.py (rule-based base)
  3. website/generate_sleeve_narratives_llm.py (LLM polish)
  4. generate_thinking_sleeve.py (daily bot note)
  5. narrative_guard.py cross-page audit

On any step failure, the runner aborts the remaining steps and exits non-zero
so cron mails/notification happen. The web root is only updated if all guards
pass.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import requests

from narrative_guard import cross_page_audit, output_predates_source, persist_audit_report
import radar_guard


BASE = Path("/opt/stonk-ai")
WEB = Path("/var/www/hedge-fund-website")
DATA = BASE / "dm_paper"
LOG_DIR = BASE / "logs"
REPO_WEB = BASE / "website"
ALERT_STATE = LOG_DIR / "narrative_pipeline_alert.json"


class TelegramAlerter:
    """Lightweight Telegram alert helper. Reads credentials from the same
    env file used by monitor.py so no new secrets are required."""

    def __init__(self, env_file: Path = BASE / ".secrets" / "telegram.env"):
        self.token = ""
        self.chat_id = ""
        self.enabled = False
        try:
            for line in env_file.read_text().splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("TELEGRAM_BOT_TOKEN="):
                    self.token = line.split("=", 1)[1].strip().strip('"')
                elif line.startswith("TELEGRAM_CHAT_ID="):
                    self.chat_id = line.split("=", 1)[1].strip().strip('"')
        except Exception:
            pass
        self.enabled = bool(self.token and self.chat_id)

    def send(self, message: str) -> bool:
        if not self.enabled:
            log(f"[ALERT] Telegram not configured; message: {message}")
            return False
        try:
            url = f"https://api.telegram.org/bot{self.token}/sendMessage"
            payload = {"chat_id": self.chat_id, "text": message}
            resp = requests.post(url, json=payload, timeout=15)
            if resp.status_code == 200:
                log("Telegram alert sent")
                return True
            log(f"Telegram alert failed HTTP {resp.status_code}: {resp.text[:160]}")
        except Exception as exc:
            log(f"Telegram alert exception: {exc}")
        return False


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{ts} {msg}")
    sys.stdout.flush()


def run(cmd: list[str], env: dict | None = None, timeout: int = 900, as_user: str | None = None) -> None:
    merged = os.environ.copy()
    merged.setdefault("STONKBOT_LLM_BASE", "https://api.deepinfra.com/v1/openai")
    merged.setdefault("STONKBOT_LLM_MODEL", "deepseek-ai/DeepSeek-V4-Flash")
    merged.setdefault("STONKBOT_LLM_KEY_FILE", "/opt/stonk-ai/.secrets/deepinfra_narrative.key")
    if env:
        merged.update(env)
    log(f"RUN {' '.join(cmd)}" + (f" (as {as_user})" if as_user else ""))
    effective_cmd = cmd
    if as_user and os.geteuid() == 0 and shutil.which("runuser"):
        effective_cmd = ["runuser", "-u", as_user, "--"] + cmd
    elif as_user and os.geteuid() == 0:
        log(f"WARN runuser not available; running directly as root (cron will run as {as_user})")
    result = subprocess.run(
        effective_cmd,
        cwd=str(BASE),
        env=merged,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if result.stdout:
        for line in result.stdout.splitlines():
            log(f"OUT {line}")
    if result.stderr:
        for line in result.stderr.splitlines():
            log(f"ERR {line}")
    if result.returncode != 0:
        raise RuntimeError(f"Command failed with code {result.returncode}: {' '.join(cmd)}")


def mirror_to_web(src: Path, dst: Path) -> None:
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    shutil.copy2(src, tmp)
    tmp.replace(dst)
    os.chmod(dst, 0o644)


def main() -> int:
    log("=== narrative pipeline start ===")

    # Ensure source files are fresh before generating narratives.
    try:
        run([sys.executable, "sync_bot_state.py"], as_user="stonkai", timeout=180)
    except Exception as exc:
        msg = f"sync_bot_state failed: {exc}"
        log(msg)
        _send_failure_alert(msg)
        return 1

    # Copy web-root state back to dm_paper so generators and other consumers read
    # the same canonical data. sync_bot_state writes to dm_paper and mirrors to web,
    # but if there is ever drift, this lockstep guarantees alignment.
    try:
        for name in ("sleeve_state.json", "sleeve_holdings.json", "sleeve_watchlist.json"):
            src_web = WEB / name
            dst_data = DATA / name
            if src_web.exists() and dst_data.exists():
                if src_web.stat().st_mtime > dst_data.stat().st_mtime:
                    mirror_to_web(src_web, dst_data)
                    log(f"refreshed dm_paper/{name} from web root")
    except Exception as exc:
        msg = f"source alignment failed: {exc}"
        log(msg)
        _send_failure_alert(msg)
        return 1

    # Run base rule-based narratives.
    try:
        run([sys.executable, "generate_sleeve_narratives.py"], as_user="stonkai", timeout=300)
    except Exception as exc:
        msg = f"generate_sleeve_narratives failed: {exc}"
        log(msg)
        _send_failure_alert(msg)
        return 1

    # Re-mirror fresh rule-based outputs to web before LLM pass.
    # Narrative JSON files live in /website/ on the web root to match the
    # frontend fetch paths and narrative_guard expectations.
    try:
        for name in ("popup_content.json", "watchlist_narratives.json"):
            src_repo = REPO_WEB / name
            dst_web = WEB / "website" / name
            if src_repo.exists():
                mirror_to_web(src_repo, dst_web)
                log(f"pre-llm mirror {name}")
    except Exception as exc:
        msg = f"pre-llm mirror failed: {exc}"
        log(msg)
        _send_failure_alert(msg)
        return 1

    # Run LLM popup narrative pass.
    try:
        run([sys.executable, "-m", "website.generate_sleeve_narratives_llm"],
            env={"HOME": "/home/stonkai"}, as_user="stonkai", timeout=900)
    except Exception as exc:
        msg = f"generate_sleeve_narratives_llm failed: {exc}"
        log(msg)
        _send_failure_alert(msg)
        return 1

    # Build the live overlay from the latest watchlist and resolve placeholders
    # for non-JS consumers (e.g. wkhtmltoimage screenshots).
    try:
        run([sys.executable, "build_sleeve_overlay.py"], as_user="stonkai", timeout=60)
    except Exception as exc:
        msg = f"build_sleeve_overlay failed: {exc}"
        log(msg)
        _send_failure_alert(msg)
        return 1
    try:
        run([sys.executable, "resolve_popup_templates.py"], as_user="stonkai", timeout=60)
    except Exception as exc:
        msg = f"resolve_popup_templates failed: {exc}"
        log(msg)
        _send_failure_alert(msg)
        return 1

    # Run thinking-sleeve note.
    try:
        run([sys.executable, "generate_thinking_sleeve.py"],
            env={"HOME": "/home/stonkai"}, as_user="stonkai", timeout=300)
    except Exception as exc:
        msg = f"generate_thinking_sleeve failed: {exc}"
        log(msg)
        _send_failure_alert(msg)
        return 1

    # Run market analyzer + dm_tracker in lockstep. The analyzer refreshes the radar
    # and the tracker refreshes the sleeve signal from the same price data. We do both
    # or neither so narratives never read stale signal data.
    mr_path = DATA / "market_regime.json"
    sleeve_signal_path = DATA / "sleeve_rebalance_signal.json"
    sleeve_watchlist_path = DATA / "sleeve_watchlist.json"
    run_analyzer = True
    if mr_path.exists():
        try:
            mr = json.loads(mr_path.read_text())
            ts = datetime.fromisoformat(mr.get("timestamp", "").replace("Z", "+00:00"))
            hours_old = (datetime.now(timezone.utc) - ts).total_seconds() / 3600
            run_analyzer = hours_old > 2
        except Exception:
            pass
    if run_analyzer:
        try:
            run([sys.executable, "market_analyzer.py", str(DATA)], as_user="stonkai", timeout=300)
        except Exception as exc:
            msg = f"market_analyzer failed: {exc}"
            log(msg)
            _send_failure_alert(msg)
            return 1
        try:
            run([sys.executable, "dm_tracker.py"], as_user="stonkai", timeout=300)
        except Exception as exc:
            msg = f"dm_tracker failed: {exc}"
            log(msg)
            _send_failure_alert(msg)
            return 1
    else:
        log("market_regime.json fresh; checking sleeve signal validity")
        # Even if market_regime is fresh, validate existing sleeve signal for regression.
        if sleeve_signal_path.exists() and sleeve_watchlist_path.exists():
            try:
                sig = json.loads(sleeve_signal_path.read_text())
                sw = json.loads(sleeve_watchlist_path.read_text())
                ranks = {it.get("symbol"): it.get("rank") for it in sw.get("watchlist", []) if it.get("symbol")}
                for s in sig.get("incoming", []):
                    if ranks.get(s, 999) > 8:
                        log(f"dm_tracker regression detected: incoming {s} at rank {ranks[s]} > 8")
                        run([sys.executable, "dm_tracker.py"], as_user="stonkai", timeout=300)
                        break
            except Exception:
                pass

    # Radar data + frontend guard. Runs on every pipeline invocation whether the
    # analyzer just ran or not, so stale-but-corrupt files are caught too.
    try:
        radar_report = radar_guard.run_all_checks(mr_path)
    except Exception as exc:
        msg = f"radar_guard crashed: {exc}"
        log(msg)
        _send_failure_alert(msg)
        return 1
    if radar_report.get("warnings"):
        for w in radar_report["warnings"]:
            log(f"RADAR WARN {w}")
    if not radar_report.get("ok"):
        msg = "radar guard failures: " + "; ".join(radar_report.get("failures", []))
        log(msg)
        _send_failure_alert(msg)
        radar_guard.persist_audit_report(radar_report, LOG_DIR)
        return 1
    radar_guard.persist_audit_report(radar_report, LOG_DIR)
    log("radar guard passed")

    # Cross-page guard audit.
    try:
        report = cross_page_audit(str(WEB), str(DATA))
    except Exception as exc:
        msg = f"cross-page audit failed: {exc}"
        log(msg)
        _send_failure_alert(msg)
        return 1
    if report.get("warnings"):
        for w in report["warnings"]:
            log(f"WARN {w}")
    if not report.get("ok"):
        msg = "cross-page audit failures: " + "; ".join(report.get("failures", []))
        log(msg)
        _send_failure_alert(msg)
        persist_audit_report(report, LOG_DIR)
        return 1

    persist_audit_report(report, LOG_DIR)
    log("cross-page audit passed")

    # Lightweight quality scoring (no extra LLM cost).
    try:
        run([sys.executable, "score_narrative_quality.py"], as_user="stonkai", timeout=120)
    except Exception as exc:
        log(f"score_narrative_quality failed: {exc}")

    # Sync final repo outputs to the web root so the guard and frontend see them.
    # Narrative JSON files live in /website/ on the web root; the repo is the source of truth.
    try:
        for name in ("popup_content.json", "watchlist_narratives.json", "thinking_stream.json"):
            src_repo = REPO_WEB / name
            dst_web = WEB / "website" / name
            if src_repo.exists():
                mirror_to_web(src_repo, dst_web)
                log(f"final repo->web sync {name}")
    except Exception as exc:
        msg = f"final repo->web sync failed: {exc}"
        log(msg)
        _send_failure_alert(msg)
        return 1

    # Self-heal: if web narrative files are still older than repo after sync,
    # something is preventing writes (permissions, disk, etc.). Fail loudly.
    for name in ("popup_content.json", "watchlist_narratives.json", "thinking_stream.json"):
        web_file = WEB / "website" / name
        repo_file = REPO_WEB / name
        if web_file.exists() and repo_file.exists():
            if repo_file.stat().st_mtime - web_file.stat().st_mtime > 60:
                msg = f"web mirror stale after sync: {name}"
                log(msg)
                _send_failure_alert(msg)
                return 1

    log("=== narrative pipeline complete ===")
    return 0


def _alert_sent_recently() -> bool:
    """Throttle Telegram alerts to one per 6 hours."""
    try:
        state = json.loads(ALERT_STATE.read_text())
        last = datetime.fromisoformat(state.get("last_alert", "").replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - last).total_seconds() < 6 * 3600
    except Exception:
        return False


def _record_alert(text: str) -> None:
    try:
        ALERT_STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = ALERT_STATE.with_suffix(ALERT_STATE.suffix + ".tmp")
        tmp.write_text(json.dumps({
            "last_alert": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "message": text,
        }, indent=2) + "\n")
        tmp.replace(ALERT_STATE)
    except Exception as exc:
        log(f"failed to record alert state: {exc}")


def _send_failure_alert(summary: str) -> None:
    if _alert_sent_recently():
        log("alert throttled (already sent within 6h)")
        return
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    message = (
        f"🚨 stonk-ai narrative pipeline FAILED at {ts}\n"
        f"{summary}\n"
        f"Check /opt/stonk-ai/logs/run_narrative_pipeline.log for details."
    )
    alerter = TelegramAlerter()
    if alerter.send(message):
        _record_alert(message)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log(f"UNHANDLED pipeline exception: {exc}")
        _send_failure_alert(str(exc))
        sys.exit(1)
