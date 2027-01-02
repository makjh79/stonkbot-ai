#!/usr/bin/env python3
"""
Generate lightweight narratives + Alpaca news headlines for the momentum sleeve.
Reads dm_paper/sleeve_state.json and dm_paper/sleeve_watchlist.json,
writes watchlist_narratives.json and popup_content.json for the frontend.
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import requests

_HERE = Path(__file__).resolve().parent
# Symlink-safe: canonical copy lives in website/; repo root is its parent.
BOT_DIR = Path(os.environ.get("STONKBOT_BOT_DIR", _HERE.parent if _HERE.name == "website" else _HERE))
DATA_DIR = Path(os.environ.get("STONKBOT_DATA_DIR", BOT_DIR))
WEB_DIR = Path(os.environ.get("STONKBOT_WEB_DIR", "/var/www/hedge-fund-website"))
SLEEVE_STATE_FILE = DATA_DIR / "dm_paper" / "sleeve_state.json"
SLEEVE_HOLDINGS_FILE = DATA_DIR / "dm_paper" / "sleeve_holdings.json"
SLEEVE_WATCHLIST_FILE = DATA_DIR / "dm_paper" / "sleeve_watchlist.json"
SLEEVE_REBALANCE_SIGNAL_FILE = DATA_DIR / "dm_paper" / "sleeve_rebalance_signal.json"
TRADES_LOG_FILE = DATA_DIR / "trades_log.json"
KNOWLEDGE_FILE = DATA_DIR / "company_knowledge.json"
COMPANY_NAMES_FILE = DATA_DIR / "company_names.json"
FMP_CACHE_FILE = DATA_DIR / "data" / "fmp_cache.json"
WATCHLIST_OUT = WEB_DIR / "watchlist_narratives.json"
POPUP_OUT = WEB_DIR / "popup_content.json"


_NAMES_CACHE: dict[str, str] | None = None


def _load_company_names() -> dict[str, str]:
    """Load ticker -> human company name map from Alpaca assets."""
    global _NAMES_CACHE
    if _NAMES_CACHE is not None:
        return _NAMES_CACHE
    _NAMES_CACHE = load_json(COMPANY_NAMES_FILE) or {}
    return _NAMES_CACHE


def _company_name(symbol: str) -> str:
    """Return a human company name for a ticker, falling back to the symbol itself."""
    if symbol == "SHY":
        return "iShares 1-3 Year Treasury Bond ETF"
    return _load_company_names().get(symbol) or symbol


_GENERIC_PHRASES = [
    "gives the portfolio exposure to:", "rooted in its core business",
    "rooted in its core operations", "Latest local trend", "latest local",
    "locally cached", "local company data", "local position data",
    "not in the latest", "not available in the latest",
]


def _is_generic_fallback(text: str) -> bool:
    """Return True if text contains internal/generic fallback phrases."""
    if not text:
        return True
    t = text.lower()
    return any(p.lower() in t for p in _GENERIC_PHRASES)


# Additional patterns that indicate a pasted business description or shared template.
_GENERIC_PATTERNS = [
    # "X is held for: [company description]"
    (r"^.+\s+is\s+held\s+for:\s*.{50,}", "pasted_description"),
    # "The operating drivers for X reflect its core products and markets."
    (r"the operating drivers for .+ reflect its core products and markets", "shared_catalyst"),
    # "Trend reads ..." (generic trend fallback)
    (r"trend reads", "generic_trend"),
    # Just the company name + description with no ownership thesis
    (r"^.+\s+is\s+a\s+(publicly traded|company|enterprise)", "pasted_description"),
]


def _is_generic_pattern(text: str) -> tuple[bool, str]:
    """Return (is_generic, reason) for broader pattern detection."""
    if not text:
        return True, "empty"
    t = text.lower()
    for pattern, reason in _GENERIC_PATTERNS:
        if re.search(pattern, t):
            return True, reason
    if _is_generic_fallback(text):
        return True, "generic_phrase"
    return False, ""


_ACCEPTED_COMMENTARY_PATH = BOT_DIR / "website" / "accepted_commentary.json"
_ACCEPTED_COMMENTARY_CACHE: dict | None = None


def _load_accepted_commentary() -> dict:
    """Load the accepted-commentary store. Cached after first read."""
    global _ACCEPTED_COMMENTARY_CACHE
    if _ACCEPTED_COMMENTARY_CACHE is not None:
        return _ACCEPTED_COMMENTARY_CACHE
    data = load_json(_ACCEPTED_COMMENTARY_PATH)
    _ACCEPTED_COMMENTARY_CACHE = data.get("holdings", {})
    return _ACCEPTED_COMMENTARY_CACHE


_COMMENTARY_FIELDS = ["whyWeOwnIt", "howItsDoing", "catalyst", "risk"]


def _apply_accepted_commentary(symbol: str, base: dict, change_pct: float | None, rank: int | None) -> dict:
    """Replace generated prose with accepted commentary.  For symbols that
    have a curated accepted store we ALWAYS use it — the rule-based and LLM
    generators both produce repetitive templates ("X is held for:",
    "Trend reads ...", "The operating drivers ...") and detecting every
    variant is fragile.  Session-level data (change_pct, rank) is still
    updated so the frontend gets fresh numbers even when prose comes from
    the store.
    """
    accepted = _load_accepted_commentary()
    saved = accepted.get(symbol, {})
    if not saved:
        return base

    replaced = 0
    for field in _COMMENTARY_FIELDS:
        saved_text = saved.get(field, "")
        if not saved_text:
            continue
        generated = base.get(field, "")
        if generated != saved_text:
            base[field] = saved_text
            replaced += 1
            is_gen, reason = _is_generic_pattern(generated)
            if is_gen:
                print(f"[COMMENTARY] {symbol}.{field}: rejected ({reason}) -> accepted", file=sys.stderr)
            else:
                print(f"[COMMENTARY] {symbol}.{field}: using accepted store", file=sys.stderr)

    if replaced:
        base["session_change_pct"] = change_pct
        base["rank"] = rank
        base.setdefault("sources", {})["_commentary_source"] = "accepted_commentary.json"

    return base


def load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[WARN] Could not load {path}: {exc}", file=sys.stderr)
        return {}


def _today_utc() -> str:
    """Return current UTC date string in YYYY-MM-DD form."""
    return time.strftime("%Y-%m-%d", time.gmtime())


def load_trades_by_symbol(date_str: str | None = None) -> dict[str, list[dict]]:
    """Return trades grouped by symbol for the requested UTC date.

    If no date is given, uses today's UTC date; if no trades exist for today,
    falls back to the most recent date present in the log so the narrative
    always reflects the latest executed activity.
    Filters to non-zero-quantity trades and preserves original order.
    """
    raw = load_json(TRADES_LOG_FILE)
    trades = raw.get("trades", raw.get("entries", []))

    # Collect all non-zero trades grouped by UTC date.
    by_date: dict[str, list[dict]] = {}
    for t in trades:
        qty = float(t.get("qty") or 0)
        if qty == 0:
            continue
        ts = t.get("timestamp", "")
        d = ts[:10]
        if not d:
            continue
        by_date.setdefault(d, []).append(t)

    if not by_date:
        return {}

    target_date = date_str or _today_utc()
    if target_date not in by_date:
        target_date = max(by_date.keys())

    by_symbol: dict[str, list[dict]] = {}
    for t in by_date[target_date]:
        sym = t.get("symbol", "UNKNOWN")
        by_symbol.setdefault(sym, []).append(t)
    return by_symbol


def load_rebalance_signal() -> dict:
    return load_json(SLEEVE_REBALANCE_SIGNAL_FILE)


def _trade_action_verb(action: str) -> str:
    action = (action or "").upper()
    if action == "BUY":
        return "bought"
    if action == "SELL":
        return "sold"
    return action.lower() or "traded"


def _trade_reason_in_trader_voice(
    symbol: str,
    trades: list[dict],
    rebalance_signal: dict | None,
    is_holding: bool,
    gate: str = "QQQ",
) -> str:
    """Explain trades for one symbol like a trader talking to a client.

    Uses the raw trade strategy/rationale and the rebalance signal to give
    context: entry, exit, trim, or rebalance swap. Temporal words like
    'today' are replaced with the actual ET trade date so the text stays
    accurate when read on subsequent days.
    """
    # Derive ET date from the first trade timestamp (YYYY-MM-DD)
    trade_date = ""
    if trades:
        ts = (trades[0].get("timestamp") or "").split("T")[0]
        if ts:
            try:
                from datetime import datetime
                dt = datetime.strptime(ts, "%Y-%m-%d")
                trade_date = dt.strftime("%b %-d")  # e.g. "Dec 24"
            except ValueError:
                pass
    when = f" on {trade_date}" if trade_date else " today"

    if not trades:
        if is_holding:
            return f"No trades in {symbol} in this session. We are holding the position and letting the stop do its job."
        return ""

    rebalance_signal = rebalance_signal or {}
    incoming = set(rebalance_signal.get("incoming") or [])
    outgoing = set(rebalance_signal.get("outgoing") or [])
    gate_label = "risk-on" if gate in ("QQQ",) else "defensive"
    reasons = []

    for t in trades:
        action = (t.get("action") or "").upper()
        qty = abs(float(t.get("qty") or 0))
        price = float(t.get("price") or 0)
        total = float(t.get("total_value") or 0)
        strategy = (t.get("strategy") or "").lower()
        rationale = (t.get("rationale") or "").strip()
        verb = _trade_action_verb(action)
        share_word = "share" if qty == 1 else "shares"
        dollars = f"${total:,.0f}" if total else f"{_fmt_qty(qty)} {share_word}"
        small_trade = qty < 5 or (total and total < 500)

        if strategy in ("entry", "avg-in") and action == "BUY":
            if symbol in incoming:
                reasons.append(
                    f"We initiated a new position in {symbol}{when} — {verb} {_fmt_qty(qty)} {share_word} at {_price_fmt(price)} "
                    f"({dollars}). {symbol} climbed into the top 8 in the latest rankings — the strategy's entry rule — so we initiated a position."
                )
            elif small_trade:
                reasons.append(
                    f"We added a small slice to {symbol}{when} — {verb} {_fmt_qty(qty)} {share_word} at {_price_fmt(price)} "
                    f"({dollars}). The sleeve still likes the name, so we topped up a little."
                )
            else:
                reasons.append(
                    f"We added to {symbol}{when} — {verb} {_fmt_qty(qty)} {share_word} at {_price_fmt(price)} "
                    f"({dollars}). The setup still scores well, so we averaged in on strength."
                )
        elif strategy in ("thesis_exit", "cash_raise", "stop_exit", "full_sell") or action == "SELL":
            if symbol in outgoing:
                reasons.append(
                    f"We closed {symbol}{when} — {verb} {_fmt_qty(qty)} shares at {_price_fmt(price)} "
                    f"({dollars}). It fell past the top-12 retention line in the latest rankings, so we rotated the capital into stronger candidates."
                )
            elif "stop" in rationale.lower() or "stop" in strategy:
                reasons.append(
                    f"We sold {symbol}{when} — {verb} {_fmt_qty(qty)} shares at {_price_fmt(price)} "
                    f"({dollars}). The stop was hit, so we honored the risk rule and moved on."
                )
            elif "thesis" in rationale.lower() or "thesis" in strategy:
                reasons.append(
                    f"We exited {symbol}{when} — {verb} {_fmt_qty(qty)} shares at {_price_fmt(price)} "
                    f"({dollars}). The thesis broke, so we took the loss before it got worse."
                )
            elif "concentration" in rationale.lower() or "sector" in rationale.lower():
                reasons.append(
                    f"We trimmed {symbol}{when} — {verb} {_fmt_qty(qty)} shares at {_price_fmt(price)} "
                    f"({dollars}). Position or sector sizing got too heavy, so we reduced risk."
                )
            elif "cash" in strategy or "cash raise" in rationale.lower():
                if symbol == "SHY":
                    reasons.append(
                        f"We trimmed SHY{when} — {verb} {_fmt_qty(qty)} {share_word} at {_price_fmt(price)} "
                        f"({dollars}). SHY is the portfolio's Treasury parking spot; we freed up a little of it to help fund new purchases."
                    )
                else:
                    reasons.append(
                        f"We trimmed a small slice of {symbol}{when} — {verb} {_fmt_qty(qty)} {share_word} at {_price_fmt(price)} "
                        f"({dollars}) to free up cash for new purchases."
                    )
            else:
                reasons.append(
                    f"We sold {symbol}{when} — {verb} {_fmt_qty(qty)} shares at {_price_fmt(price)} "
                    f"({dollars}). Reason: {rationale or strategy}."
                )
        else:
            reasons.append(
                f"We {verb} {_fmt_qty(qty)} {share_word} of {symbol}{when} at {_price_fmt(price)} "
                f"({dollars}). Context: {rationale or strategy or 'routine rebalance'}."
            )

    if len(reasons) == 1:
        return reasons[0]

    # Multiple trades: summarize net direction.
    net_qty = sum(float(t.get("qty") or 0) for t in trades)
    net_dollars = sum(float(t.get("total_value") or 0) * (1 if float(t.get("qty") or 0) > 0 else -1) for t in trades)
    direction = "added to" if net_qty > 0 else "reduced" if net_qty < 0 else "traded"
    summary = f"Net{when}: we {direction} {symbol} for roughly ${abs(net_dollars):,.0f}. "
    return summary + " ".join(reasons)


def _holding_todays_trade(
    symbol: str,
    trades_by_symbol: dict[str, list[dict]],
    rebalance_signal: dict | None,
    gate: str = "QQQ",
    is_exiting: bool = False,
) -> str:
    """Wrapper for holdings."""
    trades = trades_by_symbol.get(symbol, [])
    if not trades and is_exiting:
        return f"No trades in {symbol} in this session. The exit order has not filled yet; the position is waiting to be sold."
    return _trade_reason_in_trader_voice(symbol, trades, rebalance_signal, is_holding=True, gate=gate)


def _watchlist_todays_trade(
    symbol: str,
    trades_by_symbol: dict[str, list[dict]],
    rebalance_signal: dict | None,
    rank: int | None,
    gate: str = "QQQ",
) -> str:
    """Wrapper for watchlist candidates."""
    trades = trades_by_symbol.get(symbol, [])
    if trades:
        return _trade_reason_in_trader_voice(symbol, trades, rebalance_signal, is_holding=False, gate=gate)

    rebalance_signal = rebalance_signal or {}
    incoming = set(rebalance_signal.get("incoming") or [])
    outgoing = set(rebalance_signal.get("outgoing") or [])
    if symbol in incoming:
        return f"{symbol} was on the buy list, but the order flow did not execute yet — likely because we are in a {gate} defensive posture and new stock buys are gated."
    if symbol in outgoing:
        return f"{symbol} was marked for exit, but no fill happened yet. If it is still in the account, it is waiting for the next available session."
    if rank and rank <= 8:
        return f"{symbol} is ranked #{rank} and eligible, but we did not buy it in this session. With the bot in {gate} mode, only names already in the sleeve get capital; fresh entries wait for risk-on."
    if rank and rank <= 12:
        return f"{symbol} is close to the entry zone at rank #{rank}, but not quite strong enough to pull cash away from current holdings."
    return f"No trade in {symbol} in this session. It is on the radar but not at the top of the queue."


def _summarize_todays_trades(
    trades_by_symbol: dict[str, list[dict]],
    rebalance_signal: dict | None,
    holdings: list[str],
    watchlist_symbols: list[str],
    gate: str = "QQQ",
) -> str:
    """Top-level trader recap of today's activity."""
    rebalance_signal = rebalance_signal or {}
    date = rebalance_signal.get("date") or _today_utc()
    reason = rebalance_signal.get("reason", "")
    stock_pct = rebalance_signal.get("stock_pct")
    defensive_pct = rebalance_signal.get("defensive_pct")
    incoming = set(rebalance_signal.get("incoming") or [])
    outgoing = set(rebalance_signal.get("outgoing") or [])

    buy_symbols = [s for s, trades in trades_by_symbol.items() if any(t.get("action", "").upper() == "BUY" for t in trades)]
    sell_symbols = [s for s, trades in trades_by_symbol.items() if any(t.get("action", "").upper() == "SELL" for t in trades)]

    # Detect rebalance signal vs actual execution gaps.
    actually_bought = set(buy_symbols)
    actually_sold = set(sell_symbols)
    not_bought = sorted(incoming - actually_bought)
    sold_instead = sorted(incoming & actually_sold)
    not_sold = sorted(outgoing - actually_sold)

    if gate in ("QQQ",):
        posture_line = "The bot is in risk-on mode, so it is actively putting money to work in the highest-ranked names."
    else:
        defensive_label = {
            "SHY": "short-term Treasuries (SHY)",
            "TLT": "long-term Treasuries",
            "GLD": "gold",
            "CASH": "cash",
        }.get(gate, f"the defensive asset ({gate})")
        posture_line = (
            f"The bot is playing defense right now: it is parked in {defensive_label}, "
            "so new stock buys are gated and existing positions are mostly held."
        )

    parts = [f"Here is what happened on {date}. {posture_line}"]

    if reason:
        parts.append(f"Signal context: {reason}.")

    if sold_instead:
        parts.append(
            f"Notably, {', '.join(sold_instead)} appeared on the buy list, but an existing position hit a risk rule "
            f"(stop or thesis exit), so we sold it instead of buying fresh shares."
        )
    remaining_not_bought = sorted(set(not_bought) - actually_sold)
    if remaining_not_bought and not_sold:
        parts.append(
            f"The rest of the planned rotation — buying {', '.join(remaining_not_bought)} and selling {', '.join(not_sold)} — "
            "did not fill yet, mostly because the defensive gate is keeping new stock buys on hold."
        )
    elif remaining_not_bought:
        parts.append(
            f"The planned buys of {', '.join(remaining_not_bought)} did not fill yet; the defensive gate is blocking new stock entries."
        )
    elif not_sold:
        parts.append(
            f"The planned sales of {', '.join(not_sold)} did not fill yet, so those positions are still held."
        )

    if buy_symbols and sell_symbols:
        parts.append(
            f"What did execute: we bought {', '.join(buy_symbols[:5])}{' and others' if len(buy_symbols) > 5 else ''} "
            f"and sold {', '.join(sell_symbols[:5])}{' and others' if len(sell_symbols) > 5 else ''}. "
            "These were small, risk-managed moves inside the current posture."
        )
    elif buy_symbols:
        parts.append(
            f"What did execute: we added small slices to {', '.join(buy_symbols[:5])}{' and others' if len(buy_symbols) > 5 else ''}. "
            "Not aggressive sizing — just keeping positions aligned with the ranking."
        )
    elif sell_symbols:
        parts.append(
            f"What did execute: we reduced or exited {', '.join(sell_symbols[:5])}{' and others' if len(sell_symbols) > 5 else ''}. "
            "Risk management drove the sales."
        )
    else:
        parts.append("No trades filled in this session. The bot is holding current positions and waiting for the next clean entry or exit signal.")

    if stock_pct is not None and defensive_pct is not None:
        parts.append(
            f"Current mix: roughly {stock_pct*100:.0f}% stocks and {defensive_pct*100:.0f}% defensive assets."
        )

    return " ".join(parts)


