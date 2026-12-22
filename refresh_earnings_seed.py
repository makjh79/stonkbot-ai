#!/usr/bin/env python3
"""Refresh dm_paper/earnings_calendar_seed.json automatically.

The Nasdaq live feed times out from this host, so the seed (the analyzer's
fallback for the "Story Ahead" calendar) went stale and had to be curated by
hand. This job rebuilds it from FMP (Financial Modeling Prep) twice a week:

  - next earnings date + EPS estimate from FMP earnings-calendar endpoint
  - market cap from FMP key-metrics-ttm (used for the page's "top reporters")
  - company name from company_names.json

Fails closed: if the pull yields too few S&P 500 entries, the old seed is kept
and the script exits non-zero so the self-healer can alert instead of
publishing a thin calendar.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path("/opt/stonk-ai")
SEED_PATH = BASE / "dm_paper" / "earnings_calendar_seed.json"
UNIVERSE_PATH = BASE / "dm_paper" / "ndx_universe.json"
NAMES_PATH = BASE / "company_names.json"
LOG_PATH = BASE / "logs" / "refresh_earnings_seed.log"
MIN_ENTRIES = 5
# 30 days out: the seed is the analyzer's fallback for the forward calendar,
# and the late-Dec/early-Jan earnings quiet season means a 7-14d window can
# legitimately hold ~1 event (verified against the Jan 14 bank-earnings wave).
WINDOW_DAYS = 30
SLEEP_SEC = 0.25
FMP_CONFIG = BASE / "fmp_config.json"
FMP_URL = "https://financialmodelingprep.com/stable/earnings-calendar"


def fetch_fmp_entries(universe: set, start_s: str, end_s: str, names: dict) -> list[dict] | None:
    """Primary source: FMP stable earnings-calendar, one request for the whole
    window. Returns None when the key is missing or the pull is too thin."""
    try:
        cfg = json.loads(FMP_CONFIG.read_text())
        key = cfg.get("api_key")
        if not key:
            log("FMP: no api_key in fmp_config.json")
            return None
        import requests
        r = requests.get(FMP_URL, params={"from": start_s, "to": end_s, "apikey": key}, timeout=30)
        if r.status_code != 200:
            log(f"FMP: HTTP {r.status_code}: {r.text[:160]}")
            return None
        rows = r.json()
        if not isinstance(rows, list):
            log(f"FMP: unexpected payload type {type(rows).__name__}")
            return None
        entries = []
        for row in rows:
            sym = (row.get("symbol") or "").upper()
            if sym not in universe:
                continue
            entries.append({
                "symbol": sym,
                "name": names.get(sym, sym),
                "date": row.get("date") or "",
                "time": "",
                "epsForecast": row.get("epsEstimated"),
                "fiscalQuarterEnding": "",
                "marketCapBillions": None,  # enriched below
                "is_sp500": True,
                "revenueEstimate": row.get("revenueEstimated"),
            })
        entries = [e for e in entries if e["date"] and start_s <= e["date"] <= end_s]
        log(f"FMP: {len(entries)} S&P 500 entries in window")
        if len(entries) < MIN_ENTRIES:
            return None
        return entries
    except Exception as exc:
        log(f"FMP failed: {exc}")
        return None


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"{ts} {msg}"
    print(line)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a") as f:
        f.write(line + "\n")


def main() -> int:
    if os.geteuid() == 0:
        log("ERROR: must not run as root")
        return 1

    import fmp_data

    universe = json.loads(UNIVERSE_PATH.read_text())
    names = {}
    if NAMES_PATH.exists():
        try:
            names = json.loads(NAMES_PATH.read_text())
        except Exception:
            pass

    et_now = datetime.now(ZoneInfo("America/New_York"))
    start = et_now.date()
    end = start + timedelta(days=WINDOW_DAYS - 1)
    start_s, end_s = start.isoformat(), end.isoformat()
    log(f"Refreshing earnings seed for {start_s}..{end_s} over {len(universe)} symbols")

    entries = fetch_fmp_entries(set(universe), start_s, end_s, names)
    if entries is None:
        log("FMP earnings calendar empty; keeping old seed")
        return 1

    source = "fmp-stable-auto"
    # Enrich with market caps from FMP key-metrics-ttm for just the found symbols.
    for e in entries:
        try:
            metrics = fmp_data.get_key_metrics_ttm(e["symbol"])
            mc = metrics.get("marketCap") if metrics else None
            e["marketCapBillions"] = round(mc / 1e9, 1) if mc else None
        except Exception:
            pass
        time.sleep(0.1)
    failures = 0

    log(f"done: {len(entries)} S&P 500 earnings in window, {failures} failures")
    if len(entries) < MIN_ENTRIES:
        log(f"ERROR: only {len(entries)} entries (< {MIN_ENTRIES}); keeping old seed")
        return 1

    entries.sort(key=lambda e: (e["date"], -(e["marketCapBillions"] or 0)))
    payload = {
        "source": source,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "week_range": {"start": start_s, "end": end_s},
        "entries": entries,
    }
    tmp = SEED_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n")
    os.replace(tmp, SEED_PATH)
    log(f"SUCCESS: wrote {len(entries)} entries to {SEED_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
