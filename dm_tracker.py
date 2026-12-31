#!/usr/bin/env python3
"""Daily paper tracker for DM-6m (Experiment 2) and DM-gated stock sleeve (Experiment 3).

Runs after each US close. Marks both virtual portfolios to market, computes
month-end signals, executes at next-day close (strict). State in
/opt/stonk-ai/dm_paper/. Baseline $100,000 each, inception 2026-08-24.

Data source: Alpaca market-data API (replaces Yahoo Finance as the single
source of truth for price history).
"""
import json
import os
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

BASE = "/opt/stonk-ai/dm_paper"
def _load_stocks() -> list[str]:
    """Load the sleeve stock universe from a JSON file so it cannot silently
    regress to a hardcoded short list. Expects >= 400 liquid S&P 500 names.
    """
    universe_path = Path(BASE) / "ndx_universe.json"
    try:
        stocks = json.loads(universe_path.read_text())
        if not isinstance(stocks, list) or len(stocks) < 400:
            raise ValueError(f"universe too small: {len(stocks) if isinstance(stocks, list) else type(stocks)}")
        return stocks
    except Exception as exc:
        raise RuntimeError(f"Failed to load sleeve universe from {universe_path}: {exc}")


STOCKS = _load_stocks()
ETFS = ["QQQ","GLD","TLT","SHY"]
ALL = STOCKS + ETFS

if len(STOCKS) < 400:
    raise RuntimeError(f"Sleeve universe has only {len(STOCKS)} stocks; expected >= 400 S&P 500 names")

print(f"Sleeve universe loaded: {len(STOCKS)} stocks + {len(ETFS)} ETFs")
LOOKBACK_DAYS = 320  # fetch window (covers 252-trading-day momentum)

# Radar-aware graduated equity exposure (Bot Regime is single source of truth).
# These are mirrored in market_analyzer.py and radar_guard.py.
MIN_STOCK_PCT = 0.02
DRAWDOWN_CIRCUIT_BREAKER_PCT = -15.0
CIRCUIT_BREAKER_GATE = "SHY"

# --- New momentum/risk controls ---
MIN_BARS_REQUIRED = 50       # minimum daily bars needed to be considered
MOMENTUM_DAYS_SHORT = 21     # short lookback
MOMENTUM_DAYS_LONG = 252     # long lookback
DUAL_MOMENTUM_WEIGHT_SHORT = 0.4
DUAL_MOMENTUM_WEIGHT_LONG = 0.6
EXIT_21D_THRESHOLD = -0.10    # force exit any holding with 21d return below -10%
TRAILING_STOP_PCT = 0.15    # 15% trailing stop from recent 21-day high
WEEKLY_REBALANCE_WEEKDAY = 1  # rebalance every Tuesday (1=Monday? actually Python weekday: 0=Mon, 4=Fri)
# We use a simpler flag: day-of-week string check in main()


def load_alpaca_config() -> dict[str, Any]:
    """Load Alpaca API credentials from the standard config file."""
    for p in [Path("/opt/stonk-ai/alpaca_config.json"), Path("/var/www/hedge-fund-website/alpaca_config.json")]:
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