def _fmt_qty(q: float) -> str:
    """Fractional share counts (notional orders) trimmed of trailing zeros."""
    s = f"{q:.4f}".rstrip("0").rstrip(".")
    return s or "0"


def _price_fmt(p) -> str:
    try:
        return f"${float(p):,.2f}"
    except (TypeError, ValueError):
        return "$?.??"


def load_alpaca_config() -> tuple[str, str] | None:
    cfg_path = DATA_DIR / "alpaca_config.json"
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        return cfg.get("api_key"), cfg.get("api_secret")
    except Exception as exc:
        print(f"[WARN] Could not load Alpaca config: {exc}", file=sys.stderr)
        return None

    cfg_path = DATA_DIR / "alpaca_config.json"
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        return cfg.get("api_key"), cfg.get("api_secret")
    except Exception as exc:
        print(f"[WARN] Could not load Alpaca config: {exc}", file=sys.stderr)
        return None

def fetch_latest_quotes(symbols: list[str], api_key: str, api_secret: str, batch_size: int = 200) -> dict[str, dict]:
    if not symbols:
        return {}
    headers = {"APCA-API-KEY-ID": api_key, "APCA-API-SECRET-KEY": api_secret}
    url = "https://data.alpaca.markets/v2/stocks/snapshots"
    quotes: dict[str, dict] = {}
    for i in range(0, len(symbols), batch_size):
        batch = symbols[i : i + batch_size]
        try:
            resp = requests.get(url, headers=headers, params={"symbols": ",".join(batch)}, timeout=30)
            if resp.status_code != 200:
                print(f"[WARN] Alpaca snapshots HTTP {resp.status_code}: {resp.text[:200]}", file=sys.stderr)
                continue
            for sym, snap in resp.json().items():
                if snap is None:
                    continue
                daily = snap.get("dailyBar") or {}
                prev = snap.get("prevDailyBar") or {}
                trade = snap.get("latestTrade") or {}
                quote = snap.get("latestQuote") or {}
                minute = snap.get("minuteBar") or {}
                # Prefer latest trade (includes after-hours), fallback to ask/daily close.
                latest_price = trade.get("p")
                if latest_price is None:
                    latest_price = quote.get("ap")
                if latest_price is None:
                    latest_price = daily.get("c") if daily.get("c") is not None else prev.get("c")
                # Change vs previous daily close (best proxy for "today's move" including after-hours).
                prev_close = prev.get("c")
                change_pct = None
                session_change_pct = None
                if latest_price and prev_close:
                    change_pct = (float(latest_price) / float(prev_close) - 1.0) * 100
                if daily.get("c") and prev_close:
                    session_change_pct = (daily.get("c") / prev_close - 1.0) * 100
                elif latest_price and prev_close:
                    session_change_pct = change_pct
                quotes[sym] = {
                    "price": latest_price,
                    "change_pct": change_pct,
                    "session_change_pct": session_change_pct,
                    "daily_high": daily.get("h"),
                    "daily_low": daily.get("l"),
                    "daily_vwap": daily.get("vw"),
                    "volume": daily.get("v") if daily.get("v") is not None else minute.get("v"),
                    "avg_volume_20d": (daily.get("v") * 1.0) if daily.get("v") is not None else None,
                    "premarket_change_pct": None,
                    "afterhours_change_pct": None,
                    "rsi": 50.0,
                }
        except Exception as exc:
            print(f"[WARN] Alpaca snapshots fetch failed: {exc}", file=sys.stderr)
    return quotes


def fetch_news_headlines(symbols: list[str], api_key: str, api_secret: str, batch_size: int = 50) -> dict[str, dict]:
    if not symbols:
        return {}
    headers = {"APCA-API-KEY-ID": api_key, "APCA-API-SECRET-KEY": api_secret}
    url = "https://data.alpaca.markets/v1beta1/news"
    headlines: dict[str, dict] = {}

    for i in range(0, len(symbols), batch_size):
        batch = symbols[i : i + batch_size]
        try:
            resp = requests.get(
                url,
                headers=headers,
                params={"symbols": ",".join(batch), "limit": 50, "sort": "desc"},
                timeout=30,
            )
            if resp.status_code != 200:
                print(f"[WARN] Alpaca news HTTP {resp.status_code}: {resp.text[:200]}", file=sys.stderr)
                continue
            for item in resp.json().get("news", []):
                for sym in item.get("symbols", []):
                    if sym in batch and sym not in headlines:
                        headlines[sym] = {
                            "headline": item.get("headline", ""),
                            "source": item.get("source", "Alpaca"),
                            "url": item.get("url", ""),
                        }
        except Exception as exc:
            print(f"[WARN] Alpaca news fetch failed: {exc}", file=sys.stderr)
    return headlines


def fetch_headline_per_symbol(symbols: list[str], api_key: str, api_secret: str) -> dict[str, dict]:
    """Fetch the single latest headline for each symbol one-by-one to maximize coverage."""
    headers = {"APCA-API-KEY-ID": api_key, "APCA-API-SECRET-KEY": api_secret}
    url = "https://data.alpaca.markets/v1beta1/news"
    headlines: dict[str, dict] = {}
    for sym in symbols:
        try:
            resp = requests.get(
                url,
                headers=headers,
                params={"symbols": sym, "limit": 1, "sort": "desc"},
                timeout=10,
            )
            if resp.status_code != 200:
                continue
            items = resp.json().get("news", [])
            if items:
                headlines[sym] = {
                    "headline": items[0].get("headline", ""),
                    "source": items[0].get("source", "Alpaca"),
                    "url": items[0].get("url", ""),
                }
        except Exception:
            continue
    return headlines


def merge_headlines(batch: dict[str, dict], individual: dict[str, dict]) -> dict[str, dict]:
    merged = dict(batch)
    for sym, item in individual.items():
        if sym not in merged:
            merged[sym] = item
    return merged



_NAME_ALIASES: dict | None = None


def _name_aliases() -> dict:
    """Map each symbol to the set of tokens that identify it in a headline (symbol + company name words)."""
    global _NAME_ALIASES
    if _NAME_ALIASES is not None:
        return _NAME_ALIASES
    aliases: dict = {}
    for p in [BOT_DIR / "website" / "company_names.json", WEB_DIR / "company_names.json"]:
        try:
            if p.exists():
                data = json.loads(p.read_text())
                for sym, full in data.items():
                    tokens = {sym.upper()}
                    base = re.sub(r"\b(Inc\.?|Corp\.?|Corporation|Ltd\.?|LLC|PLC|Holdings|Technologies|Technology|Group|Company|Co\.?)\b", "", str(full), flags=re.IGNORECASE)
                    for tok in re.split(r"[\s,\.]+", base):
                        tok = tok.strip()
                        if len(tok) >= 4:
                            tokens.add(tok)
                    aliases[sym.upper()] = tokens
                break
        except Exception:
            continue
    _NAME_ALIASES = aliases
    return _NAME_ALIASES


def _headline_is_relevant(symbol: str, headline: str) -> bool:
    """Only show a headline if it actually names the company or ticker — Alpaca related-symbol tagging is loose."""
    toks = _name_aliases().get(symbol.upper(), {symbol.upper()})
    h = headline.lower()
    return any(t.lower() in h for t in toks)


def _sleeve_posture(state: dict) -> str:
    """One-line plain-English description of the bot's current stance.

    Calculates the current portfolio mix from state.holdings so the visible
    posture is always grounded in real allocation — never stale regime labels
    like 'nearly fully invested'.
    """
    if not state:
        return "The bot's current posture is unavailable."
    gate = str(state.get("gate", "UNKNOWN")).upper()
    equity = float(state.get("equity", 0.0) or 0.0)
    if equity <= 0:
        return "The bot's current posture is unavailable."
    holdings = state.get("holdings", {}) or {}

    # Treat CASH as a separate cash allocation (not part of stock/SHY buckets).
    cash_value = float(holdings.get("CASH", 0.0) or 0.0)
    shy_value = float(holdings.get("SHY", 0.0) or 0.0)
    stock_value = sum(
        float(v or 0.0)
        for k, v in holdings.items()
        if k not in {"CASH", "SHY"}
    )
    total = stock_value + shy_value + cash_value
    # Normalize against equity for robustness if totals differ slightly.
    norm = equity if total > 0 else 1.0
    stock_pct = stock_value / norm * 100
    shy_pct = shy_value / norm * 100
    cash_pct = cash_value / norm * 100

    if gate == "QQQ":
        return (
            f"Right now the bot is risk-on: roughly {stock_pct:.0f}% in stocks, "
            f"with just {cash_pct:.0f}% in cash."
        )

    # Defensive gate labels in plain English.
    defensive_label = {
        "SHY": "a cash-like Treasury ETF",
        "TLT": "long-term Treasuries",
        "GLD": "gold",
        "CASH": "cash",
    }.get(gate, f"the defensive asset ({gate})")
    return (
        f"Right now the bot is playing defense: roughly {shy_pct:.0f}% is parked "
        f"in {defensive_label}, {stock_pct:.0f}% still in stocks, and {cash_pct:.0f}% in cash. "
        "New stock buys wait until risk-on returns."
    )


