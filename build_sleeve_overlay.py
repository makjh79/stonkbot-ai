#!/usr/bin/env python3
"""Build a lightweight, symbol-keyed live overlay from sleeve_watchlist.json.

The overlay contains only the fast-moving fields the frontend needs to render
popup and watchlist cards without re-parsing the full sleeve_watchlist.json.
It is cheap to regenerate, so it can run after every watchlist enrichment.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(os.environ.get("STONKBOT_BOT_DIR", "/opt/stonk-ai"))
DATA_DIR = Path(os.environ.get("STONKBOT_DATA_DIR", BASE / "dm_paper"))
WEB_DIR = Path(os.environ.get("STONKBOT_WEB_DIR", "/var/www/hedge-fund-website"))

WATCHLIST_FILE = DATA_DIR / "sleeve_watchlist.json"
OVERLAY_FILE = DATA_DIR / "sleeve_live_overlay.json"
WEB_OVERLAY_FILE = WEB_DIR / "dm_paper" / "sleeve_live_overlay.json"


def load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[WARN] Could not load {path}: {exc}", file=sys.stderr)
        return {}


def build_overlay(watchlist: dict) -> dict:
    overlay: dict[str, dict] = {}
    # If the session is after the US regular close, use the last completed
    # close (from history files) as the "today" reference so the popup says
    # the same thing as the holdings-performance Session column. During the
    # trading day we keep the live snapshot so the site feels current.
    now_utc = datetime.now(timezone.utc)
    use_completed_close = _is_after_us_regular_close(now_utc)

    for item in watchlist.get("watchlist", []):
        if not isinstance(item, dict):
            continue
        sym = item.get("symbol")
        if not sym:
            continue
        indicators = item.get("indicators", {}) or {}
        # Use the Alpaca snapshot price as the single source of truth.
        # The top-level item.price may be stale from an earlier pipeline stage;
        # indicators.price is the latest Alpaca tick. Compute today_pct inline
        # from indicators.price and item.prev_close so the displayed price and
        # the perent always come from the same snapshot.
        price = indicators.get("price") or item.get("price") or 0
        prev_close = item.get("prev_close") or 0
        today_pct = None
        session_label = item.get("session_label")

        if use_completed_close:
            hist = _load_completed_history(sym)
            if hist and len(hist) >= 2:
                latest, prior = hist[-1], hist[-2]
                price = latest["close"]
                prev_close = prior["close"]
                session_label = latest["date"]

        if price and prev_close:
            today_pct = round((price - prev_close) / prev_close * 100, 2)
        elif item.get("change_pct") is not None:
            today_pct = round(float(item["change_pct"]), 2)
        overlay[sym] = {
            "rank": item.get("rank"),
            "prev_rank": item.get("prev_rank"),
            "today_pct": today_pct,
            "price": price,
            "session_label": session_label,
            "momentum_score": item.get("momentum_score") or indicators.get("momentum_score"),
            "confirmation_count": item.get("confirmation_count"),
            "readiness_score": item.get("readiness_score"),
            "gate": item.get("gate"),
            "live_updated_at": item.get("live_updated_at") or datetime.now(timezone.utc).isoformat(),
        }
    return overlay


def _is_after_us_regular_close(now_utc: datetime) -> bool:
    """Return True if US Eastern time is after 16:00 on a trading day or on a weekend/holiday."""
    try:
        import pytz
        et = now_utc.astimezone(pytz.timezone("America/New_York"))
    except Exception:
        # Fallback: UTC-5 (EST) approximation
        from datetime import timedelta
        et = (now_utc - timedelta(hours=5)).astimezone(now_utc.tzinfo)
        et = et.replace(tzinfo=None)
        hour = et.hour + et.minute / 60.0
        return hour >= 16 or et.weekday() >= 5
    hour = et.hour + et.minute / 60.0
    return hour >= 16 or et.weekday() >= 5


def _load_completed_history(symbol: str) -> list[dict]:
    """Read the last two daily closes from the web-root history file."""
    try:
        p = Path("/var/www/hedge-fund-website/history") / f"{symbol}.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        h = data.get("history", [])
        if len(h) < 2:
            return []
        # Make sure the latest bar is from a completed session: if it was
        # written before 16:00 ET, ignore it and use the prior day.
        latest = h[-1]
        mtime = p.stat().st_mtime
        from datetime import datetime
        write_et = datetime.fromtimestamp(mtime, tz=timezone.utc).astimezone()
        try:
            import pytz
            write_et = datetime.fromtimestamp(mtime, tz=pytz.utc).astimezone(pytz.timezone("America/New_York"))
        except Exception:
            pass
        if write_et.hour + write_et.minute / 60.0 < 16:
            return h[:-1]
        return h
    except Exception:
        return []


def mirror_to_web(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    tmp.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    tmp.replace(dst)
    os.chmod(dst, 0o644)


def main() -> int:
    watchlist = load_json(WATCHLIST_FILE)
    if not watchlist.get("watchlist"):
        print("[SKIP] sleeve_watchlist.json missing or empty")
        return 0

    overlay = build_overlay(watchlist)
    OVERLAY_FILE.parent.mkdir(parents=True, exist_ok=True)
    OVERLAY_FILE.write_text(
        json.dumps(overlay, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    mirror_to_web(OVERLAY_FILE, WEB_OVERLAY_FILE)
    print(f"[OK] overlay: {len(overlay)} symbols -> {OVERLAY_FILE} and {WEB_OVERLAY_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
