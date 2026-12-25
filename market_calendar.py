#!/usr/bin/env python3
"""NYSE / US equity market calendar helper.

Provides a single source of truth for whether the US equity market is open on a
given date, including observed holidays, Good Friday, and partial holidays.

The cron layer uses the CLI `market_calendar.py --is-open <YYYY-MM-DD>` (exit 0
when open, exit 1 when closed) so trading jobs can short-circuit on holidays.
Python code should use `is_trading_day(date)` and `next_trading_day(date)`.
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, timedelta
from typing import Iterable, List, Optional

# Correct NYSE full-day closures.
# Good Friday is always closed. Independence Day: closed when observed Fri if Jul 4 Sat
# or Mon if Jul 4 Sun. Veterans Day and Columbus Day are NOT NYSE holidays.
_MARKET_HOLIDAYS = {
    "2025-01-01",  # New Year's Day
    "2025-01-20",  # MLK Jr. Day
    "2025-02-17",  # Presidents' Day
    "2025-04-18",  # Good Friday
    "2025-05-26",  # Memorial Day
    "2025-06-19",  # Juneteenth
    "2025-07-04",  # Independence Day
    "2025-09-01",  # Labor Day
    "2025-11-27",  # Thanksgiving
    "2025-12-25",  # Christmas
    "2026-01-01",  # New Year's Day
    "2026-01-19",  # MLK Jr. Day
    "2026-02-16",  # Presidents' Day
    "2026-04-03",  # Good Friday
    "2026-05-25",  # Memorial Day
    "2026-06-19",  # Juneteenth
    "2026-07-03",  # Independence Day (observed, Jul 4 is Saturday)
    "2026-09-07",  # Labor Day
    "2026-11-26",  # Thanksgiving
    "2026-12-25",  # Christmas
    "2027-01-01",  # New Year's Day
    "2027-01-18",  # MLK Jr. Day
    "2027-02-15",  # Presidents' Day
    "2027-03-26",  # Good Friday
    "2027-05-31",  # Memorial Day
    "2027-06-18",  # Juneteenth (observed, Jun 19 is Saturday)
    "2027-07-05",  # Independence Day (observed, Jul 4 is Sunday)
    "2027-09-06",  # Labor Day
    "2027-11-25",  # Thanksgiving
    "2027-12-24",  # Christmas (observed, Dec 25 is Saturday)
    "2028-01-17",  # MLK Jr. Day
    "2028-02-21",  # Presidents' Day
    "2028-04-14",  # Good Friday
    "2028-05-29",  # Memorial Day
    "2028-06-19",  # Juneteenth
    "2028-07-04",  # Independence Day
    "2028-09-04",  # Labor Day
    "2028-11-23",  # Thanksgiving
    "2028-12-25",  # Christmas
    "2029-01-01",  # New Year's Day
    "2029-01-15",  # MLK Jr. Day
    "2029-02-19",  # Presidents' Day
    "2029-03-30",  # Good Friday
    "2029-05-28",  # Memorial Day
    "2029-06-19",  # Juneteenth
    "2029-07-04",  # Independence Day
    "2029-09-03",  # Labor Day
    "2029-11-22",  # Thanksgiving
    "2029-12-25",  # Christmas
    "2030-01-01",  # New Year's Day
    "2030-01-21",  # MLK Jr. Day
    "2030-02-18",  # Presidents' Day
    "2030-04-19",  # Good Friday
    "2030-05-27",  # Memorial Day
    "2030-06-19",  # Juneteenth
    "2030-07-04",  # Independence Day
    "2030-09-02",  # Labor Day
    "2030-11-28",  # Thanksgiving
    "2030-12-25",  # Christmas
}

# NYSE early closes (regular session ends at 13:00 ET).
_EARLY_CLOSES = {
    "2025-07-03",  # Day before Independence Day
    "2025-11-28",  # Day after Thanksgiving
    "2025-12-24",  # Christmas Eve
    "2026-07-02",  # Day before observed Independence Day
    "2026-11-27",  # Day after Thanksgiving
    "2026-12-24",  # Christmas Eve
    "2027-07-02",  # Day before observed Independence Day
    "2027-11-26",  # Day after Thanksgiving
    "2027-12-24",  # Christmas Eve (also observed holiday)
    "2028-07-03",  # Day before Independence Day
    "2028-11-24",  # Day after Thanksgiving
    "2028-12-24",  # Christmas Eve
    "2029-07-03",  # Day before Independence Day
    "2029-11-23",  # Day after Thanksgiving
    "2029-12-24",  # Christmas Eve
    "2030-07-03",  # Day before Independence Day
    "2030-11-29",  # Day after Thanksgiving
    "2030-12-24",  # Christmas Eve
}


def _to_date(d: Optional[date | datetime | str]) -> date:
    if d is None:
        return datetime.now().date()
    if isinstance(d, datetime):
        return d.date()
    if isinstance(d, date):
        return d
    if isinstance(d, str):
        return date.fromisoformat(d.strip())
    raise TypeError(f"Expected date/datetime/str, got {type(d)}")


def is_trading_day(d: Optional[date | datetime | str] = None) -> bool:
    """Return True if the NYSE has a regular or partial session on date d."""
    d = _to_date(d)
    return d.weekday() < 5 and d.isoformat() not in _MARKET_HOLIDAYS


def is_early_close(d: Optional[date | datetime | str] = None) -> bool:
    """Return True if date d is an early-close day."""
    d = _to_date(d)
    return d.isoformat() in _EARLY_CLOSES


def previous_trading_day(d: Optional[date | datetime | str] = None) -> date:
    d = _to_date(d)
    candidate = d - timedelta(days=1)
    while not is_trading_day(candidate):
        candidate -= timedelta(days=1)
    return candidate


def next_trading_day(d: Optional[date | datetime | str] = None) -> date:
    d = _to_date(d)
    candidate = d + timedelta(days=1)
    while not is_trading_day(candidate):
        candidate += timedelta(days=1)
    return candidate


def trading_days_in_range(start: date | str, end: date | str, inclusive: bool = True) -> List[date]:
    """Return sorted list of trading days between start and end."""
    s = _to_date(start)
    e = _to_date(end)
    if s > e:
        raise ValueError("start must be <= end")
    if not inclusive:
        e -= timedelta(days=1)
    days: List[date] = []
    cur = s
    while cur <= e:
        if is_trading_day(cur):
            days.append(cur)
        cur += timedelta(days=1)
    return days


# Human-readable names for the full-day closures (used by the site's holiday cards).
_HOLIDAY_NAMES = {
    "2025-01-01": "New Year's Day", "2025-01-20": "MLK Jr. Day", "2025-02-17": "Presidents' Day",
    "2025-04-18": "Good Friday", "2025-05-26": "Memorial Day", "2025-06-19": "Juneteenth",
    "2025-07-04": "Independence Day", "2025-09-01": "Labor Day", "2025-11-27": "Thanksgiving",
    "2025-12-25": "Christmas",
    "2026-01-01": "New Year's Day", "2026-01-19": "MLK Jr. Day", "2026-02-16": "Presidents' Day",
    "2026-04-03": "Good Friday", "2026-05-25": "Memorial Day", "2026-06-19": "Juneteenth",
    "2026-07-03": "Independence Day (observed)", "2026-09-07": "Labor Day",
    "2026-11-26": "Thanksgiving", "2026-12-25": "Christmas",
    "2027-01-01": "New Year's Day", "2027-01-18": "MLK Jr. Day", "2027-02-15": "Presidents' Day",
    "2027-03-26": "Good Friday", "2027-05-31": "Memorial Day", "2027-06-18": "Juneteenth (observed)",
    "2027-07-05": "Independence Day (observed)", "2027-09-06": "Labor Day",
    "2027-11-25": "Thanksgiving", "2027-12-24": "Christmas (observed)",
    "2028-01-17": "MLK Jr. Day", "2028-02-21": "Presidents' Day", "2028-04-14": "Good Friday",
    "2028-05-29": "Memorial Day", "2028-06-19": "Juneteenth", "2028-07-04": "Independence Day",
    "2028-09-04": "Labor Day", "2028-11-23": "Thanksgiving", "2028-12-25": "Christmas",
    "2029-01-01": "New Year's Day", "2029-01-15": "MLK Jr. Day", "2029-02-19": "Presidents' Day",
    "2029-03-30": "Good Friday", "2029-05-28": "Memorial Day", "2029-06-19": "Juneteenth",
    "2029-07-04": "Independence Day", "2029-09-03": "Labor Day",
    "2029-11-22": "Thanksgiving", "2029-12-25": "Christmas",
    "2030-01-01": "New Year's Day", "2030-01-21": "MLK Jr. Day", "2030-02-18": "Presidents' Day",
    "2030-04-19": "Good Friday", "2030-05-27": "Memorial Day", "2030-06-19": "Juneteenth",
    "2030-07-04": "Independence Day", "2030-09-02": "Labor Day",
    "2030-11-28": "Thanksgiving", "2030-12-25": "Christmas",
}


def holiday_name(d: Optional[date | datetime | str]) -> Optional[str]:
    """Return the human-readable name of the holiday on date d, or None."""
    return _HOLIDAY_NAMES.get(_to_date(d).isoformat())


def cli() -> int:
    parser = argparse.ArgumentParser(description="NYSE market calendar CLI")
    parser.add_argument("--write-json", metavar="PATH", help="Write holidays+names+early closes as JSON for the frontend")
    parser.add_argument("--is-open", metavar="DATE", help="Exit 0 if DATE (YYYY-MM-DD) is a trading day")
    parser.add_argument("--is-early-close", metavar="DATE", help="Exit 0 if DATE is an early-close day")
    parser.add_argument("--next", metavar="DATE", help="Print next trading day after DATE")
    parser.add_argument("--prev", metavar="DATE", help="Print previous trading day before DATE")
    parser.add_argument("--list-holidays", metavar="YEAR", type=int, help="Print all market holidays for YEAR")
    parser.add_argument("--today-is-open", action="store_true", help="Exit 0 if today is a trading day")
    args = parser.parse_args()

    if args.today_is_open:
        return 0 if is_trading_day() else 1
    if args.is_open:
        return 0 if is_trading_day(args.is_open) else 1
    if args.is_early_close:
        return 0 if is_early_close(args.is_early_close) else 1
    if args.next:
        print(next_trading_day(args.next).isoformat())
        return 0
    if args.prev:
        print(previous_trading_day(args.prev).isoformat())
        return 0
    if args.list_holidays:
        year = str(args.list_holidays)
        holidays = sorted(h for h in _MARKET_HOLIDAYS if h.startswith(year))
        print("\n".join(holidays))
        return 0
    if args.write_json:
        import json
        from pathlib import Path
        payload = {
            "holidays": {h: _HOLIDAY_NAMES.get(h, "Market holiday") for h in sorted(_MARKET_HOLIDAYS)},
            "early_closes": sorted(_EARLY_CLOSES),
            "generated": datetime.now().isoformat(),
        }
        p = Path(args.write_json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload, indent=1) + "\n")
        print(f"wrote {p} ({len(payload['holidays'])} holidays)")
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(cli())