def _top10_threshold_text(symbol: str, data: dict, watchlist: list[dict]) -> str:
    """Exact gap to entry, naming the stock it would displace. New names enter at rank <=8; current holdings are kept while ranked <=12."""
    rank = data.get("rank") or 0
    dist = data.get("dist_to_top10")
    price = data.get("price") or 0.0
    if rank and rank <= 10:
        return "It is currently in the momentum sleeve."
    if dist is None:
        return "It is outside the current sleeve; momentum rank needs to improve to rank 8 or better."
    # Find #10 if available so we can name it.
    target = None
    for c in (watchlist or []):
        if c.get("rank") == 10:
            target = c
            break
    target_name = target.get("symbol", "#10") if target else "#10"
    dollars = price * dist if price else 0.0
    if dist <= 0.005:
        return f"It is knocking on the door — rank {rank}, just +{dist*100:.2f}% ({dollars:+.2f} vs {target_name}) from the top-8 entry zone."
    elif dist <= 0.02:
        return f"It is close to the entry zone — rank {rank}, needs +{dist*100:.2f}% ({dollars:+.2f} vs {target_name}) to break into the top 8."
    elif dist <= 0.05:
        return f"Still outside the sleeve — rank {rank}, needs +{dist*100:.2f}% ({dollars:+.2f} vs {target_name}) to break into the top 8."
    else:
        return f"Outside the sleeve by a wide margin — rank {rank}, needs +{dist*100:.2f}% momentum to become a candidate."


def _confirmation_delta_text(conf: dict, rank: int | None = None) -> str:
    """Surface the two most notable confirmation factors in plain English."""
    notes = []
    if conf.get("above_ema"):
        notes.append("price is above the key trend averages")
    else:
        notes.append("price has slipped below the key trend averages")
    if conf.get("volume_confirmed"):
        notes.append("volume is confirming the move")
    elif conf.get("macd_turning"):
        notes.append("MACD is turning higher")
    elif rank and rank <= 12:
        notes.append("momentum rank is already near the cut-line")
    else:
        notes.append("near-term momentum is still developing")
    if not notes:
        return ""
    return "The decisive factors right now: " + " and ".join(notes[:2]) + "."



# ── Headline event filters ─────────────────────────────────────────
_WATCHLIST_NEWS_BLOCKED = {
    "price target", "pt to", "raises", "lowers", "maintains",
    "upgraded to", "downgraded to", "analyst sees", "analyst says",
    "analyst upgrades", "analyst downgrades", "initiates coverage",
    "to participate in", "conference", "investor day", "presentation at",
    "earnings preview", "earnings to be released", "earnings expected",
    "annual meeting", "shareholder meeting", "board meeting",
    "interview with", "speaks at", " keynote", "webinar",
}
_WATCHLIST_NEWS_ALLOWED = {
    "partnership", "agreement", "deal with", "collaboration", "strategic",
    "adopts", "deploys", "selects", "chooses", "installs",
    "fda approval", "fda grants", "fda clears", "regulatory approval",
    "clinical trial", "phase ", "study results", "data readout", "positive data",
    "product launch", "introduces", "rolls out", "unveils", "releases",
    "earnings beat", "earnings miss", "quarterly revenue", "reported revenue",
    "raises guidanc", "lowers guidanc", "guidance update",
    "acquire", "merger", "combines with", "takeover", "buyout", "stockholder vote",
    "sec filing", "form 8-k", "discloses",
}

def _headline_is_real_event(headline: str) -> bool:
    """Return True if the headline names a real business event (not analyst noise)."""
    h = headline.lower()
    # Blocked patterns override everything — even if a positive keyword appears
    if any(b in h for b in _WATCHLIST_NEWS_BLOCKED):
        return False
    return any(a in h for a in _WATCHLIST_NEWS_ALLOWED)



def _watchlist_catalyst(symbol: str, data: dict, knowledge_catalyst: str | None, htext: str) -> str:
    """Build a business-catalyst sentence: value driver from knowledge + real news events only."""
    parts: list[str] = []

    # 1. Value driver from company_knowledge.json (pre-generated catalyst field)
    driver = (knowledge_catalyst or "").strip()
    if driver:
        parts.append(driver)
    else:
        parts.append(f"The core business and near-term catalysts for {symbol} are rooted in its core operations.")

    # 2. Append headline ONLY if it's a real business event (not analyst noise)
    clean = (htext or "").strip()
    if clean and _headline_is_relevant(symbol, clean) and _headline_is_real_event(clean) and not any(b in clean.lower() for b in ["$100 invested", "10 years ago", "would be worth", "whale activity", "stocks to watch", "market today"]):
        parts.append(f"In the latest news: {clean}")

    # 3. Volume amplitude (secondary indicator, not a catalyst)
    ind = data.get("indicators", {}) or {}
    relvol = data.get("relative_volume") or ind.get("relative_volume") or 1.0
    if relvol > 1.3:
        parts.append("Trading volume is running above average — smart money is active.")
    elif relvol < 0.7:
        parts.append("Trading volume is light, so institutions are not yet moving size.")

    return " ".join(parts)


def _trend_phrase(symbol: str, change_pct: float, above_ema20: bool, above_ema50: bool, above_ema200: bool, rsi: float) -> str:
    """Describe the stock's own trend like a portfolio analyst would — plain English, no sleeve references."""
    if change_pct >= 2.0:
        move = f"is having a strong day, up {change_pct:.2f}%"
    elif change_pct >= 0.5:
        move = f"is ticking higher today (+{change_pct:.2f}%)"
    elif change_pct >= 0:
        move = f"is roughly flat on the day (+{change_pct:.2f}%)"
    elif change_pct > -0.5:
        move = f"is down a touch today ({change_pct:.2f}%)"
    elif change_pct > -2.0:
        move = f"is pulling back today ({change_pct:.2f}%)"
    else:
        move = f"is taking a hit today ({change_pct:.2f}%)"

    if above_ema20 and above_ema50 and above_ema200:
        regime = "sitting above its 20-, 50-, and 200-day moving averages — a textbook strong trend"
    elif above_ema50 and above_ema200:
        regime = "above its 50- and 200-day moving averages, just taking a breather against the 20-day"
    elif above_ema200:
        regime = "above its 200-day moving average but below the shorter-term ones, so it is in a digestion phase"
    elif above_ema50:
        regime = "above its 50-day moving average but still below the 200-day, so the long-term picture is mixed"
    else:
        regime = "below its major moving averages, which means the trend is not your friend right now"

    if rsi > 70:
        rsi_note = "RSI is above 70, so the stock is starting to look a little stretched"
    elif rsi < 30:
        rsi_note = "RSI is below 30, so the stock is starting to look washed out"
    elif rsi > 55:
        rsi_note = "RSI has a bullish tilt"
    elif rsi < 45:
        rsi_note = "RSI is on the softer side"
    else:
        rsi_note = "RSI is in neutral territory"

    return f"{symbol} {move} and is {regime}. {rsi_note}."


def _witty_trigger(symbol: str, above_ema20: bool, above_ema50: bool, above_ema200: bool, change_pct: float) -> str:
    """A plain-English trigger line with a touch of wit."""
    if above_ema20 and above_ema50 and above_ema200 and change_pct >= 0:
        return f"If {symbol} keeps climbing with volume behind it, that is the green light. No need to overthink a train that is already leaving the station."
    elif above_ema50 and above_ema200:
        return f"Wait for {symbol} to reclaim its 20-day average on decent volume. Think of it as the stock catching its breath before the next leg."
    elif above_ema50:
        return f"{symbol} needs to get back above its 200-day average and prove it is not just a dead-cat bounce. Patience beats heroics here."
    else:
        return f"{symbol} is still trying to find a floor. We would wait for a base to form above the 50-day average before committing fresh capital — no point catching a falling knife."



def _human_risk(risk: str) -> str:
    """Plain-English risk: what could go wrong, and what the bot would do about it."""
    risk = risk.strip()
    if not risk:
        return "The usual risks apply: an earnings miss, a sector-wide selloff, or the market simply falling out of love with the story. If that happened, the stock would fall out of the strength rankings and the bot would exit at the next after-close review."
    if risk.endswith("."):
        risk = risk[:-1]
    return f"The main thing that could go wrong: {risk.lower()}. If that played out, the stock would fall out of the strength rankings and the bot would exit at the next after-close review — no heroics."


def _momentum_phrase(score: float, rank: int) -> str:
    """Interpret 252-day relative strength like you are explaining it over coffee."""
    if score >= 0.5:
        return f"Over the past year this has been a market leader — it ranks #{rank} in our 252-day momentum screen."
    elif score >= 0.2:
        return f"It has shown genuine relative strength over the past year, landing at rank #{rank} in our momentum screen."
    elif score >= 0.0:
        return f"Year-over-year momentum is basically flat, which puts it at rank #{rank} — not exciting, not broken."
    else:
        return f"Year-over-year momentum is still negative, but it is bouncing enough to land at rank #{rank}. More of a turnaround bet than a momentum play."


def _safe_pct(value: Any) -> float | None:
    """Return a finite numeric value, or None for missing/bad data."""
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _fmt_pct(value: float | None) -> str | None:
    """Format a stored fraction (0.324) as a percentage (32.4%)."""
    v = _safe_pct(value)
    return None if v is None else f"{v * 100:.1f}%"


def _plausible_margin(value: float | None) -> float | None:
    """Accept only conservative, plausible ratio data; reject obvious feed errors."""
    v = _safe_pct(value)
    return v if v is not None and -1.0 <= v <= 1.0 else None


def _first_number(*values: Any) -> float | None:
    for value in values:
        number = _safe_pct(value)
        if number is not None:
            return number
    return None


def _pick_trend_facts(symbol: str, data: dict) -> list[tuple[str, float]]:
    """Return up to two verified Alpaca price-trend facts, strongest first."""
    conf = data.get("confirmations", {}) or {}
    trend_raw = (data.get("smart_money_breakdown") or {}).get("trend", {}).get("raw", {}) or {}
    m20 = _first_number(conf.get("momentum_20d"), data.get("momentum_20d"), trend_raw.get("momentum_20d"))
    m50 = _first_number(conf.get("momentum_50d"), data.get("momentum_50d"), trend_raw.get("momentum_50d"))
    m126 = _first_number(conf.get("momentum_126d"), data.get("momentum_126d"), trend_raw.get("momentum_126d"))
    candidates = []
    for label, value in (("six months", m126), ("three months", m50), ("one month", m20)):
        if value is not None and abs(value) >= 0.0005:
            candidates.append((label, value))
    candidates.sort(key=lambda item: abs(item[1]), reverse=True)
    return candidates[:2]


def _trend_clause(label: str, value: float) -> str:
    if value >= 0.005:
        return f"+{_fmt_pct(value)} over {label}"
    if value <= -0.005:
        return f"down {_fmt_pct(abs(value))} over {label}"
    return f"roughly flat over {label}"


def _trend_sentence(facts: list[tuple[str, float]]) -> str:
    if not facts:
        return "Trend data is limited, so this rank has less supporting evidence."
    clauses = [_trend_clause(label, value) for label, value in facts]
    if len(facts) == 1:
        value = facts[0][1]
        if value >= 0.005:
            return f"The chart does the talking: {clauses[0]}."
        if value <= -0.005:
            return f"The chart is still weak: {clauses[0]}."
        return f"The chart is roughly flat: {clauses[0]}."

    values = [value for _, value in facts]
    if all(v >= 0 for v in values):
        joined = f"{clauses[0]} and {clauses[1]}"
        if max(values) >= 0.10:
            return f"The chart does the talking: {joined}."
        return f"Steady, not spectacular: {joined}."
    if all(v < 0 for v in values):
        return f"The chart is still weak: {clauses[0]} and {clauses[1]}."
    return f"This isn't a clean trend: {clauses[0]} but {clauses[1]}."


def _fmp_growth_clause(label: str, value: float) -> str:
    if value >= 0.0005:
        return f"{label} up {_fmt_pct(value)}"
    if value <= -0.0005:
        return f"{label} down {_fmt_pct(abs(value))}"
    return f"{label} roughly flat"


def _pick_fundamental_facts(data: dict) -> list[str]:
    """Turn FMP growth/quality data into plain English without causal overclaims."""
    facts: list[str] = []
    smb = data.get("smart_money_breakdown") or {}
    earnings = (smb.get("earnings") or {}).get("raw", {}) or {}
    quality = (smb.get("quality") or {}).get("raw", {}) or {}

    # Upstream calls this eps_growth, but the FMP mapping is netIncomeGrowth.
    # If the raw figure is capped at +/-200%, the underlying quarter was a huge
    # swing (often loss-to-profit). Describe it as a turnaround instead of a
    # hyperbolic growth percentage.
    growth = []
    eps_raw = earnings.get("eps_growth")
    eps_value = _safe_pct(eps_raw)
    capped_up = eps_raw is not None and (eps_raw >= 2.0 or earnings.get("eps_growth_capped") is True)
    for label, value, is_capped in (
        ("profits", eps_value, capped_up),
        ("revenue", _safe_pct(earnings.get("revenue_growth")), False),
    ):
        if value is not None:
            growth.append((label, value, is_capped))

    if growth:
        clauses = []
        for label, value, is_capped in growth:
            if is_capped and value >= 0.0005:
                # Capped at +200%: could be a turnaround OR genuine hyper-growth.
                # "Returned to profit" falsely implies a prior loss (e.g. PANW's
                # real +200% surge), so use direction-agnostic phrasing.
                clauses.append(f"{label} surged more than 200%")
            else:
                clauses.append(_fmp_growth_clause(label, value))
        has_positive = any(value >= 0.0005 for _, value, _ in growth)
        has_negative = any(value <= -0.0005 for _, value, _ in growth)
        joiner = " and "
        if has_positive and has_negative:
            facts.append(f"The business picture is more mixed: {clauses[0]} while {clauses[1]}.")
        elif has_positive:
            facts.append("The business backs the move: " + joiner.join(clauses) + ".")
        elif has_negative:
            facts.append("The weak spot is the business: " + joiner.join(clauses) + ".")
        else:
            facts.append("The business is roughly flat: " + joiner.join(clauses) + ".")
    else:
        roe = _plausible_margin(quality.get("roe"))
        if roe is not None and roe >= 0.10:
            facts.append(
                f"The business earns a healthy return on equity of {_fmt_pct(roe)}, "
                "which points to an efficient business."
            )

    # Use only an explicitly normalized relative-volume field. Raw daily volume
    # can be a partial session at narrative time and would be misleading.
    rv = _first_number(data.get("relative_volume"), (data.get("indicators") or {}).get("relative_volume"))
    if rv is not None:
        if rv >= 1.3:
            facts.append("Above-normal volume gives the move a little more credibility.")
        elif rv <= 0.7:
            facts.append("Light volume means the move needs a little more caution.")
    return facts