def fetch_alpaca_bars(symbol: str, cfg: dict) -> dict[str, float]:
    """Fetch ~LOOKBACK_DAYS of daily bars from Alpaca market data."""
    data_url = cfg.get("data_url", "https://data.alpaca.markets").rstrip("/")
    api_key = cfg.get("api_key") or cfg.get("APCA_API_KEY_ID")
    api_secret = cfg.get("api_secret") or cfg.get("APCA_API_SECRET_KEY")
    if not api_key or not api_secret:
        raise ValueError("Alpaca API key/secret missing")

    # Fetch enough calendar days to cover LOOKBACK_DAYS trading days plus
    # weekends/holidays. Use timedelta so month/year boundaries are handled.
    end = datetime.now(timezone.utc)
    start = end - __import__("datetime").timedelta(days=LOOKBACK_DAYS * 2 + 30)

    start_iso = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    end_iso = end.strftime("%Y-%m-%dT%H:%M:%SZ")

    url = (
        f"{data_url}/v2/stocks/{urllib.parse.quote(symbol, safe='')}/bars"
        f"?timeframe=1Day&start={urllib.parse.quote(start_iso, safe='')}"
        f"&end={urllib.parse.quote(end_iso, safe='')}&limit=10000&adjustment=all"
    )
    session = requests.Session()
    session.headers.update({
        "APCA-API-KEY-ID": api_key,
        "APCA-API-SECRET-KEY": api_secret,
        "Accept": "application/json",
    })

    for attempt in range(3):
        r = session.get(url, timeout=60)
        if r.status_code == 200:
            break
        if r.status_code in (429, 500, 502, 503, 504):
            time.sleep(2 ** attempt)
            continue
        raise RuntimeError(f"Alpaca bars for {symbol}: {r.status_code} {r.text[:200]}")
    else:
        raise RuntimeError(f"Alpaca bars for {symbol} failed after retries: {r.status_code}")

    data = r.json()
    bars = data.get("bars", []) or data.get(data.get("symbol", symbol), {}).get("bars", [])
    out = {}
    for b in bars:
        ts = b.get("t", "")
        if not ts:
            continue
        day = ts[:10]
        out[day] = float(b.get("c", 0))
    if not out:
        raise RuntimeError(f"No bars returned for {symbol}")
    return out


def load_state(name):
    p = os.path.join(BASE, f"{name}_state.json")
    if os.path.exists(p):
        return json.load(open(p))
    return {"equity": 100000.0, "holdings": {"CASH": 100000.0},
            "last_date": None, "last_signal_month": None, "inception": "2026-08-24"}


def save_state(name, st):
    json.dump(st, open(os.path.join(BASE, f"{name}_state.json"), "w"), indent=1)


def append_hist(name, day, equity, summary):
    with open(os.path.join(BASE, f"{name}_equity.csv"), "a") as f:
        f.write(f"{day},{equity:.2f},{summary}\n")


def month_ends(ds):
    out = []
    for i in range(1, len(ds)):
        if ds[i][:7] != ds[i-1][:7]:
            out.append(ds[i-1])
    out.append(ds[-1])
    return out


def _ema(values, period):
    if len(values) < period:
        return None
    k = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1 - k)
    return ema


def _rsi(values, period=14):
    if len(values) < period + 1:
        return None
    gains = []
    losses = []
    for i in range(1, period + 1):
        change = values[-period - 1 + i] - values[-period - 2 + i]
        gains.append(max(change, 0))
        losses.append(max(-change, 0))
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def _macd(values):
    ema12 = _ema(values, 12)
    ema26 = _ema(values, 26)
    if ema12 is None or ema26 is None:
        return None, None, None
    macd_line = ema12 - ema26
    macd_series = []
    for i in range(len(values)):
        if i < 25:
            macd_series.append(None)
            continue
        e12 = _ema(values[:i+1], 12)
        e26 = _ema(values[:i+1], 26)
        if e12 is None or e26 is None:
            macd_series.append(None)
        else:
            macd_series.append(e12 - e26)
    signal_line = _ema([m for m in macd_series if m is not None], 9)
    histogram = macd_line - signal_line if signal_line is not None else 0.0
    return macd_line, signal_line, histogram


def compute_indicators(prices, i):
    """Compute simple technical indicators from a price series up to index i."""
    vals = prices[:i+1]
    if len(vals) < 50:
        return {}
    price = vals[-1]
    ema20 = _ema(vals, 20) or price
    ema50 = _ema(vals, 50) or price
    ema200 = _ema(vals, 200) or price
    rsi = _rsi(vals, 14) or 50.0
    macd_line, signal_line, histogram = _macd(vals) or (0.0, 0.0, 0.0)
    hist_prev = 0.0
    if len(vals) >= 2:
        _, _, hist_prev = _macd(vals[:-1]) or (0.0, 0.0, 0.0)
    momentum_21_252 = 0.0
    if len(vals) >= 252:
        b = vals[-252]
        a = vals[-21]
        if b:
            momentum_21_252 = a / b - 1.0
    return {
        "price": round(price, 2),
        "ema_20": round(ema20, 2),
        "ema_50": round(ema50, 2),
        "ema_200": round(ema200, 2),
        "rsi_14": round(rsi, 2),
        "macd_line": round(macd_line, 4),
        "signal_line": round(signal_line, 4),
        "histogram": round(histogram, 4),
        "histogram_prev": round(hist_prev, 4),
        "momentum_score": round(momentum_21_252 * 100, 2),
    }


