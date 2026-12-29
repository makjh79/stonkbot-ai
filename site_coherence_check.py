#!/usr/bin/env python3
"""Site coherence check — verify the public site tells the truth.

Freshness checks alone don't catch the failure modes seen on 2026-12-12:
generators crashing silently, files clobbered by the wrong process, rounded-away
fractional trades, ranks stripped from holdings, and strategy text that doesn't
match the engine. This check asserts the actual invariants.

Exit 0 = coherent, 1 = violations found. Prints a one-line summary per check.
Writes website/coherence_status.json for the health dashboard.
"""
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(os.environ.get("STONKBOT_DATA_DIR", "/opt/stonk-ai"))
WEB = Path(os.environ.get("STONKBOT_WEB_DIR", "/var/www/hedge-fund-website"))
REPO_WEB = BASE / "website"

FAILURES: list[str] = []
WARNINGS: list[str] = []
CHECKED: list[str] = []


def load(path: Path):
    try:
        return json.loads(path.read_text())
    except Exception as e:
        return {"__load_error__": str(e)}


def age_hours(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
    except Exception:
        return None


def ok(name: str, detail: str = ""):
    CHECKED.append(f"OK   {name} {detail}")


def fail(name: str, detail: str):
    FAILURES.append(f"{name}: {detail}")


def warn(name: str, detail: str):
    WARNINGS.append(f"{name}: {detail}")


def items_of(container):
    if isinstance(container, dict):
        return list(container.values())
    return container or []


def outgoing_today() -> set:
    """Symbols scheduled to exit at the next rebalance.

    A holding that is outgoing may legitimately have no momentum rank for the
    day (out of the trading universe or below the scan window) — it is being
    sold precisely because it no longer qualifies. Exempt those names from the
    rank-required checks; they stop being holdings once the rebalance executes.
    """
    sig = load(BASE / "dm_paper" / "sleeve_rebalance_signal.json")
    if sig.get("__load_error__"):
        return set()
    return set(sig.get("outgoing") or [])


def check_watchlist_is_sleeve_owned():
    """The sleeve engine must be the writer; holdings must be ranked."""
    w = load(BASE / "dm_paper" / "sleeve_watchlist.json")
    if w.get("__load_error__"):
        return fail("sleeve_watchlist", f"unreadable: {w['__load_error__']}")
    if w.get("source") != "sleeve":
        return fail("sleeve_watchlist", f"source={w.get('source')!r} — foreign writer still active")
    state = load(BASE / "dm_paper" / "sleeve_state.json")
    holdings = [s for s in (state.get("holdings") or {}) if s != "CASH"]
    ranks = {i.get("symbol"): i.get("rank") for i in w.get("watchlist", [])}
    outgoing = outgoing_today()
    missing = [s for s in holdings if s != "SHY" and not ranks.get(s) and s not in outgoing]
    if missing:
        fail("sleeve_watchlist", f"holdings without a verified rank: {', '.join(missing)}")
    else:
        exempt = [s for s in holdings if s != "SHY" and not ranks.get(s)]
        note = f" ({len(exempt)} outgoing exempt: {', '.join(sorted(exempt))})" if exempt else ""
        ok("sleeve_watchlist", f"source=sleeve, {len(holdings) - 1} ranked holdings + SHY{note}")


def check_trades_log_fractional():
    t = load(BASE / "trades_log.json")
    trades = t.get("trades", [])
    zeros = [r for r in trades if float(r.get("qty") or 0) == 0 and float(r.get("total_value") or 0) > 0]
    if zeros:
        fail("trades_log", f"{len(zeros)} entries with qty=0 but nonzero value (integer rounding is back)")
    else:
        ok("trades_log", f"{len(trades)} entries, all fractional-safe")
    stale_0pct = [r for r in trades if "(0% of position)" in (r.get("rationale") or "")]
    if stale_0pct:
        warn("trades_log", f"{len(stale_0pct)} legacy '0% of position' rationale strings remain (historical)")


def check_thinking_stream():
    d = load(REPO_WEB / "thinking_stream.json")
    if d.get("__load_error__"):
        return fail("thinking_stream", f"unreadable: {d['__load_error__']}")
    age = age_hours(d.get("generated_at"))
    if age is None or age > 30:
        return fail("thinking_stream", f"stale — generated_at={d.get('generated_at')} ({age and round(age, 1)}h ago); generator likely crashing")
    entries = d.get("entries", [])
    # decision entries must exist for every recent day that had trades
    t = load(BASE / "trades_log.json").get("trades", [])
    trade_days = {}
    for r in t[-60:]:
        day = (r.get("timestamp") or "")[:10]
        if day >= "2026-12-06":  # sleeve era start
            trade_days[day] = trade_days.get(day, 0) + 1
    have = {e.get("id") for e in entries if e.get("type") == "decision"}
    missing = [d2 for d2 in trade_days if f"decision-{d2}" not in have]
    if missing:
        fail("thinking_stream", f"trades happened but no decision entry: {', '.join(sorted(missing))}")
    else:
        ok("thinking_stream", f"fresh ({round(age, 1)}h), decisions cover {len(trade_days)} recent trade days")
    # leaderboard narration ban
    bad = [e["id"] for e in entries[:10]
           if e.get("type") == "digest" and re.search(r"climbed \d+|\b5→2\b|spots? from the", e.get("text", ""))]
    if bad:
        warn("thinking_stream", f"leaderboard phrasing in digests: {', '.join(bad)}")


def check_popups():
    d = load(WEB / "popup_content.json")
    if d.get("__load_error__"):
        return fail("popup_content", f"unreadable: {d['__load_error__']}")
    age = age_hours(d.get("timestamp"))
    if age is None or age > 30:
        fail("popup_content", f"stale ({age and round(age, 1)}h)")
    holdings = items_of(d.get("holdings"))
    outgoing = outgoing_today()
    no_rank = []
    zero_shares = []
    for e in holdings:
        sym = e.get("symbol")
        if sym in outgoing:
            continue  # exiting at next rebalance; rank line legitimately absent
        hid = e.get("howItsDoing") or ""
        if sym == "SHY":
            if "not part of the momentum screen" not in hid:
                no_rank.append(sym)
        elif "momentum-strength screen" not in hid:
            no_rank.append(sym)
        tt = e.get("todays_trade") or ""
        if re.search(r"(?:^|\s)0 shares\b", tt) or " (0% of position)" in tt:
            zero_shares.append(sym)
    if no_rank:
        fail("popup_content", f"holdings missing strength-rank line: {', '.join(no_rank)}")
    elif holdings:
        ok("popup_content", f"{len(holdings)} holdings, all with verified rank line")
    if zero_shares:
        fail("popup_content", f"'0 shares / 0% of position' text leaked: {', '.join(zero_shares)}")

    w = load(WEB / "watchlist_narratives.json")
    wlen = len(items_of(w.get("narratives")))
    if wlen < 10:
        fail("watchlist_narratives", f"only {wlen} entries")
    else:
        ok("watchlist_narratives", f"{wlen} entries")


def check_regime_feed():
    r = load(BASE / "dm_paper" / "market_regime.json")
    if r.get("__load_error__"):
        return fail("market_regime", f"unreadable: {r['__load_error__']}")
    age = age_hours(r.get("timestamp"))
    if age is None or age > 30:
        fail("market_regime", f"stale ({age and round(age, 1)}h)")
        return
    comp = r.get("components") or {}
    credit = (comp.get("credit") or {}).get("source")
    if not credit:
        warn("market_regime", "credit component has no source (FRED fallback?)")
    else:
        ok("market_regime", f"fresh ({round(age, 1)}h), credit source={credit}")


def check_signal_consistency():
    """Published entry/exit rules must match engine behavior: a holding ranked
    9-12 must NOT be queued for exit; a non-holding ranked >8 must NOT be queued
    for entry; incoming tickers must exist in the watchlist; watchlist source
    must be the sleeve engine."""
    sig = load(BASE / "dm_paper" / "sleeve_rebalance_signal.json")
    w = load(BASE / "dm_paper" / "sleeve_watchlist.json")
    if w.get("source") != "sleeve":
        fail("signal_consistency", f"sleeve_watchlist source={w.get('source')!r} (expected sleeve)")
        return
    ranks = {i.get("symbol"): i.get("rank") for i in w.get("watchlist", [])}

    # Universe-size guard: the watchlist must be large enough to cover the
    # S&P 500 sleeve universe; a short list indicates a regression.
    wl_len = len(w.get("watchlist", []))
    if wl_len < 25:
        fail("signal_consistency", f"sleeve_watchlist has only {wl_len} entries (universe regression)")
        return

    forced = {item[0] if isinstance(item, (list, tuple)) else item
              for item in (sig.get("forced_exits") or [])}
    problems = []
    for s in sig.get("outgoing") or []:
        if s in ("SHY", "QQQ", "GLD", "TLT"):
            continue
        if s in forced:
            continue
        r = ranks.get(s)
        if r and r <= 12:
            problems.append(f"outgoing {s} at rank {r} (retention line is 12)")
    for s in sig.get("incoming") or []:
        r = ranks.get(s)
        if r is None:
            problems.append(f"incoming {s} not in sleeve_watchlist")
        elif r > 8:
            problems.append(f"incoming {s} at rank {r} (entry line is 8)")
    if problems:
        fail("signal_consistency", "; ".join(problems))
    else:
        ok("signal_consistency", f"incoming={sig.get('incoming')}, outgoing={sig.get('outgoing')} respect 8/12")


def check_hygiene():
    log = BASE / "logs" / "watchlist_rotation.log"
    if log.exists():
        mb = log.stat().st_size / 1e6
        if mb > 150:
            warn("hygiene", f"watchlist_rotation.log is {mb:.0f}MB — logrotate missing")
        else:
            ok("hygiene", f"watchlist_rotation.log {mb:.0f}MB")


def check_sleeve_universe():
    """The sleeve universe file must exist and contain the expected ~500
    liquid S&P 500 names. A shrunken universe makes the site copy untrue and can
    silently backfill low-conviction names."""
    p = BASE / "dm_paper" / "ndx_universe.json"
    if not p.exists():
        return fail("sleeve_universe", "dm_paper/ndx_universe.json is missing")
    try:
        universe = json.loads(p.read_text())
        if not isinstance(universe, list):
            return fail("sleeve_universe", f"ndx_universe.json is not a list: {type(universe)}")
        size = len(universe)
        if size < 400:
            fail("sleeve_universe", f"only {size} names (expected ~500 S&P 500)")
        else:
            ok("sleeve_universe", f"{size} names in dm_paper/ndx_universe.json")
    except Exception as exc:
        fail("sleeve_universe", f"could not read universe file: {exc}")


def check_company_names():
    """company_names.json must cover the full sleeve universe so watchlist and
    holdings cards render full names instead of bare tickers."""
    universe_path = BASE / "dm_paper" / "ndx_universe.json"
    names_path = BASE / "company_names.json"
    if not universe_path.exists():
        return warn("company_names", "no universe file to compare names against")
    if not names_path.exists():
        return fail("company_names", "company_names.json is missing")
    try:
        universe = set(json.loads(universe_path.read_text()))
        names = json.loads(names_path.read_text())
        if not isinstance(names, dict):
            return fail("company_names", f"company_names.json is not a dict: {type(names)}")
        missing = sorted(universe - set(names.keys()))
        if missing:
            warn("company_names", f"{len(missing)} universe tickers missing names: {', '.join(missing[:10])}{' ...' if len(missing) > 10 else ''}")
        else:
            ok("company_names", f"all {len(universe)} universe tickers have names")
    except Exception as exc:
        warn("company_names", f"could not check company names: {exc}")


def main() -> int:
    check_sleeve_universe()
    check_company_names()
    check_watchlist_is_sleeve_owned()
    check_trades_log_fractional()
    check_thinking_stream()
    check_popups()
    check_regime_feed()
    check_signal_consistency()
    check_hygiene()

    for line in CHECKED:
        print(line)
    for w_ in WARNINGS:
        print("WARN", w_)
    for f_ in FAILURES:
        print("FAIL", f_)

    status = {
        "checked_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "ok": not FAILURES,
        "failures": FAILURES,
        "warnings": WARNINGS,
        "checks_passed": len(CHECKED),
    }
    for path in (REPO_WEB / "coherence_status.json", WEB / "coherence_status.json"):
        try:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(status, indent=2))
            os.replace(tmp, path)
            os.chmod(path, 0o644)
        except Exception as e:
            print(f"WARN could not write {path}: {e}")

    print(f"\n{'COHERENT' if not FAILURES else 'INCOHERENT'} — {len(CHECKED)} passed, {len(WARNINGS)} warnings, {len(FAILURES)} failures")
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(main())