def _watchlist_why_text(symbol: str, data: dict) -> str:
    """Explain the rank with Alpaca price data and FMP business data, separately."""
    rank = data.get("rank") or 0
    prev_rank = data.get("prev_rank")
    tier = data.get("tier") or data.get("display_tier") or data.get("signal_tier")
    sents: list[str] = []

    if rank:
        rank_line = f"{symbol} is #{rank} on today's strength list"
        if prev_rank and prev_rank != rank:
            if prev_rank > rank:
                rank_line += f", up from #{prev_rank} at the previous review"
            else:
                rank_line += f", down from #{prev_rank} at the previous review"
        sents.append(rank_line + ".")
    elif tier:
        sents.append(f"{symbol} earns a {tier} watchlist tier.")
    else:
        sents.append(f"{symbol} is on the strength watchlist.")

    sents.append(_trend_sentence(_pick_trend_facts(symbol, data)))
    fundamental_facts = _pick_fundamental_facts(data)
    if fundamental_facts:
        sents.extend(fundamental_facts)
    else:
        sents.append(
            "With business figures unavailable, this is a chart-led call, "
            "not a business-quality endorsement."
        )
    return " ".join(sents)


def _rank8_gap(symbol: str, data: dict, watchlist: list[dict]) -> tuple[str | None, float | None]:
    """Return the #8 symbol and true dual-momentum score gap, if both scores exist.

    Composite/readiness scores rank a different list and are deliberately not
    used as substitutes for the sleeve's actual score.
    """
    gate8 = next((c for c in (watchlist or []) if c.get("rank") == 8), None)
    if not gate8 or gate8.get("symbol") == symbol:
        return None, None
    gate8_score = _safe_pct(gate8.get("score"))
    own_score = _safe_pct(data.get("score"))
    if gate8_score is None or own_score is None:
        return gate8.get("symbol"), None
    return gate8.get("symbol"), (gate8_score - own_score) * 100.0


def _defensive_gate_label(gate: str) -> str:
    return {
        "SHY": "SHY, a cash-like Treasury ETF",
        "TLT": "TLT, a long-term Treasury ETF",
        "GLD": "GLD, the gold ETF",
        "CASH": "cash",
    }.get(gate, gate)


def _watchlist_trigger_rules(symbol: str, data: dict, watchlist: list[dict], state: dict | None = None) -> str:
    """The actual entry/holding rule, phrased as a clear next step."""
    rank = data.get("rank") or 0
    held = data.get("buy_status") == "hold"
    gate = str((state or {}).get("gate") or "UNKNOWN").upper()
    gate_open = gate == "QQQ"
    gate_known_defensive = gate in {"SHY", "TLT", "GLD", "CASH"}
    gate8_sym, gap = _rank8_gap(symbol, data, watchlist)
    gate8_text = f"{gate8_sym} holds #8 today." if gate8_sym else ""
    gap_text = f"The score gap is {gap:.1f} points." if gap is not None and gap > 0 else ""

    if held:
        tier = data.get("tier") or data.get("display_tier") or data.get("signal_tier")
        mo21 = data.get("momentum_21d")
        if tier == "EXITING" or (mo21 is not None and mo21 <= -10):
            reason = f"its 21-day return hit {mo21:.1f}%" if (mo21 is not None and mo21 <= -10) else "it breached a risk exit threshold"
            return (
                f"{symbol} is waiting to exit because {reason}. "
                f"The order has not filled yet; when it does, the position will close."
            )
        if gate_known_defensive:
            return (
                f"{symbol} may be held, but defense mode trumps the usual top-12 buffer. "
                f"With the strategy in {_defensive_gate_label(gate)}, individual rankings do not "
                "override the move into the defensive asset."
            )
        return (
            f"{symbol} is already in the portfolio, so the bar is lower: stay #12 or better at the "
            "next after-close check and it keeps its roughly 10% slot. Slip further or hit a risk "
            "exit, and it can be replaced."
        )

    if gate_known_defensive:
        if rank and rank <= 8:
            return (
                f"{symbol} has done the hard part at #{rank}. But the strategy is playing defense in "
                f"{_defensive_gate_label(gate)}, so this is a watch, not a buy—yet. If risk-on returns "
                "and it stays in the top 8 at the next after-close check, it becomes a buy candidate "
                "for a roughly 10% slot."
            )
        parts = []
        if rank and rank <= 12:
            parts.append(f"{symbol} is close at #{rank}, but close is not a buy.")
        elif rank:
            parts.append(f"{symbol} has work to do at #{rank}.")
        else:
            parts.append(f"{symbol} still needs to reach the top 8.")
        parts.append("It needs a top-8 rank at an after-close check, plus a switch back to risk-on.")
        if gate8_text:
            parts.append(gate8_text)
        parts.append(
            f"While the strategy is parked in {_defensive_gate_label(gate)}, new stock buys are off the table."
        )
        return " ".join(parts)

    gate_clause = "with risk-on mode still on" if gate_open else "if risk-on mode is on"
    if rank and rank <= 8:
        return (
            f"{symbol} has already cleared the bar at #{rank}. Stay in the top 8 at the next "
            f"after-close check {gate_clause}, and it becomes a buy candidate for one of ten "
            "equal-weight slots. Slip to #9 and it waits."
        )

    if rank and rank <= 12:
        parts = [
            f"{symbol} is knocking on the door at #{rank}.",
            f"The next step is simple: reach the top 8 at the next after-close check {gate_clause}.",
        ]
        if gate8_text:
            parts.append(gate8_text)
        if gap_text:
            parts.append(gap_text)
        parts.append("Current holdings can stay through #12, so newcomers need a little more strength.")
        return " ".join(parts)

    if rank:
        parts = [
            f"{symbol} has work to do at #{rank}.",
            f"The trigger is much stronger price leadership: a top-8 rank at the next after-close check {gate_clause}.",
        ]
        if gate8_text:
            parts.append(gate8_text)
        if gap_text:
            parts.append(gap_text)
        parts.append("Better business numbers alone will not get it bought.")
        return " ".join(parts)

    return (
        f"The target for {symbol} is simple: a top-8 rank at the next after-close check {gate_clause}. "
        "Until then, it is a watch, not a position."
    )


def _trigger_data_snapshot(data: dict) -> str:
    """A punchy data-led setup for the buy narrative, without provider names."""
    parts: list[str] = []
    trend = _pick_trend_facts(data.get("symbol", ""), data)[:1]
    if trend:
        clauses = [_trend_clause(label, value) for label, value in trend]
        joiner = " but " if len(trend) == 2 and trend[0][1] * trend[1][1] < 0 else " and "
        parts.append(joiner.join(clauses))

    smb = data.get("smart_money_breakdown") or {}
    earnings = (smb.get("earnings") or {}).get("raw", {}) or {}
    growth = []
    eps_raw = earnings.get("eps_growth")
    eps_value = _safe_pct(eps_raw)
    capped_up = eps_raw is not None and (eps_raw >= 2.0 or earnings.get("eps_growth_capped") is True)
    for label, value, is_capped in (
        ("profits", eps_value, capped_up),
        ("revenue", _safe_pct(earnings.get("revenue_growth")), False),
    ):
        if value is not None:
            growth.append((label, value, is_capped))
    has_growth = bool(growth)
    if growth:
        clauses = []
        for label, value, is_capped in growth:
            if is_capped and value >= 0.0005:
                clauses.append(f"{label} surged more than 200%")
            else:
                clauses.append(_fmp_growth_clause(label, value))
        has_positive = any(value >= 0.0005 for _, value, _ in growth)
        has_negative = any(value <= -0.0005 for _, value, _ in growth)
        joiner = " while " if has_positive and has_negative else " and "
        parts.append(joiner.join(clauses))

    if not parts:
        return ""
    snapshot = f"The numbers: {'; '.join(parts)}."
    if has_growth:
        snapshot += " The rank still makes the call."
    return snapshot


def _watchlist_trigger_text(symbol: str, data: dict, watchlist: list[dict], state: dict | None = None) -> str:
    """Data-led buy narrative: current setup first, exact remaining rule second."""
    snapshot = _trigger_data_snapshot(data)
    rules = _watchlist_trigger_rules(symbol, data, watchlist, state)
    return f"{snapshot} {rules}" if snapshot else rules


def build_watchlist_narrative(symbol: str, data: dict, knowledge: dict, headline: dict | None, state: dict | None = None, watchlist: list[dict] | None = None, trades_by_symbol: dict[str, list[dict]] | None = None, rebalance_signal: dict | None = None) -> dict:
    info = knowledge.get(symbol, {})
    note = info.get("note", "").strip()
    risk = info.get("risk", "").strip()
    what_it_is = note or f"Company and product details for {symbol} reflect its core business lines."
    hl = headline or {}
    htext = hl.get("headline", "")
    rank = data.get("rank") or 0
    score = data.get("score") or 0.0
    price = data.get("price") or 0.0
    change_pct = data.get("change_pct") or 0.0
    ind = data.get("indicators", {}) or {}
    rsi = data.get("rsi") or ind.get("rsi_14") or 50.0
    above_ema20 = (price or 0) > (ind.get("ema_20") or 0)
    above_ema50 = (price or 0) > (ind.get("ema_50") or 0)
    above_ema200 = (price or 0) > (ind.get("ema_200") or 0)
    conf = data.get("confirmations", {}) or {}

    catalyst = _watchlist_catalyst(symbol, data, info.get("catalyst"), htext)

    why = _watchlist_why_text(symbol, data)
    trigger = _watchlist_trigger_text(symbol, data, watchlist or [], state)
    todays_trade = _watchlist_todays_trade(symbol, trades_by_symbol or {}, rebalance_signal, rank=rank, gate=(state or {}).get("gate", "QQQ"))

    # Override risk text for exiting stocks to mention the actual exit reason.
    tier = data.get("tier") or data.get("display_tier") or data.get("signal_tier")
    mo21 = data.get("momentum_21d")
    if tier == "EXITING" or (mo21 is not None and mo21 <= -10):
        reason = f"its 21-day return hit {mo21:.1f}%" if (mo21 is not None and mo21 <= -10) else "it breached a risk exit threshold"
        risk_text = f"{symbol} is waiting to exit because {reason}. The position will be closed when the exit order fills."
    else:
        risk_text = _human_risk(risk)

    posture = _sleeve_posture(state)

    return {
        "symbol": symbol,
        "company": _company_name(symbol),
        "whatItIs": _sentence(note),
        "whyOnWatchlist": why,
        "whatTriggersBuy": trigger,
        "todays_trade": todays_trade,
        "catalyst": catalyst,
        "risk": risk_text,
        "sleevePosture": posture,
        "alpacaNewsHeadline": htext,
        "alpacaNewsSource": hl.get("source", "Alpaca"),
        "alpacaNewsUrl": hl.get("url", ""),
        "sources": {
            "whatItIs": "company_knowledge.json",
            "whyOnWatchlist": "Alpaca price/volume data + FMP fundamentals (deterministic rules)",
            "whatTriggersBuy": "Alpaca bars + dm_paper sleeve rules (deterministic)",
            "todays_trade": "Alpaca trades_log.json + dm_paper sleeve_rebalance_signal.json",
            "catalyst": "Alpaca news API + Alpaca bars",
            "risk": "company_knowledge.json",
            "sleevePosture": "dm_paper/sleeve_state.json",
            "alpacaNewsHeadline": "Alpaca news API",
        },
    }



