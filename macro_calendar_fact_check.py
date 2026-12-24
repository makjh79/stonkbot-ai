#!/usr/bin/env python3
"""Fact-check the manually-curated MACRO_CALENDAR against official release rules.

Official schedules (as of Dec 2026):
  - BLS CPI inflation: released ~two weeks after the reference month ends;
    typically the 10th-15th of the following month. We anchor to the second
    Wednesday after the first Monday of the release month (approximation).
  - BLS Nonfarm payrolls: first Friday of the release month.
  - BEA PCE inflation: last business day of the release month (usually Friday).
  - BEA GDP advance: last Thursday of the release month following quarter end.
  - FOMC minutes: Wednesday, two weeks after the FOMC decision.
  - Census retail sales: second or third weekday around the 15th; use second
    Wednesday after the first Monday.

This module can be imported by radar_guard / run_radar_self_heal or run standalone.
Exit 0 = no issues, 1 = fact-check failures found.
"""
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Tuple

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None

BASE = Path("/opt/stonk-ai")

# Federal holidays that move if they fall on a weekend.
HOLIDAY_RULES = [
    ("New Year's Day", 1, 1),
    ("Birthday of Martin Luther King, Jr.", 1, "third_monday"),
    ("Washington's Birthday", 2, "third_monday"),
    ("Memorial Day", 5, "last_monday"),
    ("Juneteenth", 6, 19),
    ("Independence Day", 7, 4),
    ("Labor Day", 9, "first_monday"),
    ("Columbus Day", 10, "second_monday"),
    ("Veterans Day", 11, 11),
    ("Thanksgiving Day", 11, "fourth_thursday"),
    ("Christmas Day", 12, 25),
]


def federal_holiday_dates(year: int) -> set[str]:
    """Return ISO dates of observed US federal holidays for a given year."""
    dates = set()
    for name, month, day_or_rule in HOLIDAY_RULES:
        if isinstance(day_or_rule, int):
            d = date(year, month, day_or_rule)
        elif day_or_rule == "first_monday":
            d = nth_weekday(year, month, 0, 1)
        elif day_or_rule == "second_monday":
            d = nth_weekday(year, month, 0, 2)
        elif day_or_rule == "third_monday":
            d = nth_weekday(year, month, 0, 3)
        elif day_or_rule == "fourth_thursday":
            d = nth_weekday(year, month, 3, 4)
        elif day_or_rule == "last_monday":
            d = last_weekday(year, month, 0)
        else:
            continue
        # Observed on nearest weekday if holiday falls on Sat/Sun.
        if d.weekday() == 5:  # Saturday
            d = d + timedelta(days=2)
        elif d.weekday() == 6:  # Sunday
            d = d + timedelta(days=1)
        dates.add(d.isoformat())
    return dates


def nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """Return nth occurrence of weekday (Mon=0 ... Sun=6) in month/year."""
    first = date(year, month, 1)
    days_to_first = (weekday - first.weekday()) % 7
    return first + timedelta(days=days_to_first + (n - 1) * 7)


def last_weekday(year: int, month: int, weekday: int) -> date:
    """Return last occurrence of weekday in month/year."""
    if month == 12:
        next_month = date(year + 1, 1, 1)
    else:
        next_month = date(year, month + 1, 1)
    last_day = next_month - timedelta(days=1)
    days_back = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=days_back)


def is_weekend_or_holiday(d: date, holidays: set[str]) -> bool:
    return d.weekday() >= 5 or d.isoformat() in holidays


