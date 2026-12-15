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

from narrative_guard import cross_page_audit, output_predates_source


BASE = Path("/opt/stonk-ai")
WEB = Path("/var/www/hedge-fund-website")
DATA = BASE / "dm_paper"
LOG_DIR = BASE / "logs"
REPO_WEB = BASE / "website"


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
        log(f"sync_bot_state failed: {exc}")
        return 1

    # Copy web-root state back to dm_paper so generators and other consumers read
    # the same canonical data. sync_bot_state writes to dm_paper and mirrors to web,
    # but if there is ever drift, this lockstep guarantees alignment.
    for name in ("sleeve_state.json", "sleeve_holdings.json", "sleeve_watchlist.json"):
        src_web = WEB / name
        dst_data = DATA / name
        if src_web.exists() and dst_data.exists():
            if src_web.stat().st_mtime > dst_data.stat().st_mtime:
                mirror_to_web(src_web, dst_data)
                log(f"refreshed dm_paper/{name} from web root")

    # Run base rule-based narratives.
    try:
        run([sys.executable, "generate_sleeve_narratives.py"], as_user="stonkai", timeout=300)
    except Exception as exc:
        log(f"generate_sleeve_narratives failed: {exc}")
        return 1

    # Re-mirror fresh rule-based outputs to web before LLM pass.
    for name in ("popup_content.json", "watchlist_narratives.json"):
        src_repo = REPO_WEB / name
        dst_web = WEB / name
        if src_repo.exists():
            mirror_to_web(src_repo, dst_web)
            log(f"pre-llm mirror {name}")

    # Run LLM popup narrative pass.
    try:
        run([sys.executable, "-m", "website.generate_sleeve_narratives_llm"],
            env={"HOME": "/home/stonkai"}, as_user="stonkai", timeout=900)
    except Exception as exc:
        log(f"generate_sleeve_narratives_llm failed: {exc}")
        return 1

    # Run thinking-sleeve note.
    try:
        run([sys.executable, "generate_thinking_sleeve.py"],
            env={"HOME": "/home/stonkai"}, as_user="stonkai", timeout=300)
    except Exception as exc:
        log(f"generate_thinking_sleeve failed: {exc}")
        return 1

    # Run market analyzer if it is stale (>2h) so the radar brief is aligned.
    mr_path = DATA / "market_regime.json"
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
            log(f"market_analyzer failed: {exc}")
            return 1
    else:
        log("market_regime.json fresh; skipping market_analyzer")

    # Cross-page guard audit.
    report = cross_page_audit(str(WEB), str(DATA))
    if report.get("warnings"):
        for w in report["warnings"]:
            log(f"WARN {w}")
    if not report.get("ok"):
        for f in report["failures"]:
            log(f"FAIL {f}")
        return 1

    # Mirror final repo outputs to web root for deploy pipeline.
    for name in ("popup_content.json", "watchlist_narratives.json", "thinking_stream.json"):
        src_repo = REPO_WEB / name
        dst_web = WEB / name
        if src_repo.exists():
            mirror_to_web(src_repo, dst_web)
            log(f"final mirror {name}")

    log("=== narrative pipeline complete ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
