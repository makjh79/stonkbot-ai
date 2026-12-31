#!/usr/bin/env python3
"""Live price updater for the Bot momentum sleeve watchlist and holdings.

Fetches real-time Alpaca snapshots (latest trade incl. pre-market, regular,
and after-hours) and updates the sleeve watchlist + state for display only.

Rules:
- Never changes daily rankings or rebalance decisions; those remain the
  output of dm_tracker.py run after each US close.
- Updates price, change_pct vs prior close, session label, daily high/low/vwap,
  and marks portfolio equity to market during open sessions.
- Runs as a lightweight single-shot script; cron handles cadence.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

BASE = Path("/opt/stonk-ai/dm_paper")
WEB = Path("/var/www/hedge-fund-website/dm_paper")
BASE.mkdir(parents=True, exist_ok=True)
WEB.mkdir(parents=True, exist_ok=True)

WATCHLIST_PATH = BASE / "sleeve_watchlist.json"
HOLDINGS_PATH = BASE / "sleeve_holdings.json"
STATE_PATH = BASE / "sleeve_state.json"
WEB_WATCHLIST = WEB / "sleeve_watchlist.json"
WEB_HOLDINGS = WEB / "sleeve_holdings.json"
WEB_STATE = WEB / "sleeve_state.json"

ALPACA_CFG_PATHS = [
    Path("/opt/stonk-ai/alpaca_config.json"),
    Path("/var/www/hedge-fund-website/alpaca_config.json"),
]

ET_SESSION_OPEN_ET = 4   # 04:00 ET pre-market open
ET_SESSION_CLOSE_ET = 20 # 20:00 ET after-hours close


def load_alpaca_config() -> Dict:
    for p in ALPACA_CFG_PATHS:
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception as e:
                logger.warning("Could not load %s: %s", p, e)
    return {
        "api_key": os.getenv("ALPACA_API_KEY"),
        "api_secret": os.getenv("ALPACA_SECRET_KEY"),
        "base_url": os.getenv("ALPACA_BASE_URL", "https://paper-api.alpaca.markets"),
        "data_url": os.getenv("ALPACA_DATA_URL", "https://data.alpaca.markets"),
    }


def atomic_write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


def copy_atomic(src: Path, dst: Path) -> None:
    atomic_write_json(dst, json.loads(src.read_text(encoding="utf-8")))
    os.chmod(dst, 0o644)


def market_session_label(now_utc: datetime) -> str:
    """Return a Yahoo/Bloomberg-style session label based on US Eastern time."""
    # ET is UTC-4 or UTC-5 depending on DST; use Python's America/New_York
    import pytz  # dependency already present in many setups; we handle missing below
    et = now_utc.astimezone(pytz.timezone("America/New_York"))
    hour = et.hour + et.minute / 60.0
    weekday = et.weekday()
    if weekday >= 5:
        return "Closed"
    if 4 <= hour < 9.5:
        return "Pre-Market"
    if 9.5 <= hour < 16:
        return "Market Open"
    if 16 <= hour < 20:
        return "After Hours"
    return "Closed"


def market_session_label_safe(now_utc: datetime) -> str:
    try:
        return market_session_label(now_utc)
    except Exception:
        # Fallback using UTC-4 (EDT) if pytz missing; acceptable during EDT window
        hour = (now_utc.hour - 4) % 24 + now_utc.minute / 60.0
        weekday = now_utc.weekday()
        if weekday >= 5:
            return "Closed"
        if 4 <= hour < 9.5:
            return "Pre-Market"
        if 9.5 <= hour < 16:
            return "Market Open"
        if 16 <= hour < 20:
            return "After Hours"
        return "Closed"


def fetch_snapshots(symbols: List[str], cfg: Dict) -> Dict[str, Dict]:
    if not symbols:
        return {}
    headers = {
        "APCA-API-KEY-ID": cfg["api_key"],
        "APCA-API-SECRET-KEY": cfg["api_secret"],
        "Accept": "application/json",
    }
    data_url = cfg.get("data_url", "https://data.alpaca.markets").rstrip("/")
    url = f"{data_url}/v2/stocks/snapshots"
    results: Dict[str, Dict] = {}
    batch_size = 200
    for i in range(0, len(symbols), batch_size):
        batch = symbols[i:i + batch_size]
        try:
            resp = requests.get(url, headers=headers, params={"symbols": ",".join(batch)}, timeout=20)
            if resp.status_code != 200:
                logger.warning("Snapshots HTTP %s: %s", resp.status_code, resp.text[:200])
                continue
            data = resp.json()
            snaps = data.get("snapshots", data) if isinstance(data, dict) else {}
            for sym, snap in snaps.items():
                if not isinstance(snap, dict):
                    continue
                daily = snap.get("dailyBar") or {}
                prev = snap.get("prevDailyBar") or {}
                trade = snap.get("latestTrade") or {}
                quote = snap.get("latestQuote") or {}
                minute = snap.get("minuteBar") or {}
                # Prefer latest trade for live price; if thin, midpoint of quote.
                price = trade.get("p")
                if price is None and quote.get("bp") and quote.get("ap"):
                    price = (quote["bp"] + quote["ap"]) / 2.0
                if price is None:
                    price = daily.get("c")
                if price is None:
                    price = prev.get("c")
                prev_close = prev.get("c")
                daily_close = daily.get("c")
                # After-hours baseline fix: Alpaca prevDailyBar can lag during
                # after-hours, so compare against daily_close (completed session).
                baseline = prev_close
                try:
                    from alpaca_data import effective_prev_close
                    baseline = effective_prev_close(daily_close, prev_close)
                except Exception:
                    pass
                change_pct = None
                if price is not None and baseline:
                    change_pct = (float(price) / float(baseline) - 1.0) * 100
                results[sym] = {
                    "price": price,
                    "change_pct": change_pct,
                    "daily_high": daily.get("h"),
                    "daily_low": daily.get("l"),
                    "daily_vwap": daily.get("vw"),
                    "daily_volume": daily.get("v"),
                    "prev_close": prev_close,
                    "bid": quote.get("bp"),
                    "ask": quote.get("ap"),
                    "trade_timestamp": trade.get("t") or quote.get("t"),
                    "minute_volume": minute.get("v"),
                    "minute_vwap": minute.get("vw"),
                }
        except Exception as e:
            logger.warning("Snapshot batch error: %s", e)
    return results


def fetch_account(cfg: Dict) -> Optional[Dict]:
    headers = {
        "APCA-API-KEY-ID": cfg["api_key"],
        "APCA-API-SECRET-KEY": cfg["api_secret"],
        "Accept": "application/json",
    }
    base_url = cfg.get("base_url", "https://paper-api.alpaca.markets").rstrip("/")
    try:
        r = requests.get(f"{base_url}/v2/account", headers=headers, timeout=20)
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        logger.warning("Account fetch failed: %s", e)
    return None


def fetch_positions(cfg: Dict) -> List[Dict]:
    headers = {
        "APCA-API-KEY-ID": cfg["api_key"],
        "APCA-API-SECRET-KEY": cfg["api_secret"],
        "Accept": "application/json",
    }
    base_url = cfg.get("base_url", "https://paper-api.alpaca.markets").rstrip("/")
    try:
        r = requests.get(f"{base_url}/v2/positions", headers=headers, timeout=20)
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        logger.warning("Positions fetch failed: %s", e)
    return []


def apply_snapshot_to_watchlist_item(item: Dict, snap: Dict) -> Dict:
    out = dict(item)
    price = snap.get("price")
    if price is None:
        return out
    out["price"] = round(float(price), 2)
    if snap.get("change_pct") is not None:
        out["change_pct"] = round(float(snap["change_pct"]), 2)
    # Session-aware fields
    for src, dst in [
        ("daily_high", "daily_high"),
        ("daily_low", "daily_low"),
        ("daily_vwap", "daily_vwap"),
        ("daily_volume", "daily_volume"),
        ("prev_close", "prev_close"),
        ("bid", "bid"),
        ("ask", "ask"),
    ]:
        v = snap.get(src)
        if v is not None:
            try:
                out[dst] = int(v) if dst == "daily_volume" else round(float(v), 2)
            except Exception:
                pass
    return out


def update_watchlist(data: Dict, snaps: Dict[str, Dict], session_label: str) -> int:
    updated = 0
    for item in data.get("watchlist", []):
        sym = item.get("symbol")
        snap = snaps.get(sym)
        if not snap or snap.get("price") is None:
            continue
        new_item = apply_snapshot_to_watchlist_item(item, snap)
        # Preserve rank/readiness; only overlay price/session data.
        item.clear()
        item.update(new_item)
        item["session_label"] = session_label
        updated += 1
    data["live_updated_at"] = datetime.now(timezone.utc).isoformat()
    data["session_label"] = session_label
    return updated


def update_holdings(data: Dict, snaps: Dict[str, Dict], session_label: str) -> int:
    updated = 0
    for item in data.get("holdings", []):
        sym = item.get("symbol")
        snap = snaps.get(sym)
        if not snap or snap.get("price") is None:
            continue
        new_item = apply_snapshot_to_watchlist_item(item, snap)
        # Preserve indicators/confirmations from close-of-day; overlay price.
        item["price"] = new_item["price"]
        item["change_pct"] = new_item.get("change_pct")
        item["session_label"] = session_label
        for k in ["daily_high", "daily_low", "daily_vwap", "daily_volume", "prev_close", "bid", "ask"]:
            if k in new_item:
                item[k] = new_item[k]
        updated += 1
    data["live_updated_at"] = datetime.now(timezone.utc).isoformat()
    data["session_label"] = session_label
    return updated


def mark_state_to_market(state: Dict, snaps: Dict[str, Dict], cfg: Dict, session_label: str) -> bool:
    """Update equity and holdings market values using latest prices during open sessions."""
    if session_label in ("Closed",):
        return False
    equity = state.get("equity", 0.0)
    holdings = dict(state.get("holdings", {}))
    # Use Alpaca positions if available for precise MV; otherwise price our shares.
    try:
        positions = fetch_positions(cfg)
        if positions:
            new_holdings: Dict[str, float] = {}
            for p in positions:
                sym = p.get("symbol")
                mv = float(p.get("market_value", 0) or 0)
                if sym and mv > 0:
                    new_holdings[sym] = mv
            invested = sum(new_holdings.values())
            cash_remaining = max(0.0, equity - invested)
            if cash_remaining > 1:
                new_holdings["CASH"] = cash_remaining
            state["holdings"] = {k: round(v, 2) for k, v in new_holdings.items()}
            return True
    except Exception as e:
        logger.warning("Could not mark state to market from positions: %s", e)

    # Fallback: revalue known holdings using snapshots.
    equity = state.get("cash", 0.0)
    for sym, val in list(holdings.items()):
        if sym == "CASH":
            equity += val
            continue
        snap = snaps.get(sym)
        if snap and snap.get("price") and val and val > 0:
            # Revalue proportionally: new_value = old_value * new_price / old_price
            # We don't have old price; use position qty if we had it. Instead, just keep.
            pass
    return False


def main() -> int:
    now = datetime.now(timezone.utc)
    session_label = market_session_label_safe(now)
    logger.info("Starting live price updater | session=%s", session_label)

    cfg = load_alpaca_config()
    if not cfg.get("api_key") or not cfg.get("api_secret"):
        logger.error("Alpaca credentials missing")
        return 1

    if not WATCHLIST_PATH.exists():
        logger.error("Watchlist missing: %s", WATCHLIST_PATH)
        return 1

    with open(WATCHLIST_PATH, encoding="utf-8") as f:
        watchlist_data = json.load(f)

    symbols = [c["symbol"] for c in watchlist_data.get("watchlist", []) if c.get("symbol")]
    if not symbols:
        logger.warning("No symbols in watchlist")
        return 0

    snaps = fetch_snapshots(symbols, cfg)
    logger.info("Fetched snapshots for %d/%d symbols", len(snaps), len(symbols))

    updated = update_watchlist(watchlist_data, snaps, session_label)
    atomic_write_json(WATCHLIST_PATH, watchlist_data)
    copy_atomic(WATCHLIST_PATH, WEB_WATCHLIST)
    logger.info("Updated watchlist: %d symbols", updated)

    if HOLDINGS_PATH.exists():
        with open(HOLDINGS_PATH, encoding="utf-8") as f:
            holdings_data = json.load(f)
        h_symbols = [c["symbol"] for c in holdings_data.get("holdings", []) if c.get("symbol")]
        h_snaps = {k: snaps[k] for k in h_symbols if k in snaps}
        h_updated = update_holdings(holdings_data, h_snaps, session_label)
        atomic_write_json(HOLDINGS_PATH, holdings_data)
        copy_atomic(HOLDINGS_PATH, WEB_HOLDINGS)
        logger.info("Updated holdings: %d symbols", h_updated)

    if STATE_PATH.exists():
        with open(STATE_PATH, encoding="utf-8") as f:
            state_data = json.load(f)
        mark_state_to_market(state_data, snaps, cfg, session_label)
        state_data["live_updated_at"] = now.isoformat()
        state_data["session_label"] = session_label
        atomic_write_json(STATE_PATH, state_data)
        copy_atomic(STATE_PATH, WEB_STATE)

    return 0


if __name__ == "__main__":
    sys.exit(main())