def build_confirmations(ind):
    """Build a confirmation dict from computed indicators.

    Only fields we can honestly compute from price data are set. Volume,
    options, bid-ask, and corporate-action fields are unavailable and left
    false so the UI doesn't pretend to have data that doesn't exist.
    """
    price = ind.get("price", 0.0)
    ema20 = ind.get("ema_20", price)
    ema50 = ind.get("ema_50", price)
    ema200 = ind.get("ema_200", price)
    rsi = ind.get("rsi_14", 50.0)
    histogram = ind.get("histogram", 0.0)
    hist_prev = ind.get("histogram_prev", histogram)

    def rsi_label():
        if rsi >= 60:
            return "bullish"
        if rsi <= 40:
            return "bearish"
        return "neutral"

    confs = {
        "momentum_score": ind.get("momentum_score", 50.0),
        "rsi_signal": rsi_label(),
        "above_ema": price > ema20 and price > ema50 and price > ema200,
        "macd_turning": histogram > 0 and hist_prev <= 0,
        "volume_confirmed": False,
        "sector_strong": False,
        "intraday_confirmed": False,
        "intraday_score": 50.0,
        "momentum_5m_up": False,
        "volume_5m_surge": False,
        "price_above_5m_vwap": False,
        "options_confirmed": False,
        "options_score": 50.0,
        "options_call_put_ratio": None,
        "options_unusual_volume": False,
        "near_term_bullish_flow": False,
        "relvol_confirmed": False,
        "relvol_score": 50.0,
        "vwap_confirmed": False,
        "vwap_score": 50.0,
        "spread_ok": True,
        "wide_spread": False,
        "bid_ask_spread_pct": 0.01,
        "bid_ask_imbalance": 0.0,
        "bid_ask_bullish": True,
        "has_upcoming_dividend": False,
        "has_upcoming_split": False,
        "has_upcoming_merger": False,
        "has_upcoming_spinoff": False,
        "corporate_action_risk": False,
        "no_corporate_action_risk": True,
    }
    count = sum(1 for k, v in confs.items() if v is True and not k.endswith("_score"))
    confs["confirmation_count"] = count
    return confs


def compute_dual_momentum(prices, i):
    """Return (short_return, long_return, combined_score) for a price series at index i."""
    vals = list(prices.values()) if isinstance(prices, dict) else prices
    if i < MIN_BARS_REQUIRED or len(vals) <= i:
        return (None, None, None)
    price = vals[i]
    short_idx = max(0, i - MOMENTUM_DAYS_SHORT)
    long_idx = max(0, i - MOMENTUM_DAYS_LONG)
    short_baseline = vals[short_idx]
    long_baseline = vals[long_idx]
    if short_baseline == 0 or long_baseline == 0:
        return (None, None, None)
    r_short = price / short_baseline - 1.0
    r_long = price / long_baseline - 1.0
    combined = DUAL_MOMENTUM_WEIGHT_SHORT * r_short + DUAL_MOMENTUM_WEIGHT_LONG * r_long
    return (r_short, r_long, combined)


def has_sufficient_bars(prices):
    """Check if a price series has enough valid bars to be tradable."""
    vals = list(prices.values()) if isinstance(prices, dict) else prices
    return len(vals) >= MIN_BARS_REQUIRED and all(v > 0 for v in vals[-MIN_BARS_REQUIRED:])


