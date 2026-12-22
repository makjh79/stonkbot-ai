#!/usr/bin/env python3
"""Refresh dm_paper/earnings_calendar_seed.json automatically.

The Nasdaq live feed times out from this host, so the seed (the analyzer's
fallback for the "Story Ahead" calendar) went stale and had to be curated by
hand. This job rebuilds it from Yahoo Finance (yfinance) once or twice a week:

  - next earnings date + EPS estimate from Ticker.calendar
  - market cap from Ticker.fast_info (used for the page's "top reporters")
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

    import yfinance as yf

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

    entries = []
    failures = 0
    for i, sym in enumerate(universe):
        try:
            # Yahoo uses dashes for share classes: BRK.B -> BRK-B, BF.B -> BF-B
            t = yf.Ticker(sym.replace(".", "-"))
            cal = t.calendar or {}
            dates = cal.get("Earnings Date") or []
            if isinstance(dates, (list, tuple)):
                ed = dates[0] if dates else None
            else:
                ed = dates
            if ed is None:
                continue
            ed_s = ed.isoformat() if hasattr(ed, "isoformat") else str(ed)[:10]
            if not (start_s <= ed_s <= end_s):
                continue
            eps_avg = cal.get("Earnings Average")
            try:
                mc = t.fast_info.get("marketCap")
            except Exception:
                mc = None
            entries.append({
                "symbol": sym,
                "name": names.get(sym, sym),
                "date": ed_s,
                "time": "",
                "epsForecast": (f"{eps_avg:.2f}" if isinstance(eps_avg, (int, float)) else ""),
                "fiscalQuarterEnding": "",
                "marketCapBillions": round(mc / 1e9, 1) if mc else None,
                "is_sp500": True,
            })
        except Exception as exc:
            failures += 1
            if failures <= 5 or failures % 50 == 0:
                log(f"warn: {sym} failed: {exc}")
        time.sleep(SLEEP_SEC)
        if (i + 1) % 100 == 0:
            log(f"progress {i+1}/{len(universe)} — {len(entries)} entries so far")

    log(f"done: {len(entries)} S&P 500 earnings in window, {failures} failures")
    if len(entries) < MIN_ENTRIES:
        log(f"ERROR: only {len(entries)} entries (< {MIN_ENTRIES}); keeping old seed")
        return 1

    entries.sort(key=lambda e: (e["date"], -(e["marketCapBillions"] or 0)))
    payload = {
        "source": "yfinance-weekly-auto",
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
