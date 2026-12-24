#!/usr/bin/env python3
"""Resolve placeholder templates in popup_content.json for non-JS consumers.

The website's popup_content.json now contains placeholders like {rank},
{today_pct}, and {session_label} so the frontend can substitute live values
from sleeve_live_overlay.json. This script produces a fully-resolved snapshot
for consumers that cannot run JavaScript (e.g. wkhtmltoimage screenshots or
static previews) by reading the latest overlay and substituting the values.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

BASE = Path(os.environ.get("STONKBOT_BOT_DIR", "/opt/stonk-ai"))
DATA_DIR = Path(os.environ.get("STONKBOT_DATA_DIR", BASE / "dm_paper"))
WEB_DIR = Path(os.environ.get("STONKBOT_WEB_DIR", "/var/www/hedge-fund-website"))

TEMPLATE_FILE = WEB_DIR / "popup_content.json"
OVERLAY_FILE = DATA_DIR / "sleeve_live_overlay.json"
RESOLVED_FILE = WEB_DIR / "popup_content.resolved.json"


def load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[WARN] Could not load {path}: {exc}", file=sys.stderr)
        return {}


def resolve_symbol(text: str, overlay: dict, symbol: str) -> str:
    if not isinstance(text, str):
        return text
    o = overlay.get(symbol, {})
    rank = o.get("rank")
    today_pct = o.get("today_pct")
    session_label = o.get("session_label") or "latest session"
    price = o.get("price")

    text = text.replace("{rank}", str(rank) if rank is not None else "—")
    text = text.replace("{today_pct}", f"{today_pct:.2f}" if today_pct is not None else "—")
    text = text.replace("{session_label}", str(session_label))
    text = text.replace("{price}", f"{price:.2f}" if price is not None else "—")
    return text


def resolve_popup(templated: dict, overlay: dict) -> dict:
    resolved = json.loads(json.dumps(templated))  # deep copy
    holdings = resolved.get("holdings", {})
    for sym, item in holdings.items():
        if not isinstance(item, dict):
            continue
        for key in ("howItsDoing", "todays_trade", "sleevePosture", "whyWeOwnIt", "catalyst", "risk"):
            if key in item:
                item[key] = resolve_symbol(item[key], overlay, sym)
        # Also resolve any rank fields stored as templates elsewhere.
        if isinstance(item.get("rank"), str):
            item["rank"] = resolve_symbol(item["rank"], overlay, sym)
    return resolved


def main() -> int:
    templated = load_json(TEMPLATE_FILE)
    overlay = load_json(OVERLAY_FILE)
    if not templated.get("holdings"):
        print("[SKIP] templated popup_content.json missing or empty")
        return 0

    resolved = resolve_popup(templated, overlay)
    tmp = RESOLVED_FILE.with_suffix(RESOLVED_FILE.suffix + ".tmp")
    tmp.write_text(json.dumps(resolved, indent=2) + "\n", encoding="utf-8")
    tmp.replace(RESOLVED_FILE)
    os.chmod(RESOLVED_FILE, 0o644)
    print(f"[OK] resolved popup templates -> {RESOLVED_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