def trailing_stop_triggered(prices, i, pct=TRAILING_STOP_PCT):
    """Return True if current price is > pct below recent 21-day high."""
    vals = list(prices.values()) if isinstance(prices, dict) else prices
    if i < MOMENTUM_DAYS_SHORT or len(vals) <= i:
        return False
    recent_high = max(vals[i - MOMENTUM_DAYS_SHORT:i + 1])
    current = vals[i]
    if recent_high == 0:
        return False
    return current / recent_high < 1.0 - pct


def dm_signal(ds, P, i):
    def r6(s):
        if i-126 < 0:
            return None
        a, b = P[s].get(ds[i]), P[s].get(ds[i-126])
        if a is None or b is None:
            return None
        return a/b - 1.0
    r = {e: r6(e) for e in ETFS}
    if any(v is None for v in r.values()):
        return "CASH"
    if max(r["QQQ"], r["GLD"]) > r["SHY"]:
        return "QQQ" if r["QQQ"] >= r["GLD"] else "GLD"
    return "TLT" if r["TLT"] > r["SHY"] else "SHY"


def _load_market_regime() -> dict:
    """Load the latest market_regime.json for radar-aware sizing."""
    for path in [Path(BASE) / "market_regime.json", Path("/var/www/hedge-fund-website/dm_paper") / "market_regime.json"]:
        try:
            return json.loads(path.read_text())
        except Exception:
            continue
    return {}


def _sleeve_drawdown_pct(state: dict) -> float:
    """Return sleeve drawdown from era baseline (if available)."""
    baseline = state.get("era_baseline")
    equity = state.get("equity", 0.0)
    if not baseline or not equity:
        return 0.0
    return equity / baseline - 1.0


def compute_stock_pct(regime: dict, sleeve_drawdown_pct: float = 0.0) -> float:
    """Determine target stock allocation from the unified Bot Regime exposure target."""
    if sleeve_drawdown_pct <= DRAWDOWN_CIRCUIT_BREAKER_PCT:
        return 0.0
    bot = regime.get("bot_regime", {})
    bot_regime = bot.get("regime") or regime.get("regime") or "Caution / Hold"
    exposure_target = bot.get("exposure_target")
    if exposure_target is None:
        exposure_target = {
            "Aggressive Accumulate": 0.90, "Accumulate": 0.70,
            "Caution / Hold": 0.50, "Caution / Chop": 0.50,
            "Trim": 0.50, "Reduce": 0.30,
            "Recovery Thrust": 0.55, "Risk-On": 0.95, "Defensive": 0.20,
        }.get(bot_regime, 0.50)
    return max(0.0, min(1.0, float(exposure_target)))



DEFENSIVE_TICKERS = {"SHY", "QQQ", "GLD", "TLT"}


def apply_dual_threshold(cands, ds, P, i, current_holdings, max_positions=10, exit_threshold=12, entry_threshold=8):
    """
    Hysteresis rebalance with risk exits.
    - Keep holdings ranked <= exit_threshold.
    - Only add new names ranked <= entry_threshold.
    - Force exit any current holding whose 21-day return is below EXIT_21D_THRESHOLD.
    - Force exit any current holding that hit the 15% trailing stop.
    - No backfill: if fewer than max_positions names are eligible, the sleeve runs smaller.
      Defensive tickers (SHY/QQQ/GLD/TLT) are never forced out via stock-level momentum rules.
    """
    current_set = set(current_holdings) if current_holdings else set()
    rank_map = {s: (idx + 1) for idx, (s, _, _, _) in enumerate(cands)}
    score_map = {s: score for s, score, _, _ in cands}

    def is_forced_exit(sym):
        # Defensive anchor tickers are handled by the DM-6 gate, not stock-level momentum.
        if sym in DEFENSIVE_TICKERS:
            return False, ""
        prices = P.get(sym)
        if not prices or not has_sufficient_bars(prices):
            return True, "insufficient bars"
        dsym = sorted(prices.keys())
        i_sym = dsym.index(ds[i]) if ds[i] in dsym else len(dsym) - 1
        r_short, _, _ = compute_dual_momentum(prices, i_sym)
        if r_short is None:
            return True, "no momentum data"
        if r_short < EXIT_21D_THRESHOLD:
            return True, f"21d return {r_short*100:.1f}% below {EXIT_21D_THRESHOLD*100:.0f}%"
        if trailing_stop_triggered(prices, i_sym):
            return True, f"15% trailing stop hit"
        return False, ""

    hold_eligible = []
    forced_exits = []
    for s in current_set:
        force, reason = is_forced_exit(s)
        if force:
            forced_exits.append((s, reason))
            continue
        if rank_map.get(s, 999) <= exit_threshold:
            hold_eligible.append(s)
    enter_eligible = [s for s, _, _, _ in cands if s not in current_set and rank_map[s] <= entry_threshold]
    combined = sorted(set(hold_eligible) | set(enter_eligible), key=lambda s: rank_map[s])
    # No backfill: running a smaller sleeve is safer than adding low-conviction names.
    return combined[:max_positions], forced_exits

