#!/usr/bin/env python3
"""Rebalance Alpaca paper account to match the Bot target basket.

Reads dm_paper/sleeve_rebalance_signal.json for the Bot target symbols,
compares against current Alpaca paper positions, and rebalances into equal
notional weights using only available cash (no margin). Default mode is DRY-RUN.
Pass --execute to submit real orders. Never runs as root.
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Dict, List, Tuple

from strategy_config import DIP_WEIGHT_MULTIPLIER

import market_calendar

# The canonical stock universe lives in dm_paper/dm_tracker.py (S&P 500 as of
# 2026-12-22). A stale hardcoded copy used to live here — removed to prevent
# universe drift. Import from dm_tracker if ever needed.

# Minimum notional delta for a symbol to trigger a rebalance order. Raising this
# reduces churn from small price drift; lowering it makes the bot more responsive.
REBALANCE_MIN_DELTA_USD = 150


if os.geteuid() == 0:
    print("ERROR: rebalance_bot.py must not run as root.", file=sys.stderr)
    sys.exit(1)


def ensure_trading_day() -> None:
    """Exit gracefully if today is not a US equity trading day.

    The cron schedule uses weekday ranges, but holidays like Christmas fall on
    weekdays and must not trigger a rebalance. This gate also records a skip in
    the execution log so the dashboard can show 'market holiday' instead of
    silence.
    """
    today = datetime.now(timezone.utc).date()
    if not market_calendar.is_trading_day(today):
        next_day = market_calendar.next_trading_day(today)
        msg = f"Skipping rebalance: {today.isoformat()} is not a US trading day. Next session: {next_day.isoformat()}."
        print(msg)
        append_execution_record(
            executed=False,
            signal_date=None,
            pre_equity=0.0,
            pre_cash=0.0,
            pre_holdings={},
            orders=[],
            order_results=[],
            dry_run=True,
            reason=msg,
        )
        sys.exit(0)


BASE = Path("/opt/stonk-ai")
WEB = Path("/var/www/hedge-fund-website")
DM = BASE / "dm_paper"
EXEC_LOG = DM / "rebalance_executions.json"
MARKET_REGIME_FILE = DM / "market_regime.json"
SIGNAL_FILE = BASE / "dm_paper" / "sleeve_rebalance_signal.json"
SLIPPAGE_LOG = DM / "execution_slippage.json"

# Execution quality guards (2026-12-17):
# - Capture the arrival quote before each order for the slippage journal.
# - Defer (skip) an order whose spread is wider than MAX_SPREAD_PCT or whose
#   quote is stale; the 13:35 ET catch-up or next run will retry it. This is
#   the bad-print insurance layer. NOTE: Alpaca only supports fractional /
#   notional orders on MARKET day orders, so true marketable-limit orders
#   would force whole-share rounding into a fractional book; the quote guard
#   delivers the same protective intent without the tracking error.
MAX_SPREAD_PCT = 0.5
QUOTE_MAX_AGE_SECONDS = 900
FILL_TIMEOUT_SECONDS = 150
FILL_POLL_INTERVAL_SECONDS = 5

# Radar-aware cash reserve table (rule-based, transparent)
# Maps FGI regime + trend regime + trend-stress lens score to a cash reserve %.
RADAR_RESERVE_TABLE = {
    ("accumulate", "bull", "default"): 0.05,
    ("accumulate", "bear", "default"): 0.25,
    ("hold", "bull", "low_stress"): 0.10,
    ("hold", "bull", "high_stress"): 0.15,
    ("hold", "bear", "low_stress"): 0.15,
    ("hold", "bear", "high_stress"): 0.25,
    ("defend", "bull", "default"): 0.25,
    ("defend", "bear", "default"): 0.35,
    ("reduce", "bull", "default"): 0.20,
    ("reduce", "bear", "default"): 0.30,
}

# Hard minimum cash reserve in USD (always keep some powder dry)
RADAR_RESERVE_MIN_USD = 500.0


def load_market_regime() -> dict:
    """Load the latest Market Radar regime and lenses."""
    try:
        return json.loads(MARKET_REGIME_FILE.read_text())
    except Exception as exc:
        print(f"[WARN] Could not load market regime: {exc}", file=sys.stderr)
        return {}


def compute_radar_reserve_pct(regime: dict) -> tuple[float, str]:
    """
    Compute the Bot cash reserve percentage from the Market Radar Bot Regime.

    The new unified model derives Bot Regime directly from the Fear & Greed Index.
    Cash reserve is simply 1 - exposure_target.
    """
    if not regime:
        return 0.05, "No radar data available; using minimum 5% reserve."

    bot = regime.get("bot_regime", {})
    bot_regime = bot.get("regime") or regime.get("regime") or "Caution / Chop"
    exposure_target = bot.get("exposure_target")

    if exposure_target is None:
        # Fallback only if bot_regime is missing (should never happen under the new model).
        exposure_target = {"Risk-On": 0.95, "Caution / Chop": 0.65, "Recovery Thrust": 0.55, "Defensive": 0.20}.get(bot_regime, 0.50)

    reserve_pct = round(1.0 - exposure_target, 4)

    fgi = regime.get("fear_greed_index", 50.0)
    reason_parts = [
        f"Bot Regime: {bot_regime} (FGI {fgi:.1f})",
        f"Exposure target: {exposure_target*100:.0f}%",
        f"→ Cash reserve set to {reserve_pct*100:.0f}%",
    ]
    return reserve_pct, " | ".join(reason_parts)
ALPACA_CFG_PATHS = [
    BASE / "alpaca_config.json",
    WEB / "alpaca_config.json",
]

_run_dir = BASE / "run"
_run_dir.mkdir(parents=True, exist_ok=True)
_pid_file = _run_dir / "rebalance_bot.pid"


def _acquire_instance_lock() -> bool:
    import atexit
    try:
        if _pid_file.exists():
            pid_text = _pid_file.read_text().strip()
            try:
                old_pid = int(pid_text)
                os.kill(old_pid, 0)
                print(f"ERROR: rebalance_bot.py already running (pid {old_pid}). Refusing to start.", file=sys.stderr)
                return False
            except (ValueError, OSError, ProcessLookupError):
                pass
        with open(_pid_file, "w") as f:
            f.write(str(os.getpid()))
        atexit.register(lambda: _pid_file.unlink(missing_ok=True))
        return True
    except Exception as e:
        print(f"ERROR: could not acquire PID lock: {e}", file=sys.stderr)
        return False


def load_alpaca_config() -> Dict:
    for p in ALPACA_CFG_PATHS:
        if p.exists():
            try:
                return json.loads(p.read_text())
            except Exception as e:
                print(f"Warning: could not load {p}: {e}", file=sys.stderr)
    return {
        "api_key": os.getenv("ALPACA_API_KEY"),
        "api_secret": os.getenv("ALPACA_SECRET_KEY"),
        "base_url": os.getenv("ALPACA_BASE_URL", "https://paper-api.alpaca.markets"),
    }


class AlpacaClient:
    def __init__(self, cfg: Dict):
        import requests
        self.api_key = cfg.get("api_key") or cfg.get("APCA_API_KEY_ID")
        self.api_secret = cfg.get("api_secret") or cfg.get("APCA_API_SECRET_KEY")
        self.base_url = cfg.get("base_url", "https://paper-api.alpaca.markets").rstrip("/")
        if not self.api_key or not self.api_secret:
            raise ValueError("Alpaca API key/secret missing")
        self.session = requests.Session()
        self.session.headers.update({
            "APCA-API-KEY-ID": self.api_key,
            "APCA-API-SECRET-KEY": self.api_secret,
            "Accept": "application/json",
        })

    def get_account(self) -> Dict:
        r = self.session.get(f"{self.base_url}/v2/account", timeout=45)
        r.raise_for_status()
        return r.json()

    def get_positions(self) -> List[Dict]:
        r = self.session.get(f"{self.base_url}/v2/positions", timeout=45)
        r.raise_for_status()
        return r.json()

    def is_market_open(self) -> bool:
        try:
            r = self.session.get(f"{self.base_url}/v2/clock", timeout=20)
            if r.status_code == 200:
                return r.json().get("is_open", False)
        except Exception as e:
            print(f"Warning: clock check failed: {e}", file=sys.stderr)
        return False

    def get_clock(self) -> Dict:
        r = self.session.get(f"{self.base_url}/v2/clock", timeout=20)
        r.raise_for_status()
        return r.json()

    def get_market_session(self) -> Dict:
        """
        Returns session info from Alpaca clock.
        session: 'regular' | 'extended' | 'overnight' | 'closed'
        Alpaca extended hours are generally 07:00-09:30 and 16:00-20:00 ET.
        Overnight (20:00-07:00) is not universally supported; treat as 'overnight'.
        """
        try:
            clock = self.get_clock()
            now = datetime.now(timezone.utc)
            # Approximate ET (ignoring DST; sufficient for session detection)
            et = now - timedelta(hours=5)
            # Use an aware time for comparison by stripping tz info, then re-attaching UTC
            et_time = et.replace(tzinfo=timezone.utc).timetz()
            is_open = clock.get("is_open", False)

            if not is_open:
                return {"is_open": False, "session": "closed", "next_open": clock.get("next_open"), "next_close": clock.get("next_close")}

            regular_start = datetime.strptime("09:30", "%H:%M").replace(tzinfo=timezone.utc).timetz()
            regular_end = datetime.strptime("16:00", "%H:%M").replace(tzinfo=timezone.utc).timetz()
            extended_start = datetime.strptime("07:00", "%H:%M").replace(tzinfo=timezone.utc).timetz()
            extended_end = datetime.strptime("20:00", "%H:%M").replace(tzinfo=timezone.utc).timetz()

            if regular_start <= et_time <= regular_end:
                return {"is_open": True, "session": "regular", "next_open": clock.get("next_open"), "next_close": clock.get("next_close")}
            elif extended_start <= et_time <= extended_end:
                return {"is_open": True, "session": "extended", "next_open": clock.get("next_open"), "next_close": clock.get("next_close")}
            else:
                return {"is_open": True, "session": "overnight", "next_open": clock.get("next_open"), "next_close": clock.get("next_close")}
        except Exception as e:
            print(f"Warning: session detection failed: {e}", file=sys.stderr)
            return {"is_open": False, "session": "closed", "next_open": None, "next_close": None}

    def submit_order(self, symbol: str, side: str, qty: float = 0, notional: float = 0, extended_hours: bool = False) -> Dict:
        payload = {
            "symbol": symbol,
            "side": side,
            "type": "market",
            "time_in_force": "day",
        }
        if extended_hours:
            payload["extended_hours"] = True
        if side.lower() == "buy" and notional > 0:
            payload["notional"] = str(round(notional, 2))
        elif qty > 0:
            payload["qty"] = str(qty)
        else:
            raise ValueError(f"Order for {symbol} missing valid qty/notional")
        r = self.session.post(f"{self.base_url}/v2/orders", json=payload, timeout=45)
        r.raise_for_status()
        return r.json()

    def get_order(self, order_id: str) -> Dict:
        r = self.session.get(f"{self.base_url}/v2/orders/{order_id}", timeout=30)
        r.raise_for_status()
        return r.json()

    def cancel_order(self, order_id: str) -> None:
        r = self.session.delete(f"{self.base_url}/v2/orders/{order_id}", timeout=30)
        if r.status_code not in (200, 204, 404, 422):
            r.raise_for_status()

    def get_latest_quote(self, symbol: str) -> Dict:
        """Best-effort latest NBBO quote from the Alpaca data API.

        Returns {'mid','spread_pct','age_seconds','bid','ask'} or {'error': ...}.
        Never raises — execution must not die because a quote lookup failed.
        """
        try:
            r = self.session.get(
                f"https://data.alpaca.markets/v2/stocks/{symbol}/quotes/latest",
                timeout=20,
            )
            if r.status_code != 200:
                return {"error": f"http {r.status_code}"}
            q = (r.json() or {}).get("quote") or {}
            bid, ask = float(q.get("bp") or 0), float(q.get("ap") or 0)
            if bid <= 0 or ask <= 0 or ask < bid:
                return {"error": "no usable quote"}
            mid = (bid + ask) / 2.0
            spread_pct = (ask - bid) / mid * 100.0
            age = None
            ts = q.get("t")
            if ts:
                try:
                    qt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                    age = (datetime.now(timezone.utc) - qt).total_seconds()
                except Exception:
                    age = None
            return {"mid": mid, "spread_pct": spread_pct, "age_seconds": age, "bid": bid, "ask": ask}
        except Exception as e:
            return {"error": str(e)}


def get_account_summary(client: AlpacaClient) -> Tuple[float, float, Dict[str, float], Dict[str, float]]:
    acct = client.get_account()
    equity = float(acct.get("equity", 0))
    cash = float(acct.get("cash", 0))
    positions = client.get_positions()
    holdings: Dict[str, float] = {}
    quantities: Dict[str, float] = {}
    pos_mv = 0.0
    for p in positions:
        sym = p.get("symbol")
        mv = float(p.get("market_value", 0))
        qty = float(p.get("qty", 0))
        if sym and mv > 0:
            holdings[sym] = mv
            quantities[sym] = qty
            pos_mv += mv
    total = equity if equity > 0 else (cash + pos_mv)
    return total, cash, holdings, quantities


def compute_rebalance_orders(
    total_equity: float,
    available_cash: float,
    current_holdings: Dict[str, float],
    current_quantities: Dict[str, float],
    target_basket: Dict[str, float],
    reserve_cash: float = 500.0,
) -> List[Dict]:
    """
    Delta rebalancer: bring current holdings to target weights relative to total equity.

    - Target market value for each symbol = total_equity * target_weight.
    - Sell positions not in target_basket.
    - Sell positions that are overweight.
    - Buy positions that are underweight.
    - Do not use margin: total buy notional cannot exceed available_cash + sell proceeds.
    """
    orders = []

    # Sell anything not in the target basket
    sell_proceeds = 0.0
    for sym in sorted(current_holdings):
        if sym not in target_basket or target_basket.get(sym, 0) <= 0:
            qty = current_quantities.get(sym, 0)
            if qty > 0:
                mv = current_holdings[sym]
                orders.append({
                    "side": "sell",
                    "symbol": sym,
                    "qty": qty,
                    "notional": round(mv, 2),
                    "reason": "not in Bot basket",
                })
                sell_proceeds += mv

    # Compute target market value for each symbol based on total equity
    target_mvs = {sym: total_equity * w for sym, w in target_basket.items() if w > 0 and sym != "CASH"}
    if not target_mvs:
        return orders

    # Compute deltas (target - current). Positive = need to buy, negative = need to sell.
    deltas = {}
    for sym, target_mv in target_mvs.items():
        current_mv = current_holdings.get(sym, 0.0)
        delta = target_mv - current_mv
        if abs(delta) > REBALANCE_MIN_DELTA_USD:
            deltas[sym] = delta

    # Generate sell orders for overweight positions first (so proceeds can fund buys)
    buy_budget = max(0.0, available_cash + sell_proceeds - reserve_cash)
    buys = []
    for sym, delta in sorted(deltas.items(), key=lambda x: x[1]):
        if delta < -REBALANCE_MIN_DELTA_USD:
            # overweight: sell the delta amount
            mv_to_sell = abs(delta)
            qty_total = current_quantities.get(sym, 0)
            current_mv = current_holdings.get(sym, 0)
            if qty_total > 0 and current_mv > 0:
                # Fractional qty proportional to the notional we want to trim
                sell_qty = qty_total * (mv_to_sell / current_mv)
                orders.append({
                    "side": "sell",
                    "symbol": sym,
                    "qty": round(sell_qty, 6),
                    "notional": round(mv_to_sell, 2),
                    "reason": f"overweight vs target {target_basket.get(sym, 0)*100:.1f}%",
                })
                sell_proceeds += mv_to_sell
                buy_budget += mv_to_sell
        elif delta > REBALANCE_MIN_DELTA_USD:
            buys.append((sym, delta))

    # Allocate buy budget proportionally if we can't fund every underweight position
    total_buy_needed = sum(d for _, d in buys)
    scale = 1.0 if total_buy_needed <= buy_budget else (buy_budget / total_buy_needed if total_buy_needed > 0 else 0.0)

    for sym, delta in buys:
        buy_notional = delta * scale
        if buy_notional > REBALANCE_MIN_DELTA_USD:
            orders.append({
                "side": "buy",
                "symbol": sym,
                "qty": 0,
                "notional": round(buy_notional, 2),
                "reason": f"underweight vs target {target_basket.get(sym, 0)*100:.1f}% (delta rebalancer)",
            })

    return orders


def get_target_basket(signal: dict, total_equity: float, reserve_cash: float) -> Dict[str, float]:
    """Build the target basket from the sleeve signal.

    If the signal contains explicit weights, use them. Otherwise fall back to
    equal-weight across the target symbols (legacy single-asset sleeves).

    Applies strategy_config.DIP_WEIGHT_MULTIPLIER to any symbol whose watchlist
    tier is DIP, then re-normalizes so the stock sleeve still sums to its target.
    """
    weights = signal.get("weights") or {}
    gate = signal.get("gate", "QQQ")
    target_symbols = sorted(signal.get("target", []))

    if signal.get("signal") is False:
        return {}

    # Load watchlist tier mapping if available (dynamic_watchlist_manager writes this)
    tier_map: Dict[str, str] = {}
    try:
        watchlist_path = BASE / "ai_watchlist_live.json"
        if watchlist_path.exists():
            wl = json.loads(watchlist_path.read_text())
            for item in wl.get("watchlist", []):
                sym = item.get("symbol")
                if sym:
                    tier_map[sym] = (
                        item.get("display_tier")
                        or item.get("signal_tier")
                        or item.get("backend_tier")
                        or ""
                    )
    except Exception:
        tier_map = {}

    def apply_tier_weight(sym: str, w: float) -> float:
        if tier_map.get(sym) == "DIP":
            return w * DIP_WEIGHT_MULTIPLIER
        return w

    if weights:
        adjusted = {s: apply_tier_weight(s, w) for s, w in weights.items()}
        total_w = sum(adjusted.values())
        if 0.99 <= total_w <= 1.01:
            return adjusted
        if total_w > 0:
            return {s: w / total_w for s, w in adjusted.items()}
        return adjusted

    if not target_symbols and gate in ("CASH", "SHY", "TLT", "GLD", "QQQ"):
        target_symbols = [gate]
    if not target_symbols:
        return {}
    eq_w = 1.0 / len(target_symbols)
    adjusted = {s: apply_tier_weight(s, eq_w) for s in target_symbols}
    total_w = sum(adjusted.values())
    if total_w > 0:
        return {s: w / total_w for s, w in adjusted.items()}
    return adjusted


def atomic_write(path: Path, content: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content)
    tmp.replace(path)


def append_execution_record(
    executed: bool,
    signal_date: str,
    pre_equity: float,
    pre_cash: float,
    pre_holdings: Dict[str, float],
    orders: List[Dict],
    order_results: List[Dict],
    dry_run: bool,
    reason: str,
) -> None:
    record = {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "signal_date": signal_date,
        "executed": executed,
        "dry_run": dry_run,
        "pre_equity": round(pre_equity, 2),
        "pre_cash": round(pre_cash, 2),
        "pre_holdings": {k: round(v, 2) for k, v in pre_holdings.items()},
        "orders": orders,
        "order_results": order_results,
        "reason": reason,
    }
    existing = []
    if EXEC_LOG.exists():
        existing = json.loads(EXEC_LOG.read_text())
    existing.append(record)
    atomic_write(EXEC_LOG, json.dumps(existing, indent=2) + "\n")


def _quote_ok(quote: Dict) -> Tuple[bool, str]:
    """Quote guard: refuse to cross an abnormally wide or stale market."""
    if not quote or quote.get("error"):
        return True, "no quote (proceeding without guard)"
    spread = quote.get("spread_pct")
    if spread is not None and spread > MAX_SPREAD_PCT:
        return False, f"spread {spread:.2f}% > {MAX_SPREAD_PCT}% guard"
    age = quote.get("age_seconds")
    if age is not None and age > QUOTE_MAX_AGE_SECONDS:
        return False, f"quote stale ({age/60:.0f} min old)"
    return True, f"spread {spread:.3f}%" if spread is not None else "quote ok"


def _submit_phase(client: AlpacaClient, phase_orders: List[Dict], use_extended: bool,
                  order_results: List[Dict]) -> List[Dict]:
    """Submit one phase (sells or buys) with quote guard + arrival capture."""
    submissions = []
    for o in phase_orders:
        sym = o["symbol"]
        quote = client.get_latest_quote(sym)
        ok, guard_note = _quote_ok(quote)
        entry = {
            "symbol": sym, "side": o["side"], "notional": o.get("notional"),
            "arrival_mid": (quote or {}).get("mid"),
            "arrival_spread_pct": (quote or {}).get("spread_pct"),
        }
        if not ok:
            entry["status"] = "deferred"
            entry["reason"] = f"quote guard: {guard_note}"
            order_results.append(entry)
            print(f"  DEFERRED {o['side']} {sym}: {guard_note} — will retry on a later run")
            continue
        try:
            if o["side"] == "buy":
                result = client.submit_order(sym, o["side"], notional=o["notional"], extended_hours=use_extended)
            else:
                result = client.submit_order(sym, o["side"], qty=o["qty"], extended_hours=use_extended)
            entry.update({"status": "submitted", "order_id": result.get("id"),
                          "submitted_status": result.get("status"), "guard": guard_note})
            order_results.append(entry)
            submissions.append({"order_id": result.get("id"), "entry": entry, "order": o})
            print(f"  Submitted {o['side']} {sym}: id={result.get('id')} ({guard_note})")
        except Exception as e:
            entry["status"] = "failed"
            entry["error"] = str(e)
            order_results.append(entry)
            print(f"  FAILED {o['side']} {sym}: {e}")
    return submissions


def _await_fills(client: AlpacaClient, submissions: List[Dict]) -> None:
    """Poll submitted orders to terminal state; cancel stragglers on timeout."""
    pending = {s["order_id"]: s for s in submissions if s.get("order_id")}
    deadline = time.time() + FILL_TIMEOUT_SECONDS
    while pending and time.time() < deadline:
        for oid, s in list(pending.items()):
            try:
                o = client.get_order(oid)
            except Exception as e:
                s["entry"]["poll_error"] = str(e)
                continue
            status = (o.get("status") or "").lower()
            if status == "filled":
                fill_price = o.get("filled_avg_price")
                fill_qty = o.get("filled_qty")
                s["entry"]["status"] = "filled"
                s["entry"]["fill_price"] = float(fill_price) if fill_price else None
                s["entry"]["filled_qty"] = float(fill_qty) if fill_qty else None
                s["entry"]["filled_at"] = o.get("filled_at")
                mid = s["entry"].get("arrival_mid")
                fp = s["entry"]["fill_price"]
                if mid and fp:
                    # Side-normalized execution cost in bps: positive = we paid/received worse than arrival mid.
                    if s["order"]["side"] == "buy":
                        s["entry"]["slippage_bps"] = round((fp - mid) / mid * 1e4, 2)
                    else:
                        s["entry"]["slippage_bps"] = round((mid - fp) / mid * 1e4, 2)
                print(f"  Filled {s['order']['side']} {s['order']['symbol']}: "
                      f"px={s['entry']['fill_price']} slip={s['entry'].get('slippage_bps')} bps")
                del pending[oid]
            elif status in ("canceled", "expired", "rejected", "suspended", "done_for_day"):
                s["entry"]["status"] = f"unfilled_{status}"
                print(f"  {s['order']['side'].upper()} {s['order']['symbol']} ended as {status}")
                del pending[oid]
        if pending:
            time.sleep(FILL_POLL_INTERVAL_SECONDS)
    for oid, s in pending.items():
        try:
            client.cancel_order(oid)
        except Exception:
            pass
        s["entry"]["status"] = "unfilled_timeout_canceled"
        print(f"  TIMEOUT {s['order']['side']} {s['order']['symbol']}: canceled after {FILL_TIMEOUT_SECONDS}s; a later run will retry")


def append_slippage_journal(order_results: List[Dict], signal_date: str, session: str) -> None:
    """Append-only journal of per-order execution quality (arrival mid vs fill)."""
    entries = []
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for r in order_results:
        if r.get("status") not in ("filled", "deferred") and not r.get("status", "").startswith("unfilled"):
            continue
        entries.append({
            "timestamp": ts,
            "signal_date": signal_date,
            "session": session,
            "symbol": r.get("symbol"),
            "side": r.get("side"),
            "notional": r.get("notional"),
            "status": r.get("status"),
            "arrival_mid": r.get("arrival_mid"),
            "arrival_spread_pct": r.get("arrival_spread_pct"),
            "fill_price": r.get("fill_price"),
            "filled_qty": r.get("filled_qty"),
            "slippage_bps": r.get("slippage_bps"),
        })
    if not entries:
        return
    existing = []
    if SLIPPAGE_LOG.exists():
        try:
            existing = json.loads(SLIPPAGE_LOG.read_text())
        except Exception:
            existing = []
    existing.extend(entries)
    atomic_write(SLIPPAGE_LOG, json.dumps(existing, indent=2) + "\n")


def main():
    if not _acquire_instance_lock():
        return

    parser = argparse.ArgumentParser(description="Rebalance Alpaca paper account to Bot basket")
    parser.add_argument("--execute", action="store_true", help="Submit real orders (default is dry-run)")
    parser.add_argument("--extended-hours", action="store_true", help="Allow order submission outside US market hours")
    parser.add_argument("--reserve", type=float, default=500.0, help="Cash reserve to leave in account")
    parser.add_argument("--skip-log", action="store_true", help="Skip writing execution record")
    args = parser.parse_args()

    ensure_trading_day()

    cfg = load_alpaca_config()
    client = AlpacaClient(cfg)

    acct = client.get_account()
    total, cash, current_holdings, current_quantities = get_account_summary(client)
    market_open = client.is_market_open()

    # Radar-aware cash reserve (legacy; kept minimal so it does not conflict
    # with the graduated sleeve sizing in dm_paper/sleeve_rebalance_signal.json).
    # The signal weights already embed the defensive posture, so we only keep
    # a small operational cash buffer to avoid zero-cash edge cases.
    # We read FGI/regime directly from market_regime.json so the logged radar
    # stays lockstep with the website Market Radar rather than the signal file's
    # possibly stale embedded copy.
    market_regime = load_market_regime()
    if market_regime:
        reserve_pct, radar_reason = compute_radar_reserve_pct(market_regime)
        reserve_cash = max(RADAR_RESERVE_MIN_USD, total * reserve_pct)
    else:
        reserve_cash = max(RADAR_RESERVE_MIN_USD, total * 0.02)
        radar_reason = f"Operational cash reserve {reserve_cash:.2f} (signal weights drive allocation; market regime unavailable)"

    signal = json.loads(SIGNAL_FILE.read_text())
    signal_date = signal.get("date")
    gate = signal.get("gate", "QQQ")
    target_basket = get_target_basket(signal, total, reserve_cash)
    if not target_basket:
        print("\nNo rebalance needed: sleeve_rebalance_signal.json says signal=false or no target basket.")
        return

    print(f"Account: {acct.get('account_number')} ({'paper' if 'paper' in client.base_url else 'LIVE'})")
    print(f"Market open: {market_open}")
    print(f"Total equity: ${total:,.2f}")
    print(f"Available cash: ${cash:,.2f}")
    print(f"Cash reserve: ${reserve_cash:,.2f} — {radar_reason}")
    print(f"Current positions ({len(current_holdings)}):")
    for sym, mv in sorted(current_holdings.items(), key=lambda x: -x[1]):
        print(f"  {sym:6} ${mv:>10,.2f}")
    print(f"\nBot target basket ({len(target_basket)}):")
    for sym, w in sorted(target_basket.items(), key=lambda x: -x[1]):
        print(f"  {sym:6} {w*100:>6.1f}%")

    orders = compute_rebalance_orders(total, cash, current_holdings, current_quantities, target_basket, reserve_cash=reserve_cash)

    if not orders:
        print("\nNo rebalance needed. Account already matches Bot basket within tolerance.")
        return

    print(f"\nRebalance plan ({len(orders)} orders):")
    total_sell = 0
    total_buy = 0
    for o in orders:
        print(f"  {o['side'].upper():4} {o['symbol']:6} notional=${o['notional']:,.2f} — {o['reason']}")
        if o["side"] == "sell":
            total_sell += o["notional"]
        else:
            total_buy += o["notional"]

    print(f"\nEstimated proceeds from sales: ${total_sell:,.2f}")
    print(f"Estimated buy deployment:      ${total_buy:,.2f}")
    print(f"Estimated cash after:          ${cash + total_sell - total_buy:,.2f}")

    if not args.skip_log:
        append_execution_record(
            executed=False,
            signal_date=signal_date,
            pre_equity=total,
            pre_cash=cash,
            pre_holdings=current_holdings,
            orders=orders,
            order_results=[],
            dry_run=True,
            reason=signal.get("reason", "dry-run plan") + f" | Radar: {radar_reason}",
        )

    if not args.execute:
        print("\nDRY-RUN: no orders submitted. Pass --execute to trade.")
        return

    current_session = client.get_market_session().get("session", "closed")

    # Decide whether we can trade now.
    # By default we trade regular + extended sessions. Overnight is broker/symbol dependent;
    # if --extended-hours is passed we will also try overnight with extended_hours=true.
    can_trade_now = market_open and current_session in ("regular", "extended")
    if current_session == "overnight" and args.extended_hours:
        can_trade_now = True

    if not can_trade_now:
        if current_session == "overnight":
            print("\nABORT: market is in overnight session. Most US stocks do not support overnight fills on Alpaca. Pass --extended-hours to attempt anyway, or wait for 07:00 ET pre-market.")
        else:
            print("\nABORT: market is closed. Pass --extended-hours to allow overnight attempts, or wait for US market hours.")
        return

    # For any session outside regular hours, tag orders with extended_hours=true.
    use_extended = current_session != "regular"

    print(f"\nSubmitting orders... (session={current_session}, extended_hours={use_extended})")
    order_results: List[Dict] = []

    # Phase 1: sells first, verified to terminal state before sizing buys.
    sells = [o for o in orders if o["side"] == "sell"]
    buys = [o for o in orders if o["side"] == "buy"]
    if sells:
        print(f"  -- phase 1: {len(sells)} sell(s)")
        sell_subs = _submit_phase(client, sells, use_extended, order_results)
        _await_fills(client, sell_subs)

    # Phase 2: size buys off ACTUAL post-sale cash, not estimates.
    _, cash_after_sells, _, _ = get_account_summary(client)
    planned_buy = sum(b["notional"] for b in buys)
    actual_budget = max(0.0, cash_after_sells - reserve_cash)
    if planned_buy > 0 and actual_budget < planned_buy:
        scale = actual_budget / planned_buy
        print(f"  -- re-scaling buys x{scale:.3f} to actual post-sale cash ${cash_after_sells:,.2f}")
        for b in buys:
            b["notional"] = round(b["notional"] * scale, 2)
        buys = [b for b in buys if b["notional"] > 50]
    if buys:
        print(f"  -- phase 2: {len(buys)} buy(s), budget ${min(planned_buy, actual_budget):,.2f}")
        buy_subs = _submit_phase(client, buys, use_extended, order_results)
        _await_fills(client, buy_subs)

    append_slippage_journal(order_results, signal_date, current_session)

    if not args.skip_log:
        append_execution_record(
            executed=True,
            signal_date=signal_date,
            pre_equity=total,
            pre_cash=cash,
            pre_holdings=current_holdings,
            orders=orders,
            order_results=order_results,
            dry_run=False,
            reason=signal.get("reason", "executed rebalance") + f" | Radar: {radar_reason} | Session: {current_session} | Extended: {use_extended}",
        )

    filled_n = sum(1 for r in order_results if r.get("status") == "filled")
    slips = [r["slippage_bps"] for r in order_results if r.get("slippage_bps") is not None]
    avg_slip = round(sum(slips) / len(slips), 2) if slips else None
    print(f"\nExecution summary: {filled_n}/{len(order_results)} orders filled"
          + (f", avg slippage {avg_slip:+.2f} bps vs arrival mid." if avg_slip is not None else "."))

    # Sync state immediately after any order execution so downstream consumers
    # (trades log, portfolio data, site sync, narrative pipeline) don't wait
    # for the next cron tick to see the new activity.
    if executed and filled_n > 0 and not dry_run:
        print("\nSyncing bot state and trades immediately...")
        try:
            import subprocess
            subprocess.run(
                [sys.executable, "sync_alpaca_trades.py"],
                cwd=str(WORKSPACE),
                check=False,
                text=True,
                capture_output=True,
                timeout=120,
            )
        except Exception as e:
            print(f"Warning: immediate trade sync failed: {e}")
        try:
            import subprocess
            subprocess.run(
                [sys.executable, "sync_bot_state.py"],
                cwd=str(WORKSPACE),
                check=False,
                text=True,
                capture_output=True,
                timeout=120,
            )
        except Exception as e:
            print(f"Warning: immediate bot-state sync failed: {e}")
        try:
            import subprocess
            subprocess.run(
                ["bash", str(WORKSPACE / "sync_market_analyzer.sh")],
                cwd=str(WORKSPACE),
                check=False,
                text=True,
                capture_output=True,
                timeout=120,
            )
        except Exception as e:
            print(f"Warning: immediate site sync failed: {e}")


if __name__ == "__main__":
    main()