def rule_based_expected(label_lower: str, year: int, month: int, holidays: set[str]) -> Tuple[str, date]:
    """Return (rule_description, expected_date) for a known release type."""
    if "nonfarm" in label_lower or "payroll" in label_lower:
        # BLS payrolls: first Friday of release month; if that Friday is a holiday,
        # BLS historically moves to the NEXT Friday (not the next business day).
        d = nth_weekday(year, month, 4, 1)
        if d.isoformat() in holidays:
            d = d + timedelta(days=7)
        return ("first Friday of release month (or next Friday if holiday)", d)
    if "cpi" in label_lower:
        # BLS CPI: second Wednesday of release month (approx two weeks after ref month).
        d = nth_weekday(year, month, 2, 2)
        while is_weekend_or_holiday(d, holidays):
            d = d + timedelta(days=1)
        return ("second Wednesday of release month", d)
    if "pce" in label_lower and "gdp" not in label_lower:
        # BEA PCE: last business day of release month, usually last Friday.
        d = last_weekday(year, month, 4)
        while is_weekend_or_holiday(d, holidays):
            d = d - timedelta(days=1)
        return ("last Friday/business day of release month", d)
    if "gdp" in label_lower:
        # BEA GDP advance: last Thursday of release month; if holiday or weekend, move backward.
        d = last_weekday(year, month, 3)
        while is_weekend_or_holiday(d, holidays):
            d = d - timedelta(days=1)
        return ("last business Thursday of release month", d)
    if "retail sales" in label_lower:
        # Census retail sales: mid-month, around the 15th; allow +/-2 business days.
        # Anchor to the 15th, stepping to the nearest business day.
        anchor = date(year, month, 15)
        while is_weekend_or_holiday(anchor, holidays):
            anchor = anchor + timedelta(days=1)
        return ("~15th business day of release month", anchor)
    if "fomc minutes" in label_lower:
        # Wednesday two weeks after the prior FOMC decision
        return ("Wednesday two weeks after prior FOMC decision", None)
    return ("unknown", None)


def load_macro_calendar() -> List[Dict]:
    # Import the live MACRO_CALENDAR from market_analyzer.py
    spec = {}  # type: ignore
    code = (BASE / "market_analyzer.py").read_text()
    # Find the MACRO_CALENDAR assignment and exec it in a minimal namespace
    # Find the list literal that follows the MACRO_CALENDAR = assignment.
    # We look for the '=' after the variable name, then the opening '[' of the list.
    start = code.find("MACRO_CALENDAR: List[Dict] = [")
    if start == -1:
        start = code.find("MACRO_CALENDAR = [")
    if start == -1:
        return []
    eq_pos = code.find("=", start)
    bracket_start = code.find("[", eq_pos)
    end_marker = code.find("MACRO_CALENDAR_2026", start)
    if end_marker == -1:
        end_marker = len(code)
    block = code[bracket_start:end_marker]
    depth = 0
    close_idx = None
    for i, ch in enumerate(block):
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                close_idx = i
                break
    if close_idx is None:
        return []
    literal = block[: close_idx + 1]
    # Strip inline comments and replace type-hint Dict with plain dict.
    literal = re.sub(r"#.*", "", literal)
    literal = literal.replace("Dict", "dict")
    ns: Dict = {}
    exec("MACRO_CALENDAR = " + literal, ns)
    return ns.get("MACRO_CALENDAR", [])


def fact_check() -> Tuple[List[str], List[str]]:
    failures: List[str] = []
    warnings: List[str] = []
    calendar = load_macro_calendar()
    if not calendar:
        failures.append("Could not load MACRO_CALENDAR from market_analyzer.py")
        return failures, warnings

    seen_years = {int(e.get("date", "")[:4]) for e in calendar if e.get("date")}
    holidays_by_year = {y: federal_holiday_dates(y) for y in seen_years}

    for entry in calendar:
        d_str = entry.get("date", "")
        label = entry.get("label", "")
        try:
            d = date.fromisoformat(d_str)
        except Exception:
            failures.append(f"Invalid date format: {d_str} ({label})")
            continue
        holidays = holidays_by_year.get(d.year, set())
        if d.weekday() >= 5:
            failures.append(f"{label} {d_str} falls on a weekend")
            continue
        if d.isoformat() in holidays:
            warnings.append(f"{label} {d_str} falls on a federal holiday")
            continue

        rule, expected = rule_based_expected(label.lower(), d.year, d.month, holidays)
        if expected is None:
            continue  # no deterministic rule
        # Allow two business days of slack for official scheduling quirks.
        if abs((d - expected).days) > 2:
            failures.append(
                f"{label} {d_str} does not match {rule} (expected ~{expected.isoformat()})"
            )

    return failures, warnings


def main() -> int:
    failures, warnings = fact_check()
    result = {
        "ok": not failures,
        "failures": failures,
        "warnings": warnings,
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