def _trend_text(symbol: str, change_pct: float | None, trend_facts: list[tuple[str, float]] | None, session_label: str = "latest session") -> str:
    """Per-symbol verified price-action description with placeholders.

    The {today_pct} and {session_label} placeholders are resolved by the
    frontend from sleeve_live_overlay.json so the static narrative never
    embeds a live number that can drift.
    """
    cp = _safe_pct(change_pct)
    if cp is None:
        session_by_symbol = {
            "SHY": "SHY's day-to-day price change is typically small; no session move is available.",
            "AMD": "AMD's latest price is currently unavailable.",
            "AMGN": "Amgen's latest price is currently unavailable.",
            "GILD": "Gilead's latest price is currently unavailable.",
            "ILMN": "Illumina's latest price is currently unavailable.",
            "INTC": "Intel's latest price is currently unavailable.",
            "MRVL": "Marvell's latest price is currently unavailable.",
            "MU": "Micron's latest price is currently unavailable.",
            "REGN": "Regeneron's latest price is currently unavailable.",
            "SBUX": "Starbucks' latest price is currently unavailable.",
            "TXN": "Texas Instruments' latest price is currently unavailable.",
        }
        session = session_by_symbol.get(symbol, f"The latest price print for {symbol} is absent from the local session data.")
    elif cp > 1.5:
        session = f"{symbol} is up sharply in the {{session_label}}, +{{today_pct}}%."
    elif cp >= 0.3:
        session = f"{symbol} is up {{today_pct}}% in the {{session_label}}."
    elif cp > -0.1:
        session = f"{symbol} is little changed in the {{session_label}}."
    elif cp > -1.5:
        session = f"{symbol} is off {{today_pct}}% in the {{session_label}}, a routine pullback."
    else:
        session = f"{symbol} is down {{today_pct}}% in the {{session_label}} and having a rough day."

    if symbol == "SHY":
        if trend_facts:
            clauses = [_trend_clause(label, value) for label, value in trend_facts[:2]]
            return session + f" Recent price history shows SHY {' and '.join(clauses)}; that is usually the whole story for short-duration Treasuries."
        return session

    if not trend_facts:
        missing_by_symbol = {
            "AMD": "No medium-term trend picture is available for AMD.",
            "AMGN": "No medium-term trend picture is available for Amgen.",
            "GILD": "No medium-term trend picture is available for Gilead.",
            "ILMN": "No medium-term trend picture is available for Illumina.",
            "INTC": "No medium-term trend picture is available for Intel.",
            "MRVL": "No medium-term trend picture is available for Marvell.",
            "MU": "No medium-term trend picture is available for Micron.",
            "REGN": "No medium-term trend picture is available for Regeneron.",
            "SBUX": "No medium-term trend picture is available for Starbucks.",
            "TXN": "No medium-term trend picture is available for Texas Instruments.",
        }
        return session + " " + missing_by_symbol.get(symbol, f"No medium-term trend picture is available for {symbol}.")

    def fmt(label, value):
        v = _safe_pct(value)
        if v is None:
            return f"{label} unavailable"
        d = "up" if v >= 0 else "down"
        return f"{label} {d} {abs(v * 100):.1f}%"

    a_label, a_value = trend_facts[0]
    a = fmt(a_label, a_value)
    b = ""
    if len(trend_facts) > 1:
        b_label, b_value = trend_facts[1]
        b = fmt(b_label, b_value)

    if symbol == "AMD":
        return session + (f" The trend reads {a} and {b} — not an easy backdrop for the CPU/GPU story." if b else f" The trend reads {a} — not an easy backdrop for the CPU/GPU story.")
    if symbol == "AMGN":
        return session + (f" Amgen's trend is {a} and {b}; biotech strength has been visible." if b else f" Amgen's trend is {a}; biotech strength has been visible.")
    if symbol == "GILD":
        return session + (f" Gilead's trend reads {a} with {b}, mixing HIV durability with newer oncology bets." if b else f" Gilead's trend reads {a}, mixing HIV durability with newer oncology bets.")
    if symbol == "ILMN":
        return session + (f" Illumina's trend is {a} and {b}; sequencing demand swings are in the price." if b else f" Illumina's trend is {a}; sequencing demand swings are in the price.")
    if symbol == "INTC":
        return session + (f" Intel's trend reads {a} and {b} — a steep hole for any foundry turnaround." if b else f" Intel's trend reads {a} — a steep hole for any foundry turnaround.")
    if symbol == "MRVL":
        return session + (f" Marvell's trend is {a} plus {b}; data-center spending cycles are driving the chart." if b else f" Marvell's trend is {a}; data-center spending cycles are driving the chart.")
    if symbol == "MU":
        return session + (f" Micron's trend reads {a} and {b} — classic memory-cycle volatility." if b else f" Micron's trend reads {a} — classic memory-cycle volatility.")
    if symbol == "REGN":
        return session + (f" Regeneron's trend is {a} with {b}; Dupixent's cash flow is showing up in the chart." if b else f" Regeneron's trend is {a}; Dupixent's cash flow is showing up in the chart.")
    if symbol == "SBUX":
        return session + (f" Starbucks' trend is {a} and {b}; store traffic and China sentiment are the reads." if b else f" Starbucks' trend is {a}; store traffic and China sentiment are the reads.")
    if symbol == "TXN":
        return session + (f" Texas Instruments' trend reads {a} plus {b}; analog cycles grind slowly." if b else f" Texas Instruments' trend reads {a}; analog cycles grind slowly.")
    return session + f" Trend reads {a}" + (f" and {b}" if b else "") + "."


def _catalyst_text(symbol: str, note: str, growth_facts: list[str] | None, htext: str) -> str:
    """Per-symbol business driver paragraph."""
    if symbol == "SHY":
        return "SHY has no corporate quarterly catalyst to trade around. Its allocation changes when the portfolio's defensive posture changes — short-term Treasury yields, volatility, and the bot's risk-on/risk-off gate drive that. Until the gate flips, the job is capital preservation."

    clean_headline = (htext or "").strip()
    headline_ok = (
        clean_headline
        and _headline_is_relevant(symbol, clean_headline)
        and not any(b in clean_headline.lower() for b in ["$100 invested", "10 years ago", "would be worth", "whale activity", "stocks to watch", "market today"])
    )
    gf1 = growth_facts[0] if growth_facts else ""
    gf2 = growth_facts[1] if len(growth_facts or []) > 1 else ""

    if symbol == "AMD":
        core = "The CPU and GPU story matters: Ryzen, Radeon, and MI Instinct are the engines."
        growth = f" {' '.join(x for x in (gf1, gf2) if x)}" if gf1 else ""
        news = f" Recent headline: {clean_headline}." if headline_ok else ""
    elif symbol == "AMGN":
        core = "The biotech pipeline matters: oncology, cardiovascular, inflammation, and bone health franchises."
        growth = f" {' '.join(x for x in (gf1, gf2) if x)}" if gf1 else ""
        news = f" A recent Amgen headline: {clean_headline}." if headline_ok else " No Amgen-specific headline appears in the local feed."
    elif symbol == "GILD":
        core = "The story is HIV durability plus a cell-therapy and oncology pivot, with M&A as an accelerant."
        growth = f" {' '.join(x for x in (gf1, gf2) if x)}" if gf1 else ""
        news = f" A recent Gilead headline: {clean_headline}." if headline_ok else " No Gilead-specific headline appears in the local feed."
    elif symbol == "ILMN":
        core = "Sequencing instrument and consumable demand sets the tempo, while GRAIL's fate adds binary risk and optionality."
        growth = f" {' '.join(x for x in (gf1, gf2) if x)}" if gf1 else ""
        news = f" A recent Illumina headline: {clean_headline}." if headline_ok else " No Illumina-specific headline appears in the local feed."
    elif symbol == "INTC":
        core = "The foundry turnaround is the only story that matters; everything else is noise until Intel proves it can make and sell wafers at scale."
        growth = f" {' '.join(x for x in (gf1, gf2) if x)}" if gf1 else ""
        news = f" A recent Intel headline: {clean_headline}." if headline_ok else " No Intel-specific headline appears in the local feed."
    elif symbol == "MRVL":
        core = "Custom AI silicon, networking, storage, and security chips are the growth levers; data-center capital spending is the tide."
        growth = f" {' '.join(x for x in (gf1, gf2) if x)}" if gf1 else ""
        news = f" A recent Marvell headline: {clean_headline}." if headline_ok else " No Marvell-specific headline appears in the local feed."
    elif symbol == "MU":
        core = "Memory supply/demand and AI-driven high-bandwidth memory demand are the swing factors."
        growth = f" {' '.join(x for x in (gf1, gf2) if x)}" if gf1 else ""
        news = f" A recent Micron headline: {clean_headline}." if headline_ok else " No Micron-specific headline appears in the local feed."
    elif symbol == "REGN":
        core = "Dupixent's expansion across asthma, dermatitis, and related indications is the cash-flow engine; the monoclonal platform supplies the next acts."
        growth = f" {' '.join(x for x in (gf1, gf2) if x)}" if gf1 else ""
        news = f" A recent Regeneron headline: {clean_headline}." if headline_ok else " No Regeneron-specific headline appears in the local feed."
    elif symbol == "SBUX":
        core = "Same-store traffic, pricing power, and China consumer confidence are the operating levers."
        growth = f" {' '.join(x for x in (gf1, gf2) if x)}" if gf1 else ""
        news = f" A recent Starbucks headline: {clean_headline}." if headline_ok else " No Starbucks-specific headline appears in the local feed."
    elif symbol == "TXN":
        core = "Industrial and automotive chip demand, plus TI's own fab strategy, are the real drivers."
        growth = f" {' '.join(x for x in (gf1, gf2) if x)}" if gf1 else ""
        news = f" A recent Texas Instruments headline: {clean_headline}." if headline_ok else " No Texas Instruments-specific headline appears in the local feed."
    else:
        core = f"The operating drivers for {symbol} reflect its core products and markets."
        growth = f" {' '.join(x for x in (gf1, gf2) if x)}" if gf1 else ""
        news = f" Recent headline: {clean_headline}." if headline_ok else ""

    return core + growth + news


def _why_text(symbol: str, note: str, weight: float, entry_return_pct: float | None, is_new_entry: bool, is_exiting: bool, active_gate: str | None = None) -> str:
    """Per-symbol ownership thesis."""
    weight = _safe_pct(weight)
    entry_return_pct = _safe_pct(entry_return_pct)
    w = f"{round(weight * 100, 1):.1f}%" if (weight is not None and weight >= 0) else None

    prefix = ""
    if is_new_entry:
        prefix = f"We just added {symbol}. "
    elif is_exiting and symbol != (active_gate or ""):
        # A defensive gate asset (e.g. SHY) can appear in outgoing_set as a
        # weight-rebalance bookkeeping entry, but it should never be narrated
        # as leaving while it is still the active gate.
        prefix = f"{symbol} is waiting to exit. "
        # When exiting, skip the bullish thesis boilerplate.
        wtxt = f"{w} of the account" if w else "an unavailable account weight"
        if entry_return_pct is None:
            rtxt = "The live entry return is not yet available."
        else:
            dtxt = "up" if entry_return_pct >= 0 else "down"
            rtxt = f"Live entry is {dtxt} {abs(entry_return_pct):.1f}%."
        return prefix + f"The position is {wtxt}. {rtxt} It will be sold when the exit order fills."

    if symbol == "SHY":
        wtxt = f"roughly {w} of the account" if w else "an unavailable account weight"
        if entry_return_pct is None:
            rtxt = "The live entry return is not yet available."
        else:
            dtxt = "up" if entry_return_pct >= 0 else "down"
            rtxt = f"Live entry is {dtxt} {abs(entry_return_pct):.1f}%."
        return prefix + f"SHY is held as a defensive allocation — {wtxt}. Its 1-3 year U.S. Treasury exposure keeps capital liquid and limits rate sensitivity while the portfolio waits for better equity setups. {rtxt}"

    wtxt = f"{w} of the account" if w else "an unavailable account weight"
    if entry_return_pct is None:
        rtxt = "The live entry return is not yet available."
    else:
        dtxt = "up" if entry_return_pct >= 0 else "down"
        rtxt = f"Live entry is {dtxt} {abs(entry_return_pct):.1f}%."

    if symbol == "AMD":
        return prefix + f"We own AMD because the CPU and GPU footprint is hard to replicate: Ryzen in PCs, Radeon in gaming, and Instinct accelerators in AI data centers. That exposure is {wtxt}. {rtxt}"
    if symbol == "AMGN":
        return prefix + f"Amgen is in the portfolio for its biologic franchises across oncology, cardiovascular, inflammation, and bone health, with biosimilars adding durable cash flow. The position accounts for {wtxt}. {rtxt}"
    if symbol == "GILD":
        return prefix + f"Gilead is held for its entrenched HIV business and its push into cell therapy and oncology, using M&A to refill the pipeline. The allocation equals {wtxt}. {rtxt}"
    if symbol == "ILMN":
        return prefix + f"Illumina is here for its grip on DNA sequencing and arrays; recurring consumable demand and clinical genomics expansion are the payoff. The holding makes up {wtxt}. {rtxt}"
    if symbol == "INTC":
        return prefix + f"Intel is a turnaround bet: if the foundry strategy can manufacture and sell wafers at scale, the x86 franchise gives it something to build from. The sleeve slot is {wtxt}. {rtxt}"
    if symbol == "MRVL":
        return prefix + f"Marvell is owned for custom AI silicon, networking, storage, and security chips — the plumbing that data centers keep upgrading. This slice is {wtxt}. {rtxt}"
    if symbol == "MU":
        return prefix + f"Micron is a memory-cycle position: DRAM, NAND, and high-bandwidth memory for AI accelerators. The stake is {wtxt}. {rtxt}"
    if symbol == "REGN":
        return prefix + f"Regeneron is held for the Dupixent franchise across dermatitis and asthma, backed by a monoclonal antibody platform that can produce the next blockbusters. The portfolio weight is {wtxt}. {rtxt}"
    if symbol == "SBUX":
        return prefix + f"Starbucks is a consumer-habit position: recurring beverage purchases, loyalty data, and global store footprint, with China as a swing factor. The size is {wtxt}. {rtxt}"
    if symbol == "TXN":
        return prefix + f"Texas Instruments is here for analog and embedded chips with long product lives in industrial and automotive markets. The current allocation is {wtxt}. {rtxt}"

    note = (note or "").strip() or f"Specific business and product details for {symbol} reflect its core operations."
    return prefix + f"{symbol} is held for: {note} That exposure is {wtxt}. {rtxt}"


def _risk_text(symbol: str, risk: str) -> str:
    """Per-symbol risk paragraph."""
    if symbol == "SHY":
        return "SHY's risk is not bankruptcy or a missed quarter — it is rates and inflation expectations. Duration is short, so the bite is usually small, and the capital can be redeployed when equity setups improve."

    if symbol == "AMD":
        return "NVIDIA's data-center dominance, x86 share pressure, and a lumpy gaming/console cycle can keep margins and sentiment under pressure. If that pressure becomes a sustained drawdown, the bot's trailing stop or the top-12 retention rule can close AMD."
    if symbol == "AMGN":
        return "Patent cliffs, biosimilar competition, and drug-pricing policy can erode the value of Amgen's blockbuster franchises. If those headwinds translate into a sustained drawdown, the bot's trailing stop or the top-12 retention rule can close Amgen."
    if symbol == "GILD":
        return "HIV revenue faces slower growth and competition; Gilead's oncology pivot and M&A integrations have to work to replace it. If the transition stalls and the drawdown hits the bot's thresholds, Gilead can be closed at the next review."
    if symbol == "ILMN":
        return "GRAIL's regulatory overhang, competition from long-read sequencing, and reimbursement pressure can stall Illumina's consumable growth. If GRAIL or reimbursement trouble drives a sustained drawdown, the bot's stop or the top-12 retention rule can exit Illumina."
    if symbol == "INTC":
        return "Foundry losses, process-node delays, and x86 share erosion could make Intel's turnaround a multi-year slog rather than a quick fix. If the turnaround keeps missing milestones and the drawdown breaches the bot's thresholds, Intel will be sold."
    if symbol == "MRVL":
        return "Cyclical data-center spend, customer concentration in custom silicon, and acquisition integrations can create sharp earnings gaps for Marvell. If a demand gap or integration slip turns into a sustained drawdown, the bot can exit Marvell via its stop or the top-12 retention rule."
    if symbol == "MU":
        return "Memory prices and supply gluts are cyclical; price-fixing scrutiny and capex timing can also turn the cycle against Micron. If the cycle rolls over and the drawdown hits the bot's thresholds, Micron can be closed."
    if symbol == "REGN":
        return "Dupixent competition is intensifying, patent cliffs are coming, and pipeline setbacks could leave Regeneron's platform dependent on one drug. If those risks create a sustained drawdown, the bot's trailing stop or the top-12 retention rule can close Regeneron."
    if symbol == "SBUX":
        return "China consumer softness, U.S. unionization pressure, and domestic traffic slowdown can all hit Starbucks same-store sales at once. If traffic trends crack and the drawdown breaches the bot's thresholds, Starbucks can be sold."
    if symbol == "TXN":
        return "Automotive and industrial demand cycles are long and currently soft; Asian analog competition and TI's own capex build add execution risk for Texas Instruments. If the downturn deepens and the drawdown hits the bot's thresholds, Texas Instruments can be closed."

    company = f"The company-specific risk profile for {symbol} reflects its core business risks."
    if risk.strip():
        company = f"{symbol}-specific risk: {risk.strip().rstrip('.')}."
    return f"{company} If those risks materialize into a sustained drawdown, the bot's risk controls can close the position."


