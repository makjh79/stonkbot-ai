#!/usr/bin/env python3
"""Trigger the narrative pipeline after trades that post-date the last pipeline run.

This wrapper runs the full narrative pipeline once, and only once, after any
rebalance that actually produced trades more recent than the last narrative
pipeline output. It prevents the stale "trades happened but no decision entry"
site-coherence failure that occurs when a mid-day or late-night rebalance falls
between fixed narrative runs.

Rules:
- Read trades_log.json.
- Find trades after the latest narrative output timestamp.
- If such trades exist, wait SETTLE_MINUTES for Alpaca/order state to settle,
  then run the guarded narrative pipeline once.
- State is tracked in /opt/stonk-ai/logs/narrative_trigger_state.json so duplicate
  runs cannot happen.
- It NEVER executes trades; it only generates prose.
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE = Path("/opt/stonk-ai")
DATA = BASE / "dm_paper"
LOG = BASE / "logs"
STATE_FILE = LOG / "narrative_trigger_state.json"
TRADES_FILE = BASE / "trades_log.json"
PIPELINE = BASE / "run_narrative_pipeline.py"
SYNC = BASE / "sync_market_analyzer.sh"

# Run the pipeline this many minutes after the latest post-pipeline trade.
SETTLE_MINUTES = 15


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def load_trades() -> dict:
    try:
        return json.loads(TRADES_FILE.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"__load_error__": str(exc)}


def latest_trade_timestamp(trades: dict) -> str | None:
    items = trades.get("trades", []) or []
    latest = None
    for t in items:
        ts = t.get("timestamp")
        if not ts:
            continue
        if latest is None or str(ts) > latest:
            latest = str(ts)
    return latest


def already_processed(state: dict, trade_ts: str, pipeline_ts: str | None) -> bool:
    """Return True if we already triggered/ran for trades at or after trade_ts."""
    last_processed = state.get("last_processed_trade")
    if last_processed == trade_ts:
        return True
    if pipeline_ts and trade_ts:
        try:
            pt = datetime.fromisoformat(pipeline_ts.replace("Z", "+00:00"))
            tt = datetime.fromisoformat(trade_ts.replace("Z", "+00:00"))
            if pt >= tt:
                return True
        except Exception:
            pass
    return False


def pipeline_last_run() -> str | None:
    """Timestamp of last narrative pipeline output (approx)."""
    for path in (
        BASE / "website" / "thinking_stream.json",
        BASE / "website" / "popup_content.json",
        BASE / "website" / "watchlist_narratives.json",
    ):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            ts = data.get("generated_at") or data.get("timestamp")
            if ts:
                return str(ts)
        except Exception:
            continue
    return None


def run_pipeline() -> int:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["HOME"] = str(Path.home())
    env.setdefault("STONKBOT_LLM_BASE", "https://api.deepinfra.com/v1/openai")
    env.setdefault("STONKBOT_LLM_MODEL", "deepseek-ai/DeepSeek-V4-Flash")
    env.setdefault("STONKBOT_LLM_KEY_FILE", str(BASE / ".secrets" / "deepinfra_narrative.key"))
    try:
        proc = subprocess.run(
            [sys.executable, str(PIPELINE)],
            cwd=str(BASE),
            env=env,
            capture_output=True,
            text=True,
            timeout=600,
        )
        print(f"[PIPELINE] exit={proc.returncode}")
        if proc.returncode != 0:
            print(proc.stderr[-500:], file=sys.stderr)
        return proc.returncode
    except subprocess.TimeoutExpired as exc:
        print(f"[PIPELINE] timeout after 600s", file=sys.stderr)
        return 124
    except Exception as exc:
        print(f"[PIPELINE] exception: {exc}", file=sys.stderr)
        return 1


def run_sync() -> int:
    try:
        proc = subprocess.run(
            ["bash", str(SYNC)],
            cwd=str(BASE),
            capture_output=True,
            text=True,
            timeout=120,
        )
        print(f"[SYNC] exit={proc.returncode}")
        return proc.returncode
    except Exception as exc:
        print(f"[SYNC] exception: {exc}", file=sys.stderr)
        return 1


def main() -> int:
    state = load_state()
    trades = load_trades()
    err = trades.get("__load_error__")
    if err:
        print(f"[SKIP] trades file unreadable: {err}")
        return 0

    trade_ts = latest_trade_timestamp(trades)
    if not trade_ts:
        print("[SKIP] no trades found")
        return 0

    pipeline_ts = pipeline_last_run()
    if already_processed(state, trade_ts, pipeline_ts):
        print(f"[SKIP] latest trade at {trade_ts} already covered by pipeline (pipeline_ts={pipeline_ts})")
        return 0

    # Decide if enough time has passed for trades to settle.
    try:
        trade_dt = datetime.fromisoformat(trade_ts.replace("Z", "+00:00"))
        minutes_since = (datetime.now(timezone.utc) - trade_dt).total_seconds() / 60.0
    except Exception:
        minutes_since = float("inf")

    if minutes_since < SETTLE_MINUTES:
        print(f"[WAIT] latest trade at {trade_ts}, only {minutes_since:.1f}min elapsed (need {SETTLE_MINUTES}min)")
        return 0

    print(f"[TRIGGER] latest trade at {trade_ts} is newer than pipeline ({pipeline_ts}); {minutes_since:.1f}min elapsed -> running narrative pipeline")
    rc = run_pipeline()
    if rc == 0:
        run_sync()
        state["last_processed_trade"] = trade_ts
        state["last_processed_at"] = now_iso()
        save_state(state)
        print("[DONE] pipeline and sync completed")
    else:
        print("[FAIL] pipeline failed, will retry on next invocation")
    return rc


if __name__ == "__main__":
    sys.exit(main())