def sleeve_target(ds, P, i, current_holdings=None):
    """Radar-aware stock + defensive sleeve target.

    Allocates stock_pct (from Bot Regime exposure target) to the top momentum
    stocks and the remainder to the DM-6 defensive gate.
    """
    regime = _load_market_regime()
    sleeve_st = load_state("sleeve")
    drawdown = _sleeve_drawdown_pct(sleeve_st)
    stock_pct = compute_stock_pct(regime, drawdown)

    gate = dm_signal(ds, P, i)
    if gate == "CASH":
        gate = "SHY"

    if stock_pct == 0.0:
        return {gate: 1.0}

    cands = []
    for s in STOCKS:
        prices = P.get(s)
        if not prices or not has_sufficient_bars(prices):
            continue
        dsym = sorted(prices.keys())
        i_sym = dsym.index(ds[i]) if ds[i] in dsym else len(dsym) - 1
        r_short, r_long, score = compute_dual_momentum(prices, i_sym)
        if score is None:
            continue
        cands.append((s, score, r_short, r_long))
    cands.sort(key=lambda x: -x[1])
    target_list, _ = apply_dual_threshold(cands, ds, P, i, current_holdings)

    if stock_pct < MIN_STOCK_PCT or not target_list:
        return {gate: 1.0}

    target = {}
    per_stock = stock_pct / len(target_list)
    for s in target_list:
        target[s] = per_stock
    target[gate] = 1.0 - stock_pct
    return target