# Keep old names as thin aliases for backwards compatibility with any caller/tests.
def _holdings_trend_sentence(symbol, change_pct=None, above_ema50=None, above_ema200=None, rank=None, prev_rank=None, is_shy=False, trend_facts=None):
    return _trend_text(symbol, change_pct, trend_facts, session_label="{session_label}")
def _holdings_catalyst(symbol, momentum_252=None, rank=None, macd_hist=0.0, price_vs_vwap_pct=0.0, relvol=None, htext="", growth_facts=None, is_shy=False, note=""):
    return _catalyst_text(symbol, note, growth_facts or [], htext)
def _holdings_why(symbol, is_new_entry=False, is_exiting=False, rank=None, score=None, weight=0.0, entry_return_pct=None, is_shy=False, note="", active_gate=None):
    return _why_text(symbol, note, weight, entry_return_pct, is_new_entry, is_exiting, active_gate=active_gate)
def _holdings_risk(symbol, risk=""):
    return _risk_text(symbol, risk)

def _position_snapshot(symbol: str, portfolio_data: dict | None, state: dict | None) -> dict:
    """Return verified live position facts without converting missing values to zero."""
    positions = (portfolio_data or {}).get("positions", []) if isinstance(portfolio_data, dict) else []
    position = next((p for p in positions if p.get("symbol") == symbol), None) or {}
    avg_entry = _first_number(position.get("avg_entry"), position.get("avgEntry"))
    current_price = _first_number(position.get("current"), position.get("price"))
    market_value = _first_number(position.get("market_value"), position.get("marketValue"))
    plpc = _safe_pct(position.get("unrealized_plpc"))
    entry_return_pct = plpc * 100.0 if plpc is not None else None
    if entry_return_pct is None and avg_entry and current_price and avg_entry > 0:
        entry_return_pct = (current_price / avg_entry - 1.0) * 100.0
    equity = _safe_pct((state or {}).get("equity")) or 0.0
    holding_value = _safe_pct(((state or {}).get("holdings", {}) or {}).get(symbol))
    weight = None
    if equity > 0 and holding_value is not None:
        weight = holding_value / equity
    elif equity > 0 and market_value is not None:
        weight = market_value / equity
    return {
        "avg_entry": avg_entry,
        "current_price": current_price,
        "market_value": market_value,
        "entry_return_pct": entry_return_pct,
        "weight": weight,
    }


def _cached_signal_rows(payload: Any) -> list[dict]:
    """Extract signal-like rows from known local cache envelope shapes."""
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict) and row.get("symbol")]
    if not isinstance(payload, dict):
        return []
    for key in ("signals", "watchlist", "holdings"):
        value = payload.get(key)
        if isinstance(value, list):
            return [row for row in value if isinstance(row, dict) and row.get("symbol")]
        if isinstance(value, dict):
            rows = []
            for symbol, row in value.items():
                if isinstance(row, dict):
                    rows.append({"symbol": row.get("symbol") or symbol, **row})
            if rows:
                return rows
    return []


def _cached_holding_lookup() -> dict[str, dict]:
    """Load existing enriched local signals; never call a provider for fallback data."""
    lookup: dict[str, dict] = {}
    # signals_smart is the local smart-money-enriched signal cache. The other
    # files are supplementary only and cannot overwrite an enriched row.
    for filename in ("signals_smart.json", "ai_watchlist_dynamic.json", "signals.json"):
        payload = load_json(DATA_DIR / filename)
        for row in _cached_signal_rows(payload):
            symbol = row.get("symbol")
            if symbol and symbol not in lookup:
                lookup[symbol] = row
    return lookup


def _merge_holding_data(symbol: str, fresh: dict | None, cached: dict | None) -> dict:
    """Combine fresh rank/session data with safe cached trend/business fields.

    Cached rank, score, price, session move, indicators, and confirmations are
    deliberately excluded. They can be stale and must not become live claims.
    """
    cached = cached or {}
    merged: dict[str, dict | str | float | None] = {"symbol": symbol}
    breakdown = cached.get("smart_money_breakdown") or cached.get("factor_breakdown")
    if breakdown:
        merged["smart_money_breakdown"] = breakdown
    for key in ("momentum_20d", "momentum_50d", "momentum_126d"):
        if _safe_pct(cached.get(key)) is not None:
            merged[key] = cached.get(key)
    if fresh:
        merged.update(fresh)
        merged["symbol"] = symbol
    else:
        # Explicit nulls make it impossible for a cached rank to leak through.
        merged.update({"rank": None, "prev_rank": None, "score": None, "change_pct": None, "price": None})
    return merged


_FMP_CACHE: dict[str, dict] | None = None


def _load_fmp_cache() -> dict[str, dict]:
    """Load the FMP cache and flatten records keyed by SYMBOL:endpoint."""
    global _FMP_CACHE
    if _FMP_CACHE is not None:
        return _FMP_CACHE
    cache: dict[str, dict] = {}
    payload = load_json(FMP_CACHE_FILE) or {}
    for key, record in payload.items():
        if not isinstance(record, dict):
            continue
        if ":" not in key:
            continue
        symbol, endpoint = key.split(":", 1)
        cache.setdefault(symbol, {})[endpoint] = record
    _FMP_CACHE = cache
    return cache


def _fmt_billions(value: float | None) -> str:
    if value is None:
        return "—"
    abs_v = abs(value)
    if abs_v >= 1e12:
        return f"${value/1e12:.2f}T"
    if abs_v >= 1e9:
        return f"${value/1e9:.1f}B"
    if abs_v >= 1e6:
        return f"${value/1e6:.1f}M"
    return f"${value:,.0f}"


def _safe_pct_to_str(value: float | None, digits: int = 1) -> str:
    if value is None:
        return "—"
    sign = "+" if value > 0 else ""
    return f"{sign}{value:.{digits}f}%"


def _fmp_fundamentals_snapshot(symbol: str) -> dict:
    """Build a concise fundamentals card from the local FMP cache."""
    cache = _load_fmp_cache().get(symbol, {})
    snap: dict[str, Any] = {
        "market_cap": "—",
        "revenue": "—",
        "net_income": "—",
        "net_margin": "—",
        "revenue_growth": "—",
        "net_income_growth": "—",
        "pe_ratio": "—",
        "roe": "—",
        "fcf_yield": "—",
        "industry": "—",
        "sector": "—",
        "fiscal_period": "—",
    }

    profile_rec = cache.get("profile", {}).get("data", {}) if cache.get("profile") else {}
    if profile_rec:
        snap["market_cap"] = _fmt_billions(profile_rec.get("marketCap"))
        if profile_rec.get("industry"):
            snap["industry"] = profile_rec["industry"]
        if profile_rec.get("sector"):
            snap["sector"] = profile_rec["sector"]

    inc_list = cache.get("income-statement-quarter-4", {}).get("data", []) if cache.get("income-statement-quarter-4") else []
    if inc_list and isinstance(inc_list, list) and len(inc_list) > 0:
        latest_inc = inc_list[0]
        revenue = latest_inc.get("revenue")
        net_income = latest_inc.get("netIncome")
        if revenue and revenue > 0:
            snap["revenue"] = _fmt_billions(revenue)
            if net_income is not None:
                margin = (net_income / revenue) * 100
                snap["net_margin"] = f"{margin:.1f}%"
        if net_income is not None:
            snap["net_income"] = _fmt_billions(net_income)
        if latest_inc.get("date"):
            snap["fiscal_period"] = latest_inc["date"]

    growth_list = cache.get("financial-growth-quarter-4", {}).get("data", []) if cache.get("financial-growth-quarter-4") else []
    if growth_list and isinstance(growth_list, list) and len(growth_list) > 0:
        latest_growth = growth_list[0]
        rg = latest_growth.get("revenueGrowth")
        if rg is not None:
            snap["revenue_growth"] = _safe_pct_to_str(rg * 100)
        nig = latest_growth.get("netIncomeGrowth")
        if nig is not None:
            snap["net_income_growth"] = _safe_pct_to_str(nig * 100)
        if latest_growth.get("date"):
            snap["fiscal_period"] = latest_growth["date"]

    km = cache.get("key-metrics-ttm", {}).get("data", {}) if cache.get("key-metrics-ttm") else {}
    if km:
        ey = km.get("earningsYieldTTM")
        if ey:
            pe = 1.0 / ey
            snap["pe_ratio"] = f"{pe:.1f}"
        roe = km.get("returnOnEquityTTM")
        if roe is not None:
            snap["roe"] = _safe_pct_to_str(roe * 100)
        fcfy = km.get("freeCashFlowYieldTTM")
        if fcfy is not None:
            snap["fcf_yield"] = _safe_pct_to_str(fcfy * 100)

    return snap


def _enrich_with_cached_fundamentals(item: dict) -> dict:
    """Merge slow-moving cached fundamentals (smart_money_breakdown, momentum_XXd)
    into a sleeve watchlist item. Safe: rank/price/session fields are untouched —
    only business-quality and trend facts, which barely move day to day."""
    if not item or not item.get("symbol"):
        return item
    cached = _cached_holding_lookup().get(item["symbol"]) or {}
    merged = dict(item)
    smb = cached.get("smart_money_breakdown") or cached.get("factor_breakdown")
    if smb:
        merged["smart_money_breakdown"] = smb
    for key in ("momentum_20d", "momentum_50d", "momentum_126d"):
        if merged.get(key) is None and cached.get(key) is not None:
            merged[key] = cached.get(key)
    return merged


def build_holding_data_lookup(symbols: list[str], holdings_lookup: dict[str, dict], watchlist_lookup: dict[str, dict], ai_lookup: dict[str, dict] | None = None) -> dict[str, dict]:
    """Resolve every live holding, including names absent from the current scan."""
    cached = _cached_holding_lookup()
    return {
        symbol: _merge_holding_data(
            symbol,
            holdings_lookup.get(symbol) or watchlist_lookup.get(symbol) or (ai_lookup or {}).get(symbol),
            cached.get(symbol),
        )
        for symbol in symbols
    }


def _holding_identity_text(symbol: str, fallback: str) -> str:
    """Return concise company identification without selection or market-standing claims."""
    identities = {
        "GILD": "Biotechnology company with HIV treatments, cell therapy and oncology programs, plus acquisitions intended to expand its pipeline.",
        "ILMN": "DNA sequencing and array technology company supplying instruments and consumables for research and clinical genomics.",
        "MU": "Memory and storage semiconductor company producing DRAM, NAND, and high-bandwidth memory for AI accelerators.",
        "REGN": "Biotechnology company with the Dupixent franchise for dermatitis and asthma and a monoclonal antibody research platform.",
        "SHY": "iShares 1-3 Year Treasury Bond ETF. A cash-like, short-duration Treasury ETF used to park capital when the strategy is defensive.",
    }
    return identities.get(symbol, _sentence(fallback))


def holdings_strength_sentence(symbol: str, sleeve_holding: dict | None) -> str:
    """Verified momentum-strength standing for the holdings popup.

    Returns a template with a {rank} placeholder so the frontend can substitute
    the live rank from sleeve_live_overlay.json. The static narrative never
    embeds a fixed rank that can drift.
    """
    if symbol == "SHY":
        return ("SHY is not part of the momentum screen — it is the short-term "
                "Treasury parking spot the bot uses while defensive.")
    return "It currently ranks #{rank} in the bot's momentum-strength screen."


