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
    for item in watchlist.get("watchlist", []):
        if not isinstance(item, dict):
            continue
        sym = item.get("symbol")
        if not sym:
            continue
        indicators = item.get("indicators", {}) or {}
        change_pct = item.get("change_pct")
        if change_pct is None:
            change_pct = base.get("session_change_pct") if isinstance(base := item, dict) else None
        # change_pct in sleeve_watchlist.json is already a percent (written by
        # live_price_updater / enrich_watchlist_with_alpaca). Do NOT multiply
        # again — the old *100 turned +0.93% into "93.00" in popups.
        today_pct = round(float(change_pct), 2) if change_pct is not None else None
        overlay[sym] = {
            "rank": item.get("rank"),
            "prev_rank": item.get("prev_rank"),
            "today_pct": today_pct,
            "price": item.get("price") or indicators.get("price"),
            "session_label": item.get("session_label"),
            "momentum_score": item.get("momentum_score") or indicators.get("momentum_score"),
            "confirmation_count": item.get("confirmation_count"),
            "readiness_score": item.get("readiness_score"),
            "gate": item.get("gate"),
            "live_updated_at": item.get("live_updated_at") or datetime.now(timezone.utc).isoformat(),
        }
    return overlay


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