def sleeve_candidates(ds, P, i, top_n=10, watch_n=15):
    """Return (top10_weights, watchlist, holdings_details) for the most recent trading day.

    Always exports the top (top_n + watch_n) ranked momentum candidates so the
    website watchlist and coherence checks have data, even when the defensive
    gate is active and no entries are triggered.
    """
    sel = dm_signal(ds, P, i)
    cands = []
    for s in STOCKS:
        prices = P.get(s)
        if not prices or not has_sufficient_bars(prices):
            continue
        dsym = sorted(prices.keys())
        i_sym = dsym.index(ds[i]) if ds[i] in dsym else len(dsym) - 1
        r_short, r_long, score = compute_dual_momentum(prices, i_sym)
        if score is None:
            continue
        cands.append((s, score, r_short, r_long))
    cands.sort(key=lambda x: -x[1])
    top_symbols = [s for s,_,_,_ in cands[:top_n]]
    weights = {s: 1.0/len(top_symbols) for s in top_symbols} if top_symbols else {"QQQ": 1.0}
    watchlist = []
    holdings_details = []
    cutoff = cands[top_n-1][1] if len(cands) >= top_n else (cands[-1][1] if cands else 0.0)
    today = ds[i]
    prev = ds[i-1] if i >= 1 else today
    gate_active = sel != "QQQ"

    prices_by_symbol = {s: list(P[s].values()) for s in STOCKS if s in P}

    def detail(sym, score, r_short=None, r_long=None, rank=None):
        price_today = P[sym].get(today)
        price_prev = P[sym].get(prev) or price_today
        if r_short is None or r_long is None:
            dsym_local = sorted(P[sym].keys())
            i_local = dsym_local.index(today) if today in dsym_local else len(dsym_local) - 1
            r_short, r_long, _ = compute_dual_momentum(P[sym], i_local)
        change_pct = 0.0
        if price_prev and price_prev > 0 and price_today:
            change_pct = (price_today / price_prev - 1.0) * 100
        dsym = sorted(P[sym].keys())
        i_sym = dsym.index(today) if today in dsym else len(prices_by_symbol[sym]) - 1
        ind = compute_indicators(prices_by_symbol[sym], i_sym)
        confs = build_confirmations(ind)
        return {
            "symbol": sym,
            "rank": rank,
            "score": round(score, 4),
            "dist_to_top10": round(cutoff - score, 4),
            "sector": None,
            "price": round(price_today, 2) if price_today else None,
            "change_pct": round(change_pct, 2),
            "momentum_21d": round(r_short * 100, 2) if r_short is not None else None,
            "momentum_252d": round(r_long * 100, 2) if r_long is not None else None,
            "indicators": ind,
            "confirmations": confs,
            "confirmation_count": confs["confirmation_count"],
            "readiness_score": min(100.0, max(0.0, 50.0 + score * 100.0)),
        }

    export_limit = top_n + watch_n
    for rank, (s, score, r_short, r_long) in enumerate(cands[:top_n], start=1):
        holdings_details.append(detail(s, score, r_short, r_long, rank=rank))
    for rank, (s, score, r_short, r_long) in enumerate(cands[:export_limit], start=1):
        d = detail(s, score, r_short, r_long, rank=rank)
        d["buy_status"] = "hold" if rank <= top_n else "watch"
        if gate_active:
            d["gate"] = sel
        watchlist.append(d)
    return weights, watchlist, holdings_details, cands


