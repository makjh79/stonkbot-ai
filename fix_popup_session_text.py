#!/usr/bin/env python3
"""Fix howItsDoing text in popup_content.json to use {today_pct} placeholders.

The current text contains stale LLM-generated session descriptions that do not
match the actual session moves from sleeve_live_overlay.json. This script:
1. Loads the current popup_content.json
2. Replaces the first sentence of each howItsDoing with a correct template
3. Preserves everything after "It currently ranks" 
4. Writes the fixed file
"""
import json
import re
from pathlib import Path

BASE = Path("/opt/stonk-ai")
WEB = Path("/var/www/hedge-fund-website")

POPUP_FILE = BASE / "website" / "popup_content.json"
OVERLAY_FILE = WEB / "dm_paper" / "sleeve_live_overlay.json"

# Load data
overlay = json.loads(OVERLAY_FILE.read_text()) if OVERLAY_FILE.exists() else {}
popup = json.loads(POPUP_FILE.read_text()) if POPUP_FILE.exists() else {}

holdings = popup.get("holdings", {})

for sym, item in holdings.items():
    if not isinstance(item, dict):
        continue
    
    o = overlay.get(sym, {})
    today_pct = o.get("today_pct")
    session_label = o.get("session_label") or "latest session"
    
    if today_pct is None:
        continue
    
    old_text = item.get("howItsDoing", "")
    
    # Find the boilerplate start "It currently ranks" or "Right now the bot"
    # Everything after that we keep as-is (it has {rank} and sleeve posture)
    rank_idx = old_text.find("It currently ranks")
    if rank_idx == -1:
        rank_idx = old_text.find("Right now the bot is playing defense")
    
    if rank_idx == -1:
        # No boilerplate found - just replace the whole thing
        new_text = f"The stock {{today_pct}} in the {{session_label}} session."
    else:
        after_rank = old_text[rank_idx:].strip()
        new_text = f"The stock {{today_pct}} in the {{session_label}} session. {after_rank}"
    
    item["howItsDoing"] = new_text

# Write back
POPUP_FILE.write_text(json.dumps(popup, indent=2) + "\n", encoding="utf-8")
print(f"[OK] Fixed howItsDoing for {len(holdings)} holdings -> {POPUP_FILE}")
