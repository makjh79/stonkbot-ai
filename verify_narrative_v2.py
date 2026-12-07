#!/usr/bin/env python3
"""Verify dynamic narrative patch prints entry-pillar language."""
import json
import sys
sys.path.insert(0, "/opt/stonk-ai")

from generate_popup_content_narrative_v2 import new_why_on_watchlist, new_what_triggers_buy

with open("/opt/stonk-ai/signals.json") as f:
    signals = json.load(f)["signals"]

picked = []
for s in signals:
    if s["tier"] == "STRONG_NOW" and len([p for p in picked if p["tier"] == "STRONG_NOW"]) < 2:
        picked.append(s)
    elif s["tier"] == "NOW" and len([p for p in picked if p["tier"] == "NOW"]) < 2:
        picked.append(s)
    if len(picked) == 4:
        break

for s in picked:
    sym = s["symbol"]
    tier = s["tier"]
    wd = {"signal_tier": tier}
    why = new_why_on_watchlist(sym, s, wd)
    what = new_what_triggers_buy(sym, s, wd)
    print(f"--- {sym} ({tier}) ---")
    print("WHY:", why)
    print("WHAT:", what)
    print()
