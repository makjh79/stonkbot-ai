#!/usr/bin/env python3
"""Refresh company_names.json from the same S&P 500 source as the sleeve universe.

Fetches the canonical S&P 500 CSV for ticker -> company names, adds the four
bot defensive ETF names, merges with any existing custom names, and writes the
combined map to repo root and web root so the site watchlist/holdings display
full company names.
"""
from __future__ import annotations

import csv
import io
import json
import os
import sys
from pathlib import Path

import requests

BASE = Path("/opt/stonk-ai")
WEB = Path("/var/www/hedge-fund-website")
NAME_FILE = BASE / "company_names.json"
WEB_NAME_FILE = WEB / "company_names.json"
UNIVERSE_FILE = BASE / "dm_paper" / "ndx_universe.json"
SP500_CSV_URL = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"

ETF_NAMES = {
    "QQQ": "Invesco QQQ Trust",
    "GLD": "SPDR Gold Shares",
    "TLT": "iShares 20+ Year Treasury Bond ETF",
    "SHY": "iShares 1-3 Year Treasury Bond ETF",
}


def main() -> int:
    if os.geteuid() == 0:
        print("ERROR: must not run as root")
        return 1

    # Load current universe
    if not UNIVERSE_FILE.exists():
        print(f"ERROR: universe file not found: {UNIVERSE_FILE}")
        return 1
    universe = json.loads(UNIVERSE_FILE.read_text())
    if not isinstance(universe, list):
        print("ERROR: universe file is not a list")
        return 1
    universe = set(universe)
    universe.update(ETF_NAMES.keys())

    # Fetch S&P 500 names
    print("Fetching S&P 500 CSV for company names...")
    r = requests.get(SP500_CSV_URL, timeout=60)
    r.raise_for_status()
    reader = csv.DictReader(io.StringIO(r.text))
    csv_names = {row["Symbol"].strip(): row["Security"].strip() for row in reader}

    # Load existing names to preserve custom overrides
    existing = {}
    if NAME_FILE.exists():
        try:
            existing = json.loads(NAME_FILE.read_text())
        except Exception as exc:
            print(f"WARNING: could not read existing names: {exc}")

    # Build final map
    names = dict(existing)
    for sym in sorted(universe):
        if sym in names and names[sym]:
            continue
        if sym in ETF_NAMES:
            names[sym] = ETF_NAMES[sym]
        elif sym in csv_names:
            names[sym] = csv_names[sym]
        else:
            print(f"WARNING: no name found for {sym}")

    missing = sorted(universe - set(names))
    print(f"Names: {len(names)} / {len(universe)} universe")
    if missing:
        print(f"Still missing: {len(missing)}: {missing[:20]}")

    # Write repo root
    NAME_FILE.write_text(json.dumps(names, indent=2) + "\n")
    # Write web root
    WEB.mkdir(parents=True, exist_ok=True)
    WEB_NAME_FILE.write_text(json.dumps(names, indent=2) + "\n")
    os.chmod(WEB_NAME_FILE, 0o644)

    print(f"SUCCESS: wrote {len(names)} names to {NAME_FILE} and {WEB_NAME_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