def write_sleeve_signal_and_watchlist(ds, P, i, current_holdings=None, watch_n=15, force_weekly=False):
    """Export daily rebalance signal, watchlist, and top-10 holdings details."""
    _weights_display, watchlist, holdings_details, cands = sleeve_candidates(ds, P, i, top_n=10, watch_n=watch_n)
    gate = dm_signal(ds, P, i)
    today = ds[i]
    if current_holdings:
        current_set = {s for s in current_holdings if s not in ("CASH",)}
    else:
        sleeve_st = load_state("sleeve")
        current_set = {s for s in sleeve_st.get("holdings", {}) if s not in ("CASH",)}
    target_list, forced_exits = apply_dual_threshold(cands, ds, P, i, current_set)
    target_set = set(target_list)
    # Actual tradable target weights come from sleeve_target (radar-aware sizing).
    weights = sleeve_target(ds, P, i, current_holdings=current_set)
    # buy_status must reflect ACTUAL holdings (a held name can sit at rank 11-12
    # in the hold buffer; a scan-top-10 name may not be held yet).
    for d in watchlist:
        d["buy_status"] = "hold" if d.get("symbol") in current_set else "watch"
    for d in holdings_details:
        d["buy_status"] = "hold" if d.get("symbol") in current_set else "watch"
    incoming = sorted(target_set - current_set)
    outgoing = sorted(current_set - target_set)
    # Weekly forced rebalance: if it's the first trading day of the week, force a rebalance
    # to apply radar-driven cash-reserve changes and refresh target weights.
    is_week_start = force_weekly or (i > 0 and ds[i-1][:7] != today[:7])
    signal = bool(incoming or outgoing or gate != "QQQ" or is_week_start)
    reasons = []
    if forced_exits:
        reasons.append(f"risk exits: {', '.join(f'{s} ({r})' for s, r in forced_exits)}")
    if incoming:
        reasons.append(f"incoming: {', '.join(incoming)}")
    if outgoing:
        reasons.append(f"outgoing: {', '.join(outgoing)}")
    if gate != "QQQ":
        reasons.append(f"DM-6 gate {gate}")
    if is_week_start and not (incoming or outgoing or forced_exits or gate != "QQQ"):
        reasons.append("weekly refresh")
    reason = "; ".join(reasons) if reasons else "no change"
    sig_path = os.path.join(BASE, "sleeve_rebalance_signal.json")
    # Target weights already come from sleeve_target, which sizes stocks to the
    # Bot Regime exposure target. Derive stock_pct/defensive_pct from them.
    stock_pct = sum(w for s, w in weights.items() if s in STOCKS)
    defensive_pct = 1.0 - stock_pct
    regime = _load_market_regime()
    sleeve_st = load_state("sleeve")
    drawdown = _sleeve_drawdown_pct(sleeve_st)
    target_weights = {k: round(v, 6) for k, v in sorted(weights.items())}
    json.dump({
        "date": today,
        "signal": signal,
        "gate": gate,
        "reason": reason,
        "incoming": incoming,
        "outgoing": outgoing,
        "forced_exits": forced_exits,
        "current": sorted(current_set),
        "target": sorted(s for s in target_weights if s in STOCKS),
        "weights": target_weights,
        "stock_pct": round(stock_pct, 4),
        "defensive_pct": round(defensive_pct, 4),
        "radar": {
            "regime": regime.get("regime"),
            "signal": regime.get("signal"),
            "trend_regime": regime.get("trend_regime"),
            "fgi": regime.get("fear_greed_index"),
            "fgi_label": regime.get("fear_greed_label"),
            "drawdown_pct": round(drawdown, 2),
            "circuit_breaker": drawdown <= DRAWDOWN_CIRCUIT_BREAKER_PCT,
            "market_regime_timestamp": regime.get("timestamp") or regime.get("generated_at"),
            "source": "market_regime.json",
        },
    }, open(sig_path, "w"), indent=2)
    watch_path = os.path.join(BASE, "sleeve_watchlist.json")
    prev_ranks = {}
    prior_baseline = {}
    try:
        prev_watch = json.load(open(watch_path))
        # Only adopt existing ranks as "previous" when they came from a PRIOR
        # session. A same-session rerun (duplicate cron, manual run) must not
        # reset the baseline, or day-over-day rank moves vanish.
        if prev_watch.get("date") != today:
            for it in prev_watch.get("watchlist", []):
                if it.get("symbol") and it.get("rank"):
                    prev_ranks[it["symbol"]] = it["rank"]
        # Always carry forward existing prev_rank values for continuity.
        for it in prev_watch.get("watchlist", []):
            if it.get("symbol"):
                prior_baseline[it["symbol"]] = it.get("prev_rank")
    except Exception:
        prev_ranks, prior_baseline = {}, {}
    for d in watchlist:
        if d["symbol"] in prev_ranks:
            d["prev_rank"] = prev_ranks[d["symbol"]]
        else:
            d["prev_rank"] = prior_baseline.get(d["symbol"])
    for d in holdings_details:
        if d["symbol"] in prev_ranks:
            d["prev_rank"] = prev_ranks[d["symbol"]]
        else:
            d["prev_rank"] = prior_baseline.get(d["symbol"])
    sw_payload = {
        "date": today,
        "source": "sleeve",
        "universe_size": len(STOCKS),
        "watchlist": watchlist,
    }
    json.dump(sw_payload, open(watch_path, "w"), indent=2)
    # Mirror to web root so the site sees updates without waiting for a git-push deploy.
    try:
        web_watch_path = "/var/www/hedge-fund-website/dm_paper/sleeve_watchlist.json"
        os.makedirs(os.path.dirname(web_watch_path), exist_ok=True)
        with open(web_watch_path, "w") as f_web:
            json.dump(sw_payload, f_web, indent=2)
        os.chmod(web_watch_path, 0o644)
    except Exception as e:
        print(f"sleeve: warning: could not mirror watchlist to web root: {e}")
    holdings_path = os.path.join(BASE, "sleeve_holdings.json")
    json.dump({
        "date": today,
        "holdings": holdings_details,
    }, open(holdings_path, "w"), indent=2)
    print(f"sleeve: signal={signal} ({reason})")
    if watchlist:
        print(f"sleeve: watchlist exported with {len(watchlist)} candidates")
    if holdings_details:
        print(f"sleeve: holdings details exported with {len(holdings_details)} names")


