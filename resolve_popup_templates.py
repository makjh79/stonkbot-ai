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


# Duplication guard: some LLM passages mix the placeholder with a stale
# hardcoded percent ("Today's {today_pct} gain of 1.23%"). Drop the literal.
_DUP_PCT_RE = re.compile(
    r"\{today_pct\}(\s+(?:gain|decline|move|rise|drop|increase|decrease|slide|pullback))?"
    r"\s+of\s+-?\d+\.?\d*%",
    re.IGNORECASE,
)

# Strip hardcoded session-move percentages that should be {today_pct}.
_SESSION_PCT_RE = re.compile(
    r"(gained|rose|advanced|declined|fell|dropped|slipped|increased|decreased|moved|added|lost)\s+([+-]?\d+\.?\d*)%\s+(in|during|over)\s+(the\s+)?latest\s+session",
    re.IGNORECASE,
)


def resolve_symbol(text: str, overlay: dict, symbol: str) -> str:
    if not isinstance(text, str):
        return text
    o = overlay.get(symbol, {})
    rank = o.get("rank")
    today_pct = o.get("today_pct")
    session_label = o.get("session_label") or "latest session"
    # Direct part parsing for ISO dates — never use datetime, which shifts
    # east-of-UTC visitors back one day when the time is after midnight UTC.
    if isinstance(session_label, str) and re.match(r'^\d{4}-\d{2}-\d{2}$', session_label):
        month_names = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec']
        y, m, d = session_label.split('-')
        session_label = f"{month_names[int(m) - 1]} {int(d)} session"
    price = o.get("price")

    text = _DUP_PCT_RE.sub(lambda m: "{today_pct}" + (m.group(1) or ""), text)
    text = _SESSION_PCT_RE.sub("{today_pct} in the latest session", text)
    text = text.replace("{rank}", str(rank) if rank is not None else "—")
    # today_pct is already a percent in the overlay; always render with % sign,
    # and tolerate the template carrying its own % ("{today_pct}%").
    pct_str = f"{today_pct:.2f}%" if today_pct is not None else "—"
    text = re.sub(r"\{today_pct\}%?", pct_str, text)
    text = text.replace("{session_label}", str(session_label))
    text = text.replace("{price}", f"{price:.2f}" if price is not None else "—")

    # 0. If {today_pct} resolved to "—" and the sentence is "The stock — in the latest session...",
    #    rephrase to a graceful fallback with the session label.
    text = re.sub(
        r"(The\s+stock\s+)—\s+in\s+the\s+latest\s+session",
        lambda m: f"{m.group(1)}has no live session data available in the {session_label}",
        text,
    )

    # Grammar post-processing (must run after all {today_pct} substitutions)
    # 1. "saw a -2.63% decline" -> "saw a 2.63% decline"
    text = re.sub(
        r"([+-]?\d+\.?\d+)%\s+(decline)",
        lambda m: f"{abs(float(m.group(1))):.2f}% {m.group(2)}",
        text,
        flags=re.IGNORECASE,
    )
    # 2. "The stock 4.99% in..." -> "The stock rose 4.99% in..."
    #    "The stock -2.63% in..." -> "The stock fell 2.63% in..."
    text = re.sub(
        r"(The\s+stock\s+)([+-]?\d+\.?\d+%)",
        lambda m: f"{m.group(1)}{'rose' if float(m.group(2).replace('%', '')) >= 0 else 'fell'} {abs(float(m.group(2).replace('%', ''))):.2f}%",
        text,
        flags=re.IGNORECASE,
    )
    # 3. Direction words followed by negative pct: "fell -1.01%" -> "fell 1.01%"
    text = re.sub(
        r"(fell|slipped|eased|declined|dropped|lost|down|off)\s+([+-]?)(\d+\.?\d*)(%)",
        lambda m: f"{m.group(1)} {m.group(3)}{m.group(4)}",
        text,
        flags=re.IGNORECASE,
    )
    return text


def resolve_popup(templated: dict, overlay: dict) -> dict:
    resolved = json.loads(json.dumps(templated))  # deep copy
    holdings = resolved.get("holdings", {})
    for sym, item in holdings.items():
        if not isinstance(item, dict):
            continue
        # Merge overlay with item's own session_change_pct as today_pct fallback.
        o = overlay.get(sym, {})
        merged_overlay = dict(o)
        if merged_overlay.get("today_pct") is None and item.get("session_change_pct") is not None:
            merged_overlay["today_pct"] = item["session_change_pct"]
        for key in ("howItsDoing", "todays_trade", "sleevePosture", "whyWeOwnIt", "catalyst", "risk"):
            if key in item:
                item[key] = resolve_symbol(item[key], {sym: merged_overlay}, sym)
        # Also resolve any rank fields stored as templates elsewhere.
        if isinstance(item.get("rank"), str):
            item["rank"] = resolve_symbol(item["rank"], {sym: merged_overlay}, sym)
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