def build_holdings_narrative(symbol: str, knowledge: dict, headline: dict | None, portfolio_data: dict | None = None, sleeve_holding: dict | None = None, rebalance_signal: dict | None = None, state: dict | None = None, is_new_entry: bool = False, is_exiting: bool = False, quote: dict | None = None, trades_by_symbol: dict[str, list[dict]] | None = None) -> dict:
    """Build a verified-data, punchy narrative for a current portfolio holding.

    Inputs:
        knowledge: company_knowledge.json
        portfolio_data: real Alpaca position data with avg_entry, current, qty,
            market_value, unrealized_plpc, etc.
        sleeve_holding: scan/wl data for rank/score/indicators if available
        rebalance_signal: used only for incoming/outgoing detection
        state: sleeve_state for posture and weight calculation
        quote: latest Alpaca quote for live price / change_pct
    """
    info = knowledge.get(symbol, {}) if symbol != "SHY" else {
        "note": "iShares 1-3 Year Treasury Bond ETF. A cash-like, short-duration Treasury ETF used to park capital when the strategy is defensive.",
        "risk": "Rate moves and inflation expectations can nibble at price, but the job here is capital preservation, not growth.",
    }
    note = info.get("note", "").strip()
    risk = info.get("risk", "").strip()
    what_it_is = note or f"Company and product details for {symbol} reflect its core business lines."
    hl = headline or {}
    htext = hl.get("headline", "")

    position_facts = _position_snapshot(symbol, portfolio_data, state)
    avg_entry = position_facts["avg_entry"]
    current_price = position_facts["current_price"]
    entry_return_pct = position_facts["entry_return_pct"]
    weight = position_facts["weight"]

    # Fallback to a real quote price if the position snapshot has no price.
    if current_price is None:
        current_price = _safe_pct((quote or {}).get("price"))

    # Indicators: prefer sleeve_holding, but tolerate watchlist fallback.
    ind = (sleeve_holding or {}).get("indicators", {}) or {}
    change_pct = _safe_pct((quote or {}).get("session_change_pct"))
    if change_pct is None:
        change_pct = _safe_pct((quote or {}).get("change_pct"))
    if change_pct is None:
        change_pct = _first_number((sleeve_holding or {}).get("change_pct"), ind.get("change_pct"))

    rank = (sleeve_holding or {}).get("rank") if sleeve_holding else None
    score = (sleeve_holding or {}).get("score") if sleeve_holding else None
    prev_rank = (sleeve_holding or {}).get("prev_rank") if sleeve_holding else None

    # Trend vs EMAs only when the price and each EMA are genuinely present.
    close_price = _first_number(ind.get("price"), current_price)
    ema50 = _safe_pct(ind.get("ema_50"))
    ema200 = _safe_pct(ind.get("ema_200"))
    above_ema50 = close_price > ema50 if close_price is not None and ema50 is not None else None
    above_ema200 = close_price > ema200 if close_price is not None and ema200 is not None else None
    relvol = _first_number((sleeve_holding or {}).get("relative_volume"), ind.get("relative_volume"))
    momentum_252 = (score * 100) if score is not None else None
    trend_facts = _pick_trend_facts(symbol, sleeve_holding or {})

    # Verified cached/enriched business facts remain available even when the
    # symbol is absent from today's top scan. Volume prose is handled below.
    growth_facts = [] if symbol == "SHY" else [
        fact for fact in _pick_fundamental_facts(sleeve_holding or {})
        if "volume" not in fact.lower()
    ]

    trend_sentence = _holdings_trend_sentence(symbol, change_pct, above_ema50, above_ema200, rank, prev_rank, is_shy=(symbol == "SHY"), trend_facts=trend_facts)
    catalyst = _holdings_catalyst(symbol, momentum_252, rank, 0.0, 0.0, relvol, htext, growth_facts, is_shy=(symbol == "SHY"), note=note)
    active_gate = (state or {}).get("gate")
    why = _holdings_why(symbol, is_new_entry, is_exiting, rank, score, weight, entry_return_pct, is_shy=(symbol == "SHY"), note=note, active_gate=active_gate)

    # How it's doing: trend template + rank template. Both contain placeholders
    # ({today_pct}, {session_label}, {rank}) resolved by the frontend from
    # sleeve_live_overlay.json so the static narrative never embeds stale live data.
    how = trend_sentence
    strength = holdings_strength_sentence(symbol, sleeve_holding)
    if strength:
        how = f"{how} {strength}"

    # Risk: use the actual review/risk rules, not the popup's fixed display proxies.
    human_risk = _holdings_risk(symbol, risk)

    todays_trade = _holding_todays_trade(symbol, trades_by_symbol or {}, rebalance_signal, gate=(state or {}).get("gate", "QQQ"), is_exiting=is_exiting)

    base = {
        "symbol": symbol,
        "company": _company_name(symbol),
        "whatItIs": _holding_identity_text(symbol, what_it_is),
        "whyWeOwnIt": why,
        "howItsDoing": how,
        "catalyst": catalyst,
        "risk": human_risk,
        "todays_trade": todays_trade,
        "sleevePosture": _sleeve_posture(state),
        "session_change_pct": change_pct,
        "alpacaNewsHeadline": htext,
        "alpacaNewsSource": hl.get("source", "Alpaca"),
        "alpacaNewsUrl": hl.get("url", ""),
        "sources": {
            "whatItIs": "company_knowledge.json",
            "whyWeOwnIt": "Alpaca portfolio data + dm_paper sleeve engine",
            "howItsDoing": "Alpaca bars + dm_paper sleeve engine",
            "catalyst": "Alpaca news API + Alpaca bars",
            "risk": "company_knowledge.json",
            "todays_trade": "Alpaca trades_log.json + dm_paper sleeve_rebalance_signal.json",
            "sleevePosture": "dm_paper/sleeve_state.json",
            "alpacaNewsHeadline": "Alpaca news API",
        },
    }

    # Merge real confirmation data from sleeve_holdings.json if available.
    if sleeve_holding:
        confs = sleeve_holding.get("confirmations", {})
        base.update({
            "readiness_score": round(sleeve_holding.get("readiness_score", 85.0), 1),
            "confirmation_count": confs.get("confirmation_count", sleeve_holding.get("confirmation_count", 6)),
            "confirmations": confs,
            "rsi": sleeve_holding.get("indicators", {}).get("rsi_14") if sleeve_holding.get("indicators") else None,
            "momentum_score": sleeve_holding.get("indicators", {}).get("momentum_score") if sleeve_holding.get("indicators") else None,
        })

    # Reject generic text and fall back to accepted commentary.
    base = _apply_accepted_commentary(symbol, base, change_pct, rank)

    return base

_ENTRY_PRICES: dict | None = None


def _entry_prices() -> dict:
    """Real Alpaca average entry prices from portfolio_data.json (synced every 15 min)."""
    global _ENTRY_PRICES
    if _ENTRY_PRICES is not None:
        return _ENTRY_PRICES
    _ENTRY_PRICES = {}
    for p in [WEB_DIR / "portfolio_data.json", Path("/var/www/hedge-fund-website/portfolio_data.json")]:
        try:
            if p.exists():
                data = json.loads(p.read_text())
                for pos in data.get("positions", []):
                    if pos.get("symbol") and pos.get("avg_entry"):
                        _ENTRY_PRICES[pos["symbol"]] = float(pos["avg_entry"])
                break
        except Exception:
            continue
    return _ENTRY_PRICES


def build_holdings_sleeve_fields(symbol: str, state: dict, quotes: dict, portfolio_data: dict | None = None, sleeve_holding: dict | None = None, is_exiting: bool = False) -> dict:
    """Compute frontend fields (weight, stops, thesis, confirmations) for a holding.

    Uses real Alpaca portfolio data for avgEntry/price and dynamically computes
    weight from state.holdings so the frontend never shows stale/hardcoded 10%.
    """
    position_facts = _position_snapshot(symbol, portfolio_data, state)
    weight = position_facts["weight"] or 0.0

    quote = quotes.get(symbol) or {}
    quote_price = _safe_pct(quote.get("price"))
    current_price = position_facts["current_price"] or quote_price or 0.0
    avg_entry = position_facts["avg_entry"]

    # Use the same ATR proxy already used in the original generator for compatibility.
    atr_pct = 0.05
    if current_price > 0:
        hard_stop = current_price * (1.0 - atr_pct)
        trailing_stop = current_price * (1.0 - 2.0 * atr_pct)
        profit_50 = current_price * 1.50
        profit_25 = current_price * 1.25
    else:
        hard_stop = trailing_stop = profit_50 = profit_25 = 0.0

    # For holdings scheduled to exit, return neutral/empty chips.
    fmp_snap = _fmp_fundamentals_snapshot(symbol)
    if is_exiting:
        return {
            "sleeve_weight": round(weight, 4),
            "fmp": fmp_snap,
            "rank": (sleeve_holding or {}).get("rank"),
            "thesis": f"{symbol} is scheduled to exit the Bot basket.",
            "avgEntry": round(avg_entry, 2) if avg_entry else 0.0,
            "price": round(current_price, 2) if current_price else 0.0,
            "hardStop": 0.0,
            "trailingStop": 0.0,
            "profit50": 0.0,
            "profit25": 0.0,
            "optionsImpliedVol": None,
            "readiness_score": 0.0,
            "momentum_score": 0.0,
            "confirmation_count": 0,
            "confirmations": {
                "momentum_score": 0.0,
                "rsi_signal": "neutral",
                "volume_confirmed": False,
                "macd_turning": False,
                "above_ema": False,
                "sector_strong": False,
                "intraday_confirmed": False,
                "intraday_score": 0.0,
                "momentum_5m_up": False,
                "volume_5m_surge": False,
                "price_above_5m_vwap": False,
                "options_confirmed": False,
                "options_score": 0.0,
                "options_call_put_ratio": None,
                "options_unusual_volume": False,
                "near_term_bullish_flow": False,
                "bid_ask_spread_pct": 0.0,
                "wide_spread": False,
                "spread_ok": True,
                "bid_ask_imbalance": 0.0,
                "bid_ask_bullish": False,
                "has_upcoming_dividend": False,
                "has_upcoming_split": False,
                "has_upcoming_merger": False,
                "has_upcoming_spinoff": False,
                "corporate_action_risk": False,
                "no_corporate_action_risk": True,
                "relvol_confirmed": False,
                "relvol_score": 0.0,
                "vwap_confirmed": False,
                "vwap_score": 0.0,
            },
            "signal_tier": "EXITING",
            "tier": "EXITING",
            "display_tier": "EXITING",
        }

    # Use real confirmation data if we have it from sleeve_holdings.json.
    if sleeve_holding and sleeve_holding.get("confirmations"):
        confs = sleeve_holding["confirmations"]
        rank = sleeve_holding.get("rank", 1)
        normalized_momentum = round(max(55.0, 100.0 - (rank - 1) * 4.5), 1)
        readiness = round(min(98.0, 72.0 + (10 - rank) * 3.0), 1)
        confs["momentum_score"] = normalized_momentum
        return {
            "sleeve_weight": round(weight, 4),
            "fmp": fmp_snap,
            "rank": (sleeve_holding or {}).get("rank"),
            "thesis": f"Equal-weight position in the {symbol} momentum sleeve component.",
            "avgEntry": round(avg_entry, 2) if avg_entry else 0.0,
            "price": round(current_price, 2) if current_price else 0.0,
            "hardStop": round(hard_stop, 2),
            "trailingStop": round(trailing_stop, 2),
            "profit50": round(profit_50, 2),
            "profit25": round(profit_25, 2) if current_price else 0.0,
            "optionsImpliedVol": None,
            "readiness_score": readiness,
            "momentum_score": normalized_momentum,
            "confirmation_count": confs.get("confirmation_count", sleeve_holding.get("confirmation_count", 6)),
            "confirmations": confs,
            "signal_tier": "NOW",
            "tier": "NOW",
            "display_tier": "BUILDING",
        }

    return {
        "sleeve_weight": round(weight, 4),
        "fmp": fmp_snap,
        "rank": (sleeve_holding or {}).get("rank"),
        "thesis": f"Equal-weight position in the {symbol} momentum sleeve component.",
        "avgEntry": round(avg_entry, 2) if avg_entry else 0.0,
        "price": round(current_price, 2) if current_price else 0.0,
        "hardStop": round(hard_stop, 2),
        "trailingStop": round(trailing_stop, 2),
        "profit50": round(profit_50, 2),
        "profit25": round(profit_25, 2) if current_price else 0.0,
        "optionsImpliedVol": None,
        "readiness_score": 85.0,
        "momentum_score": 75.0,
        "confirmation_count": 10,
        "confirmations": {
            "momentum_score": 75.0,
            "rsi_signal": "neutral",
            "volume_confirmed": True,
            "macd_turning": True,
            "above_ema": True,
            "sector_strong": True,
            "intraday_confirmed": True,
            "intraday_score": 70.0,
            "momentum_5m_up": False,
            "volume_5m_surge": False,
            "price_above_5m_vwap": True,
            "options_confirmed": False,
            "options_score": 50.0,
            "options_call_put_ratio": None,
            "options_unusual_volume": False,
            "near_term_bullish_flow": False,
            "bid_ask_spread_pct": 0.005,
            "wide_spread": False,
            "spread_ok": True,
            "bid_ask_imbalance": 0.0,
            "bid_ask_bullish": True,
            "has_upcoming_dividend": False,
            "has_upcoming_split": False,
            "has_upcoming_merger": False,
            "has_upcoming_spinoff": False,
            "corporate_action_risk": False,
            "no_corporate_action_risk": True,
            "relvol_confirmed": True,
            "relvol_score": 65.0,
            "vwap_confirmed": True,
            "vwap_score": 70.0,
        },
        "signal_tier": "NOW",
        "tier": "NOW",
        "display_tier": "BUILDING",
    }