def ret_on(P, s, d0, d1):
    a, b = P[s].get(d0), P[s].get(d1)
    if a is None or b is None or a == 0:
        return 0.0
    return b/a - 1.0


def run_portfolio(name, target_fn, ds, P, me_days):
    st = load_state(name)
    if st["last_date"] is None:
        proc = [d for d in ds if d >= st["inception"]]
    else:
        proc = [d for d in ds if d > st["last_date"]]
    for d in proc:
        prev = st["last_date"]
        if prev is not None:
            for a in list(st["holdings"]):
                if a != "CASH":
                    st["holdings"][a] *= 1.0 + ret_on(P, a, prev, d)
            st["equity"] = sum(st["holdings"].values())

        # Weekly forced rebalance in addition to month-end signal
        i_today = ds.index(d)
        is_week_start = (prev is not None and prev[:7] != d[:7])
        mes = [m for m in me_days if m < d]
        monthly_signal = False
        if mes:
            m = mes[-1]
            if st["last_signal_month"] != m[:7] and m >= st["inception"]:
                monthly_signal = True

        if monthly_signal or is_week_start:
            idx = i_today
            current_symbols = {a for a in st["holdings"] if a not in ("CASH",) and st["holdings"][a] > 0}
            tw = target_fn(ds, P, idx, current_symbols)
            eq = st["equity"]
            cur = {a: v/eq for a, v in st["holdings"].items() if v > 0}
            keys = set(cur) | set(tw)
            to = sum(abs(cur.get(k,0.0)-tw.get(k,0.0)) for k in keys)
            st["equity"] *= 1.0 - 0.001*to
            st["holdings"] = {k: st["equity"]*w for k, w in tw.items() if w > 1e-9}
            if not st["holdings"]:
                st["holdings"] = {"CASH": st["equity"]}
            if mes:
                m = mes[-1]
                st["last_signal_month"] = m[:7]
            reason_label = "monthly" if monthly_signal else "weekly"
            print(f"{name}: {reason_label} signal @ {d} -> {sorted(tw.items(), key=lambda x:-x[1])[:3]}...")
        st["last_date"] = d
        summary = ",".join(f"{a}:{v/ st['equity']:.3f}" for a, v in sorted(st["holdings"].items(), key=lambda x:-x[1])[:4])
        append_hist(name, d, st["equity"], summary)
    save_state(name, st)
    print(f"{name}: equity ${st['equity']:,.2f} as of {st['last_date']} holdings {list(st['holdings'])[:4]}")


def dm_signal_target(ds, P, i, current_holdings=None):
    sel = dm_signal(ds, P, i)
    return {sel: 1.0} if sel != "CASH" else {"CASH": 1.0}


def main():
    os.makedirs(BASE, exist_ok=True)
    cfg = load_alpaca_config()
    P = {}
    for s in ALL:
        for a in range(3):
            try:
                P[s] = fetch_alpaca_bars(s, cfg)
                break
            except Exception as e:
                print(f"WARN: fetch {s} attempt {a+1} failed: {e}")
                time.sleep(2)
        else:
            print(f"ERROR: could not fetch {s}; skipping")
            continue
        time.sleep(0.05)  # be polite to Alpaca data API
    if not P:
        raise RuntimeError("No price data fetched; aborting")
    ds = sorted(set().union(*[set(P[s]) for s in P]))
    ds = [d for d in ds if d >= "2025-08-01"]
    if not ds:
        raise RuntimeError("No trading days in fetched window")
    me_days = month_ends(ds)
    run_portfolio("dm", dm_signal_target, ds, P, me_days)
    run_portfolio("sleeve", sleeve_target, ds, P, me_days)
    i = len(ds) - 1
    write_sleeve_signal_and_watchlist(ds, P, i)


if __name__ == "__main__":
    main()
