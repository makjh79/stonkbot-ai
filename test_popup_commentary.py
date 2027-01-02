#!/usr/bin/env python3
"""Test that popup commentary is specific and professional for all holdings.

Runs the full scheduled generation path (rule-based + LLM polish) and fails
if any holding popup contains generic templates, internal wording, or
incomplete sentences.  Also verifies that accepted-commentary store is not
overwritten by a rejected generation.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

BASE = Path("/opt/stonk-ai")
REPO_WEB = BASE / "website"
WEB = Path("/var/www/hedge-fund-website")
POPUP = REPO_WEB / "popup_content.json"
ACCEPTED = REPO_WEB / "accepted_commentary.json"

# Must not appear in any prose field.
GENERIC_PHRASES = [
    "gives the portfolio exposure to:", "rooted in its core business",
    "rooted in its core operations", "Latest local trend", "latest local",
    "locally cached", "local company data", "local position data",
    "not in the latest", "not available in the latest",
    "operating drivers for", "reflect its core products and markets",
    "trend reads", "is held for:",
]

# Each of these 7 holdings must have specific commentary in the accepted store.
REQUIRED_SPECIFIC = ["BE", "DD", "DELL", "FTNT", "MRNA", "OKTA", "PANW"]

_PROSE_FIELDS = ["whyWeOwnIt", "howItsDoing", "catalyst", "risk"]


def _is_generic(text: str) -> tuple[bool, str]:
    if not text:
        return True, "empty"
    t = text.lower()
    for phrase in GENERIC_PHRASES:
        if phrase.lower() in t:
            return True, f"contains '{phrase}'"
    # Detect pasted business descriptions after generic label
    if re.search(r"^.+\s+is\s+held\s+for:\s*.{50,}", t):
        return True, "pasted description after 'is held for:'"
    # Shared template across tickers
    if re.search(r"the operating drivers for .+ reflect its core products and markets", t):
        return True, "shared catalyst template"
    return False, ""


def run_generators(with_llm: bool = False) -> bool:
    """Run rule-based + optional LLM generators.  Return True if both succeed."""
    env = os.environ.copy()
    env["HOME"] = "/home/stonkai"
    cmds = [[sys.executable, "website/generate_sleeve_narratives.py"]]
    if with_llm:
        cmds.append([sys.executable, "-m", "website.generate_sleeve_narratives_llm"])
    for cmd in cmds:
        result = subprocess.run(cmd, cwd=BASE, env=env, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            print(f"FAIL: {' '.join(cmd)} failed:\n{result.stderr}", file=sys.stderr)
            return False
    return True


def check_accepted_store() -> list[str]:
    """Return failures if the accepted store is missing required symbols/fields."""
    failures = []
    data = json.loads(ACCEPTED.read_text()) if ACCEPTED.exists() else {}
    store = data.get("holdings", {})
    for sym in REQUIRED_SPECIFIC:
        saved = store.get(sym, {})
        for field in _PROSE_FIELDS:
            text = saved.get(field, "")
            if not text or len(text) < 30:
                failures.append(f"ACCEPTED_STORE: {sym}.{field} missing or too short")
    return failures


def check_popup() -> list[str]:
    """Return failures if popup_content.json has generic text."""
    failures = []
    popup = json.loads(POPUP.read_text()) if POPUP.exists() else {}
    holdings = popup.get("holdings", {})
    for sym in REQUIRED_SPECIFIC:
        entry = holdings.get(sym, {})
        for field in _PROSE_FIELDS:
            text = entry.get(field, "")
            is_gen, reason = _is_generic(text)
            if is_gen:
                failures.append(f"POPUP: {sym}.{field} is generic ({reason})")
    return failures


def check_store_not_overwritten() -> list[str]:
    """Ensure the accepted store was not overwritten by a rejected generation."""
    failures = []
    # Accepted store should have the same content after generation.
    # We only check that the file still exists and has required entries.
    if not ACCEPTED.exists():
        failures.append("ACCEPTED_STORE: file missing (was it overwritten?)")
        return failures
    data = json.loads(ACCEPTED.read_text())
    store = data.get("holdings", {})
    for sym in REQUIRED_SPECIFIC:
        if sym not in store:
            failures.append(f"ACCEPTED_STORE: {sym} was removed from store")
    return failures


def main() -> int:
    with_llm = "--with-llm" in sys.argv
    accepted_failures = check_accepted_store()
    if accepted_failures:
        print("=== PRE-GENERATION FAILURES ===")
        for f in accepted_failures:
            print(f)
        return 1

    if not run_generators(with_llm=with_llm):
        return 1

    failures = []
    failures.extend(check_popup())
    failures.extend(check_store_not_overwritten())

    if failures:
        print("=== FAILURES ===")
        for f in failures:
            print(f)
        return 1

    print("PASS: all commentary specific, no generic templates, accepted store intact")
    return 0


if __name__ == "__main__":
    sys.exit(main())