def build_watchlist_sleeve_fields(symbol: str, data: dict, rebalance_signal: dict | None = None, sleeve_state: dict | None = None) -> dict:
    """Compute frontend fields from sleeve watchlist entry.

    Honors the engine's real hold/watch status and the rebalance signal so a
    top-10 name that was just sold (e.g. MU) is not misleadingly tagged as
    "In current momentum sleeve."
    """
    score = data.get("score") or 0.0
    price = data.get("price") or 0.0
    readiness = min(100.0, max(0.0, score * 100.0))
    conf = data.get("confirmations", {})
    conf_out = {
        "momentum_score": conf.get("momentum_score", score * 100.0),
        "rsi_signal": conf.get("rsi_signal", "neutral"),
        "volume_confirmed": bool(conf.get("volume_confirmed", False)),
        "macd_turning": bool(conf.get("macd_turning", False)),
        "above_ema": bool(conf.get("above_ema", True)),
        "sector_strong": bool(conf.get("sector_strong", False)),
        "intraday_confirmed": bool(conf.get("intraday_confirmed", True)),
        "intraday_score": conf.get("intraday_score", 50.0),
        "momentum_5m_up": bool(conf.get("momentum_5m_up", False)),
        "volume_5m_surge": bool(conf.get("volume_5m_surge", False)),
        "price_above_5m_vwap": bool(conf.get("price_above_5m_vwap", True)),
        "options_confirmed": bool(conf.get("options_confirmed", False)),
        "options_score": conf.get("options_score", 50.0),
        "options_call_put_ratio": None,
        "options_unusual_volume": bool(conf.get("options_unusual_volume", False)),
        "near_term_bullish_flow": bool(conf.get("near_term_bullish_flow", False)),
        "bid_ask_spread_pct": conf.get("bid_ask_spread_pct", 0.005),
        "wide_spread": bool(conf.get("wide_spread", False)),
        "spread_ok": bool(conf.get("spread_ok", True)),
        "bid_ask_imbalance": conf.get("bid_ask_imbalance", 0.0),
        "bid_ask_bullish": bool(conf.get("bid_ask_bullish", True)),
        "has_upcoming_dividend": bool(conf.get("has_upcoming_dividend", False)),
        "has_upcoming_split": bool(conf.get("has_upcoming_split", False)),
        "has_upcoming_merger": bool(conf.get("has_upcoming_merger", False)),
        "has_upcoming_spinoff": bool(conf.get("has_upcoming_spinoff", False)),
        "corporate_action_risk": bool(conf.get("corporate_action_risk", False)),
        "no_corporate_action_risk": not bool(conf.get("corporate_action_risk", False)),
        "relvol_confirmed": bool(conf.get("relvol_confirmed", False)),
        "relvol_score": conf.get("relvol_score", 50.0),
        "vwap_confirmed": bool(conf.get("vwap_confirmed", True)),
        "vwap_score": conf.get("vwap_score", 60.0),
    }
    # Rank-aware tier/status for the momentum sleeve watchlist.
    # Start from the engine's own status so we don't mislabel a top-10 name
    # that was just sold as "In current momentum sleeve."
    engine_status = (data.get("buy_status") or "").lower()
    rank = data.get("rank") or 0
    dist = data.get("dist_to_top10")
    incoming = set((rebalance_signal or {}).get("incoming") or [])
    held_symbols = set((sleeve_state or {}).get("holdings", {}).keys())

    is_held = symbol in held_symbols
    is_queued = symbol in incoming and not is_held

    if is_held:
        tier = "NOW"
        signal_tier = "STRONG_NOW"
        display_tier = "STRONG_NOW"
        buy_status = "hold"
        buy_reason = "Currently held in the momentum sleeve."
    elif is_queued:
        tier = "NOW"
        signal_tier = "STRONG_NOW"
        display_tier = "STRONG_NOW"
        buy_status = "queued"
        buy_reason = "Scheduled to enter the momentum sleeve at the next rebalance."
    elif engine_status == "watch":
        tier = "WATCH"
        signal_tier = "WATCH"
        display_tier = "WATCH"
        buy_status = "close"
        buy_reason = (f"Rank #{rank} — within reach of the sleeve but not currently held."
                      if rank else "Within reach of the sleeve but not currently held.")
    else:
        tier = "MONITOR"
        signal_tier = "MONITOR"
        display_tier = "MONITOR"
        buy_status = "not_ready"
        buy_reason = "Outside current momentum sleeve."

    # Fine-tune the near-miss message when we have distance-to-top-10.
    if dist is not None and dist <= 0.05 and not is_held and not is_queued:
        buy_reason = f"Needs +{abs(dist) * 100:.2f}% momentum to enter the top 8." if dist > 0 else f"Rank #{rank} — just outside the current top 8."

    return {
        "fmp": _fmp_fundamentals_snapshot(symbol),
        "readiness_score": round(readiness, 1),
        "confirmation_count": conf.get("confirmation_count", data.get("confirmation_count", 6)),
        "confirmations": conf_out,
        "price": round(price, 2) if price else None,
        "stopLoss": round(price * 0.85, 2) if price else None,
        "profit25": round(price * 1.25, 2) if price else None,
        "rsi": data.get("rsi") or 50.0,
        "options_implied_vol": None,
        "rank": rank,
        "dist_to_top10": dist,
        "tier": tier,
        "signal_tier": signal_tier,
        "display_tier": display_tier,
        "buy_status": buy_status,
        "buy_reason": buy_reason,
    }


def _sentence(text: str) -> str:
    text = text.strip()
    if not text:
        return ""
    text = text[0].upper() + text[1:]
    if not text.endswith("."):
        text += "."
    return text


def atomic_write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


# ── Event-triggered catalyst refresh ──────────────────────────────
_CATALYST_MATERIAL_EVENTS = {
    "phase 3", "phase 2", "phase 1", "pivotal trial", "topline data",
    "fda approval", "fda grants", "fda clears", "regulatory approval",
    "clinical trial results", "study results", "data readout",
    "earnings", "revenue", "guidance", "outlook", "forecast",
    "ceo departs", "ceo leaves", "chief executive", "management change",
    "acquires", "acquisition", "merger closes", "buyout", "takeover",
    "product launch", "launches", "introduces", "rolls out", "unveils",
    "partnership with", "strategic agreement", "collaboration with",
    "layoff", "job cuts", "restructuring", "spin-off", "divest",
    "stockholder vote", "proxy battle", "activist investor",
}

def _headline_is_material_event(headline: str) -> bool:
    """Return True if headline names an event that could change a company's value driver."""
    h = headline.lower()
    return any(p in h for p in _CATALYST_MATERIAL_EVENTS)

def _refresh_catalyst_for_event(symbol: str, headline: str, knowledge: dict, api_key: str | None) -> str | None:
    """Regenerate a single ticker's catalyst using the headline. Returns new catalyst or None."""
    if not api_key:
        return None
    info = knowledge.get(symbol, {})
    note = info.get("note", "").strip()
    old_catalyst = info.get("catalyst", "").strip()
    if not note:
        return None
    prompt = (
        f"Company: {symbol}\n"
        f"Business description: {note}\n"
        f"Previous value driver: {old_catalyst or '(none)'}\n"
        f"New headline: {headline}\n\n"
        f"Rewrite the value driver as ONE SENTENCE (20–45 words) that reflects the "
        f"new headline. This is what could move the stock. Use active verbs. "
        f"Return ONLY the sentence, nothing else."
    )
    try:
        import requests
        resp = requests.post(
            f"{os.environ.get('STONKBOT_LLM_BASE', 'https://api.deepinfra.com/v1/openai')}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": os.environ.get("STONKBOT_LLM_MODEL", "deepseek-ai/DeepSeek-V4-Flash"),
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.3,
                "max_tokens": 256,
            },
            timeout=60,
        )
        resp.raise_for_status()
        text = resp.json()["choices"][0]["message"]["content"].strip()
        # Clean
        text = text.lstrip('"').rstrip('"').rstrip(".").strip()
        if text:
            return _sentence(text)
    except Exception as e:
        print(f"  [WARN] Catalyst refresh failed for {symbol}: {e}", file=sys.stderr)
    return None


def main() -> None:
    sleeve_state = load_json(SLEEVE_STATE_FILE)
    sleeve_holdings = load_json(SLEEVE_HOLDINGS_FILE)
    sleeve_watchlist = load_json(SLEEVE_WATCHLIST_FILE)
    rebalance_signal = load_json(SLEEVE_REBALANCE_SIGNAL_FILE)
    knowledge = load_json(KNOWLEDGE_FILE)
    # Guard: warn if company_knowledge.json is missing any universe ticker
    universe = load_json(DATA_DIR / "dm_paper" / "ndx_universe.json") or []
    missing_knowledge = [s for s in universe if s not in knowledge]
    if missing_knowledge:
        print(f"[!] company_knowledge.json missing {len(missing_knowledge)} universe tickers: {missing_knowledge[:10]}...", file=sys.stderr)
        print(f"    Run: python3 prefill_company_knowledge.py", file=sys.stderr)
    trades_by_symbol = load_trades_by_symbol()

    holdings = list(sleeve_state.get("holdings", {}).keys())
    watchlist_symbols = [c["symbol"] for c in sleeve_watchlist.get("watchlist", []) if c.get("symbol")]
    holdings_lookup = {h["symbol"]: h for h in sleeve_holdings.get("holdings", []) if h.get("symbol")}
    watchlist_lookup = {c["symbol"]: _enrich_with_cached_fundamentals(c) for c in sleeve_watchlist.get("watchlist", []) if c.get("symbol")}
    # Fallback rank source for held names outside the top-10 holdings / top-25 watchlist.
    ai_watchlist = load_json(BOT_DIR / "ai_watchlist_live.json")
    ai_lookup = {}
    if ai_watchlist and isinstance(ai_watchlist, dict):
        for item in ai_watchlist.get("watchlist", []):
            if item.get("symbol"):
                ai_lookup[item["symbol"]] = item
    resolved_holdings = build_holding_data_lookup(
        [symbol for symbol in holdings if symbol != "CASH"], holdings_lookup, watchlist_lookup, ai_lookup
    )

    all_symbols = sorted(set(holdings + watchlist_symbols))
    print(f"[sleeve-narratives] {len(holdings)} holdings, {len(watchlist_symbols)} watchlist symbols", file=sys.stderr)

    creds = load_alpaca_config()
    headlines: dict[str, dict] = {}
    quotes: dict[str, dict] = {}
    llm_key: str | None = None
    if creds:
        api_key, api_secret = creds
        batch = fetch_news_headlines(all_symbols, api_key, api_secret)
        individual = fetch_headline_per_symbol([s for s in all_symbols if s not in batch], api_key, api_secret)
        headlines = merge_headlines(batch, individual)
        quotes = fetch_latest_quotes(all_symbols, api_key, api_secret)
        print(f"[sleeve-narratives] Got headlines for {len(headlines)} symbols", file=sys.stderr)
        # Try to load LLM key for possible event-triggered catalyst refresh
        try:
            key_file = os.environ.get("STONKBOT_LLM_KEY_FILE")
            if key_file and Path(key_file).exists():
                llm_key = Path(key_file).read_text().strip()
        except Exception:
            pass
    else:
        print("[sleeve-narratives] Alpaca creds unavailable; headlines will be empty", file=sys.stderr)

    # ── Event-triggered catalyst refresh ───────────────────────────
    refreshed = 0
    for sym, hl in headlines.items():
        htext = hl.get("headline", "")
        if htext and _headline_is_material_event(htext) and _headline_is_relevant(sym, htext):
            new_c = _refresh_catalyst_for_event(sym, htext, knowledge, llm_key)
            if new_c:
                knowledge.setdefault(sym, {})["catalyst"] = new_c
                refreshed += 1
                print(f"  [catalyst-refresh] {sym}: {new_c[:80]}...", file=sys.stderr)
    if refreshed:
        atomic_write_json(KNOWLEDGE_FILE, knowledge)
        print(f"[sleeve-narratives] Refreshed catalyst for {refreshed} ticker(s)", file=sys.stderr)

    # Load existing narratives so we can preserve last-good commentary.
    existing_popup = load_json(POPUP_OUT)
    existing_holdings = existing_popup.get("holdings", {}) if existing_popup else {}
    existing_watchlist = load_json(WATCHLIST_OUT)
    existing_watch_narr = existing_watchlist.get("narratives", {}) if existing_watchlist else {}

    # Portfolio data with real entry prices/returns from Alpaca.
    portfolio_data = load_json(WEB_DIR / "portfolio_data.json")

    watchlist_narratives: dict[str, dict] = {}
    for sym in watchlist_symbols:
        watchlist_narratives[sym] = build_watchlist_narrative(
            sym, watchlist_lookup.get(sym, {}), knowledge, headlines.get(sym), sleeve_state,
            sleeve_watchlist.get("watchlist", []), trades_by_symbol, rebalance_signal,
        )
        watchlist_narratives[sym].update(build_watchlist_sleeve_fields(sym, watchlist_lookup.get(sym, {}), rebalance_signal, sleeve_state))

    # Determine which holdings are new entries or exits this month from the rebalance signal.
    incoming_set = set()
    outgoing_set = set()
    if rebalance_signal:
        incoming_set = set(rebalance_signal.get("incoming") or [])
        outgoing_set = set(rebalance_signal.get("outgoing") or [])

    holdings_narratives: dict[str, dict] = {}
    for sym in holdings:
        if sym == "CASH":
            continue
        sleeve_holding = resolved_holdings.get(sym) or {"symbol": sym}
        if sleeve_holding.get("rank") is None and sym != "SHY":
            print(f"[INFO] {sym} has no fresh rank; using verified position and cached context only", file=sys.stderr)
        is_new_entry = sym in incoming_set
        is_exiting = sym in outgoing_set
        holdings_narratives[sym] = build_holdings_narrative(
            sym, knowledge, headlines.get(sym), portfolio_data, sleeve_holding,
            rebalance_signal, sleeve_state, is_new_entry, is_exiting, quotes.get(sym),
            trades_by_symbol,
        )
        holdings_narratives[sym].update(build_holdings_sleeve_fields(sym, sleeve_state, quotes, portfolio_data, sleeve_holding, is_exiting))

    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # Merge: keep last-good commentary when new generation produces generic
    # fallback text. This prevents polished LLM text from regressing to
    # rule-based boilerplate on every pipeline run.
    prose_fields = ["whyWeOwnIt", "howItsDoing", "catalyst", "risk", "todays_trade"]

    def _merge_preserve(old_map: dict, new_map: dict) -> dict:
        merged: dict[str, dict] = {}
        for sym, new_entry in new_map.items():
            old_entry = old_map.get(sym, {}) if isinstance(old_map.get(sym), dict) else {}
            merged[sym] = dict(new_entry)
            for f in prose_fields:
                new_text = new_entry.get(f, "") if isinstance(new_entry, dict) else ""
                old_text = old_entry.get(f, "") if isinstance(old_entry, dict) else ""
                if _is_generic_fallback(new_text) and old_text and not _is_generic_fallback(old_text):
                    merged[sym][f] = old_text
                    merged[sym].setdefault("_preserved", []).append(f)
        return merged

    merged_watchlist = _merge_preserve(existing_watch_narr, watchlist_narratives)
    merged_holdings = _merge_preserve(existing_holdings, holdings_narratives)

    todays_summary = _summarize_todays_trades(
        trades_by_symbol, rebalance_signal, holdings, watchlist_symbols, gate=sleeve_state.get("gate", "QQQ")
    )

    watchlist_payload = {
        "timestamp": ts,
        "narrative_version": "sleeve-v1",
        "todaysTradesSummary": todays_summary,
        "narratives": merged_watchlist,
    }
    popup_payload = {
        "timestamp": ts,
        "todaysTradesSummary": todays_summary,
        "holdings": merged_holdings,
    }

    atomic_write_json(WATCHLIST_OUT, watchlist_payload)
    atomic_write_json(POPUP_OUT, popup_payload)

    # Mirror to the repo website/ directory so deploy.yml copies it on next deploy.
    repo_watchlist_out = BOT_DIR / "website" / "watchlist_narratives.json"
    repo_popup_out = BOT_DIR / "website" / "popup_content.json"
    atomic_write_json(repo_watchlist_out, watchlist_payload)
    atomic_write_json(repo_popup_out, popup_payload)

    print(f"[DONE] Wrote {len(watchlist_narratives)} watchlist + {len(holdings_narratives)} holdings narratives", file=sys.stderr)


if __name__ == "__main__":
    main()
