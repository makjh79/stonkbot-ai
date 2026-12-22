#!/usr/bin/env python3
"""Refresh the Bot's sleeve stock universe from a maintained S&P 500 source.

Fetches the canonical S&P 500 constituents CSV, validates that each ticker is
reachable via Alpaca market data, and writes dm_paper/ndx_universe.json only
if the resulting list passes safety thresholds. Keeps a history of changes for
auditability.
"""
from __future__ import annotations

import csv
import io
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

BASE = Path("/opt/stonk-ai")
UNIVERSE_PATH = BASE / "dm_paper" / "ndx_universe.json"
HISTORY_PATH = BASE / "dm_paper" / "universe_history.json"
LOG_PATH = BASE / "logs" / "refresh_sleeve_universe.log"
MIN_UNIVERSE_SIZE = 400
MIN_LIQUID_FRAC = 0.90
MIN_ADV_USD = 5_000_000
SP500_CSV_URL = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"{ts} {msg}"
    print(line)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a") as f:
        f.write(line + "\n")


def load_alpaca_config() -> dict[str, Any]:
    for p in [BASE / "alpaca_config.json", Path("/var/www/hedge-fund-website") / "alpaca_config.json"]:
        if p.exists():
            try:
                return json.loads(p.read_text())
            except Exception:
                pass
    return {
        "api_key": os.getenv("ALPACA_API_KEY"),
        "api_secret": os.getenv("ALPACA_SECRET_KEY"),
        "base_url": os.getenv("ALPACA_BASE_URL", "https://paper-api.alpaca.markets"),
        "data_url": os.getenv("ALPACA_DATA_URL", "https://data.alpaca.markets"),
    }


def fetch_sp500_tickers() -> list[str]:
    log("Fetching S&P 500 constituents CSV...")
    r = requests.get(SP500_CSV_URL, timeout=60)
    r.raise_for_status()
    reader = csv.DictReader(io.StringIO(r.text))
    tickers = sorted({row["Symbol"].strip() for row in reader})
    log(f"CSV returned {len(tickers)} tickers")
    return tickers


def validate_alpaca(tickers: list[str], cfg: dict) -> tuple[list[str], list[str]]:
    data_url = cfg.get("data_url", "https://data.alpaca.markets").rstrip("/")
    api_key = cfg.get("api_key") or cfg.get("APCA_API_KEY_ID")
    api_secret = cfg.get("api_secret") or cfg.get("APCA_API_SECRET_KEY")
    if not api_key or not api_secret:
        raise ValueError("Alpaca credentials missing")

    end = datetime.now(timezone.utc)
    start = end - __import__("datetime").timedelta(days=10)
    start_iso = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    end_iso = end.strftime("%Y-%m-%dT%H:%M:%SZ")

    found = []
    missing = []
    for i in range(0, len(tickers), 100):
        chunk = tickers[i : i + 100]
        syms = ",".join(chunk)
        url = (
            f"{data_url}/v2/stocks/bars?symbols={syms}"
            f"&timeframe=1Day&start={start_iso}&end={end_iso}&limit=10000"
        )
        r = requests.get(
            url,
            headers={
                "APCA-API-KEY-ID": api_key,
                "APCA-API-SECRET-KEY": api_secret,
                "Accept": "application/json",
            },
            timeout=60,
        )
        if r.status_code != 200:
            log(f"Alpaca batch error {r.status_code}: {r.text[:200]}")
            missing.extend(chunk)
            continue
        bars = r.json().get("bars", {})
        for sym in chunk:
            if bars.get(sym):
                found.append(sym)
            else:
                missing.append(sym)
        time.sleep(0.3)
    return found, missing


def load_current_universe() -> list[str]:
    if not UNIVERSE_PATH.exists():
        return []
    try:
        data = json.loads(UNIVERSE_PATH.read_text())
        return data if isinstance(data, list) else []
    except Exception:
        return []


def write_universe(tickers: list[str]) -> None:
    UNIVERSE_PATH.parent.mkdir(parents=True, exist_ok=True)
    UNIVERSE_PATH.write_text(json.dumps(sorted(tickers), indent=2) + "\n")


def record_history(old: list[str], new: list[str]) -> None:
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "size": len(new),
        "added": added,
        "removed": removed,
        "source": SP500_CSV_URL,
    }
    history = []
    if HISTORY_PATH.exists():
        try:
            history = json.loads(HISTORY_PATH.read_text())
        except Exception:
            pass
    history.insert(0, entry)
    HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    HISTORY_PATH.write_text(json.dumps(history[:50], indent=2) + "\n")
    if added or removed:
        log(f"Universe changes: +{len(added)} -{len(removed)}")
        if added[:5]:
            log(f"  added sample: {added[:5]}")
        if removed[:5]:
            log(f"  removed sample: {removed[:5]}")


def main() -> int:
    if os.geteuid() == 0:
        log("ERROR: must not run as root")
        return 1

    cfg = load_alpaca_config()
    try:
        tickers = fetch_sp500_tickers()
    except Exception as exc:
        log(f"ERROR: failed to fetch S&P 500 list: {exc}")
        return 1

    if len(tickers) < MIN_UNIVERSE_SIZE:
        log(f"ERROR: CSV returned only {len(tickers)} tickers; minimum {MIN_UNIVERSE_SIZE}")
        return 1

    found, missing = validate_alpaca(tickers, cfg)
    liquid_frac = len(found) / len(tickers) if tickers else 0
    log(f"Alpaca validation: {len(found)}/{len(tickers)} reachable ({liquid_frac:.1%})")

    if len(found) < MIN_UNIVERSE_SIZE:
        log(f"ERROR: only {len(found)} tickers reachable; minimum {MIN_UNIVERSE_SIZE}")
        return 1
    if liquid_frac < MIN_LIQUID_FRAC:
        log(f"ERROR: liquid fraction {liquid_frac:.1%} below minimum {MIN_LIQUID_FRAC:.1%}")
        return 1

    old = load_current_universe()
    new = sorted(found)
    write_universe(new)
    record_history(old, new)
    log(f"SUCCESS: universe updated to {len(new)} S&P 500 names")
    # Keep company names in lockstep with the universe.
    log("Refreshing company_names.json for new universe...")
    import subprocess
    rc_n = subprocess.run([sys.executable, "refresh_company_names.py"]).returncode
    log(f"refresh_company_names.py exit={rc_n}")
    # Regenerate the GICS sector map used by the site's allocation chart.
    try:
        r = requests.get(SP500_CSV_URL, timeout=60)
        r.raise_for_status()
        reader = csv.DictReader(io.StringIO(r.text))
        sector_map = {row["Symbol"].strip(): row["GICS Sector"].strip() for row in reader}
        sector_map.update({"QQQ": "Broad ETF", "GLD": "Commodities", "TLT": "Bonds", "SHY": "Bonds"})
        for p in [BASE / "sp500_sectors.json", Path("/var/www/hedge-fund-website") / "sp500_sectors.json"]:
            p.write_text(json.dumps(sector_map, indent=2) + "\n")
        log(f"sp500_sectors.json refreshed: {len(sector_map)} symbols")
    except Exception as exc:
        log(f"WARNING: sector map refresh failed: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
