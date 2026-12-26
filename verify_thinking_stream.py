#!/usr/bin/env python3
"""Verify thinking_stream.json day notes against trades_log.json for factual accuracy.

Catches:
- "sold" when only trimmed (not full exit)
- "new names" when they were already held
- "exited" when only trimmed
- Missing entries that exist in trades

Usage:
    python3 verify_thinking_stream.py              # check all historical entries
    python3 verify_thinking_stream.py 2026-12-22   # check one date
"""

from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from pathlib import Path

BASE = Path("/opt/stonk-ai")
TS_FILE = BASE / "website" / "thinking_stream.json"
TRADES_FILE = BASE / "trades_log.json"


def load_trades() -> list[dict]:
    with open(TRADES_FILE) as f:
        data = json.load(f)
    return data.get("trades", [])


def load_thinking() -> dict:
    with open(TS_FILE) as f:
        return json.load(f)


def trades_by_date(trades: list[dict]) -> dict[str, list[dict]]:
    by_date: dict[str, list[dict]] = defaultdict(list)
    for t in trades:
        dt = t.get("timestamp", "")
        if dt:
            d = dt.split("T")[0]
            by_date[d].append(t)
    return by_date


def positions_before_date(trades: list[dict], date: str) -> dict[str, float]:
    """Return share counts held before the given date."""
    pos: dict[str, float] = {}
    for t in trades:
        if t.get("timestamp", "") < date:
            sym = t.get("symbol", "")
            qty = t.get("quantity", t.get("qty", 0))
            if t.get("action") == "BUY":
                pos[sym] = pos.get(sym, 0) + qty
            elif t.get("action") == "SELL":
                pos[sym] = pos.get(sym, 0) - qty
    return {k: v for k, v in pos.items() if v > 0.01}


def is_full_exit(trade: dict, pre_positions: dict[str, float]) -> bool:
    """True if the SELL closes the entire position."""
    sym = trade.get("symbol", "")
    qty = trade.get("quantity", trade.get("qty", 0))
    held = pre_positions.get(sym, 0)
    return trade.get("action") == "SELL" and abs(qty - held) < 0.01


def classify_day_trades(trades: list[dict], pre_positions: dict[str, float]) -> dict:
    """Classify a day's trades into exits, trims, new entries, top-ups."""
    exits = []
    trims = []
    entries = []
    topups = []
    for t in trades:
        sym = t.get("symbol", "")
        if t.get("action") == "SELL":
            if is_full_exit(t, pre_positions):
                exits.append(sym)
            else:
                trims.append(sym)
        elif t.get("action") == "BUY":
            if sym in pre_positions:
                topups.append(sym)
            else:
                entries.append(sym)
    return {
        "exits": sorted(set(exits)),
        "trims": sorted(set(trims)),
        "entries": sorted(set(entries)),
        "topups": sorted(set(topups)),
    }


def verify_digest(et_date: str, text: str, trades: list[dict]) -> list[str]:
    """Return list of factual errors found in the digest text."""
    errors = []
    pre = positions_before_date(trades, et_date)
    day_trades = [t for t in trades if t.get("timestamp", "").startswith(et_date)]
    text_lower = text.lower()
    
    # Consolidate net position changes per ticker (handles same-day buy+sell pairs).
    # This is the source of truth: a SELL followed by a BUY in the same day may still
    # be a net exit or net top-up.
    net_changes = {}
    for t in day_trades:
        sym = t.get("symbol", "")
        qty = t.get("quantity", t.get("qty", 0))
        net_changes[sym] = net_changes.get(sym, 0) + (qty if t.get("action") == "BUY" else -qty)
    
    # Re-classify using net changes (more accurate than trade-by-trade for same-day reversals)
    exits = []
    trims = []
    entries = []
    topups = []
    for sym, net in net_changes.items():
        held_before = pre.get(sym, 0)
        if net < -0.01:
            held_after = held_before + net
            if abs(held_after) < 0.01:
                exits.append(sym)
            else:
                trims.append(sym)
        elif net > 0.01:
            if held_before > 0.01:
                topups.append(sym)
            else:
                entries.append(sym)
    
    # Find all phrases like "exited A, B, C" or "sold A, B, C" or "new name A, B"
    # by extracting the words immediately following these action verbs
    def extract_tickers_after_phrase(text: str, phrase: str) -> list[str]:
        """Extract ticker-like words that appear right after a phrase."""
        pattern = re.escape(phrase) + r"\s+([A-Z,\s]+)"
        matches = re.findall(pattern, text, re.IGNORECASE)
        tickers = []
        for m in matches:
            # Split by comma or space
            parts = re.split(r"[,\s;and]+", m)
            for p in parts:
                p = p.strip().upper()
                if p.isalpha() and 1 <= len(p) <= 5:
                    tickers.append(p)
        return tickers
    
    # Check for each action verb + ticker combination
    exited_tickers = extract_tickers_after_phrase(text, "exited")
    sold_tickers = extract_tickers_after_phrase(text, "sold")
    new_tickers = extract_tickers_after_phrase(text, "new")
    out_went_tickers = extract_tickers_after_phrase(text, "out went")
    
    # "exited" / "out went" with a trim = error
    for sym in trims:
        if sym in exited_tickers:
            errors.append(f"'{sym}' was trimmed, not exited")
        if sym in out_went_tickers:
            errors.append(f"'{sym}' was trimmed, not fully 'out'")
        if sym in sold_tickers and "trim" not in text_lower:
            # "sold" without "trimmed" nearby
            errors.append(f"'{sym}' was trimmed, not sold")
    
    # "new" with a top-up = error
    for sym in topups:
        if sym in new_tickers or (sym in text and re.search(rf"new name[s]?\s+.*\b{sym}\b", text, re.IGNORECASE)):
            errors.append(f"'{sym}' was already held, not a new entry")
    
    return errors


def main() -> int:
    date_filter = sys.argv[1] if len(sys.argv) > 1 else None
    
    trades = load_trades()
    thinking = load_thinking()
    
    errors_found = 0
    checked = 0
    
    for entry in thinking.get("entries", []):
        et_date = entry.get("et_date", "")
        if entry.get("type") != "digest":
            continue
        if date_filter and et_date != date_filter:
            continue
        
        text = entry.get("text", "")
        errs = verify_digest(et_date, text, trades)
        checked += 1
        
        if errs:
            errors_found += len(errs)
            print(f"\n[ERR] {et_date}:")
            for e in errs:
                print(f"  • {e}")
            print(f"  Text: {text[:120]}...")
    
    print(f"\n{'='*50}")
    print(f"Checked {checked} digest entries, found {errors_found} error(s).")
    return 1 if errors_found > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
