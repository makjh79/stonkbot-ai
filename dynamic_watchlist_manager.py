#!/usr/bin/env python3
"""
Dynamic Watchlist Manager v2.2

Syncs the website watchlist from the signal engine and re-ranks/tiers using
the composite Alpaca + FMP scoring engine in tier_engine.py.
"""

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from alpaca_data import get_data_hub
from signal_rules import (
    assign_tier,
    compute_confirmation_count,
    expected_display_tier_for_signal,
    hard_confirmation_count,
    is_entry_eligible,
    ENTRY_READINESS_MIN,
    ENTRY_MIN_CONFIRMATIONS,
    TIER_BUILDING_MIN,
    TIER_DISPLAY_MAP,
    TIER_STRONG_NOW_MIN,
)
from tier_engine import compute_tier, rank_signals as rank_by_composite
from stonk_utils import atomic_write_json
import argparse
import logging
import subprocess
logger = logging.getLogger(__name__)

# High-beta basket config (matches risk_engine.py / trading_bot.py)
MAX_HIGH_BETA_DEPLOYED_PCT = 0.35
# Opportunistic headroom: exceptional PRIME candidates can queue above the steady cap.
OPPORTUNISTIC_HIGH_BETA_CAP = 0.40
HIGH_BETA_SPY_BETA_THRESHOLD = 1.2
HIGH_BETA_SPY_CORR_THRESHOLD = 0.70
CORRELATION_REPORT_PATH = Path("/var/www/hedge-fund-website/correlation_report.json")

# Diversification candidate thresholds (mirror paper_rebalancer.py / trading_bot.py)
DIVERSIFICATION_READINESS_MIN = 65.0
DIVERSIFICATION_CONFIRMATIONS_MIN = 2
DIVERSIFICATION_MAX_SECTOR_PCT = 0.30


def _symbol_sector(symbol: str) -> str:
    """Return sector mapping (synced with signal_engine.py / paper_rebalancer.py)."""
    sectors = {
        "Technology": ["AAPL", "MSFT", "GOOGL", "AMZN", "META", "NVDA", "NFLX", "CRM", "ORCL", "ADBE", "INTU", "IBM", "INTC", "SNOW", "MDB", "GTLB", "CFLT", "ESTC", "PSTG", "DOCN", "VEEV", "TEAM", "NOW", "NET", "DDOG", "OKTA", "PATH", "PLTR", "UBER", "ABNB", "EXPE", "SPOT", "ROKU", "PINS", "SNAP", "TTD", "SHOP"],
        "Semiconductors": ["AMD", "MU", "LRCX", "AMAT", "KLAC", "SNPS", "CDNS", "MRVL", "NXPI", "QCOM", "SWKS", "TER", "ON", "AVGO", "TXN"],
        "Cybersecurity": ["CRWD", "PANW", "ZS", "FTNT", "CYBR", "S"],
        "Fintech": ["HOOD", "COIN", "SQ", "UPST", "AFRM", "SOFI", "PAYO", "LMND", "RELY", "PYPL", "FIS", "V", "GS", "MS", "BLK", "SCHW"],
        "Consumer/Platform": ["UBER", "DKNG", "SHOP", "TTD", "ROKU", "PINS", "SNAP", "ABNB", "EXPE", "SPOT", "ELF", "APP", "DUOL", "CHWY", "ETSY", "LULU", "NKE", "COST", "WMT", "HD"],
        "EV/Mobility": ["TSLA", "RIVN", "LCID", "NIO", "XPEV"],
        "Healthcare": ["UNH", "LLY", "JNJ", "PFE", "ABBV", "MRK", "TMO", "VRTX", "BMY", "REGN", "GILD", "ISRG", "ZBH", "ILMN", "SGEN"],
        "Energy": ["XOM", "CVX", "COP", "SLB", "EOG", "PSX", "MPC", "OXY"],
        "Industrials": ["GE", "CAT", "UNP", "HON", "UPS", "RTX", "LMT", "DE"],
        "Financials": ["JPM", "BAC", "WFC", "GS", "MS", "BLK", "SCHW", "V"],
        "Communications/Media": ["DIS", "CMCSA", "TMUS", "CHTR", "WBD", "PARA"],
    }
    for sector, symbols in sectors.items():
        if symbol in symbols:
            return sector
    return "Other"


def load_high_beta_symbols() -> set:
    """Load high-beta symbols from the correlation report."""
    try:
        data = json.loads(CORRELATION_REPORT_PATH.read_text())
        basket = set()
        for symbol, metrics in data.get("betas", {}).items():
            beta = metrics.get("spy")
            corr = metrics.get("spy_corr")
            if (beta is not None and beta > HIGH_BETA_SPY_BETA_THRESHOLD) or (corr is not None and corr > HIGH_BETA_SPY_CORR_THRESHOLD):
                basket.add(symbol)
        return basket
    except Exception as e:
        logger.warning(f"Silent error suppressed: {type(e).__name__}: {e}")
        return set()

# Paths
SIGNALS_FILE = Path("/opt/stonk-ai/signals.json")
MARKET_REGIME_FILE = Path("/opt/stonk-ai/dm_paper/market_regime.json")
WATCHLIST_CHANGES_FILE = Path("/var/www/hedge-fund-website/watchlist_changes.json")
LIVE_WATCHLIST_FILE = Path("/var/www/hedge-fund-website/ai_watchlist_live.json")
WATCHLIST_META_FILE = Path("/var/www/hedge-fund-website/watchlist_meta.json")
TIER_HISTORY_FILE = Path("/opt/stonk-ai/tier_history.json")


# ---------------------------------------------------------------------------
# Regime-aware trading rules
# ---------------------------------------------------------------------------
def load_market_regime() -> Dict:
    """Load the new regime engine output."""
    if not MARKET_REGIME_FILE.exists():
        return {}
    try:
        data = json.loads(MARKET_REGIME_FILE.read_text(encoding="utf-8"))
        return data.get("regime_engine", {})
    except Exception as e:
        logger.warning(f"Could not load market regime: {type(e).__name__}: {e}")
        return {}


def regime_buy_gate(regime: Dict, tier: str, readiness: float) -> Tuple[str, str]:
    """
    Return (status, reason) for a candidate given the current market regime.

    Status:
      queued   - allowed to enter
      add      - held and allowed to add
      blocked  - regime gate blocked
    """
    label = regime.get("regime", "Caution / Chop")

    # Defensive: pause new buys entirely
    if label == "Defensive":
        return "blocked", "Defensive regime: new buys paused"

    # Recovery Thrust: PRIME/CONVICTION at half sizing, but never larger than Caution
    if label == "Recovery Thrust":
        if tier in ("PRIME", "STRONG_NOW", "CONVICTION", "NOW"):
            return "queued", f"{label}: selective PRIME/CONVICTION at half size"
        return "blocked", f"{label}: only PRIME/CONVICTION allowed"

    # Caution / Chop: only PRIME / STRONG_NOW / highest-conviction, reduced size
    if label in ("Caution / Chop",):
        if tier in ("PRIME", "STRONG_NOW"):
            return "queued", f"{label}: PRIME only entry"
        return "blocked", f"{label}: only PRIME tier allowed"

    # Risk-On: all tiers eligible (existing behavior)
    return "queued", f"{label}: normal entry"


def regime_sizing_multiplier(regime: Dict, readiness: float) -> float:
    """Scale target position size by regime."""
    label = regime.get("regime", "Caution / Chop")
    base = _readiness_sizing_multiplier(readiness)
    if label == "Risk-On":
        return base
    if label == "Recovery Thrust":
        # Half-size vs Risk-On, and must not exceed Caution sizing
        return base * 0.5
    if label == "Caution / Chop":
        return base * 0.65
    # Defensive
    return 0.0


def regime_atr_multiplier(regime: Dict) -> Tuple[float, float]:
    """
    Return (hard_stop_mult, trailing_stop_mult) adjusted for regime.

    We keep ATR multiples stable across normal and defensive regimes; letting
    position sizing carry the risk-off load avoids being systematically
    stopped out by noise in choppy markets. In Risk-On we run slightly wider
    stops to ride winners; in Caution/Recovery we keep normal width; only in
    Defensive do we tighten as a profit-lock / panic guard, not on fresh entries.
    """
    label = regime.get("regime", "Caution / Chop")
    if label == "Risk-On":
        return 1.75, 2.25
    if label in ("Caution / Chop", "Recovery Thrust"):
        return 1.50, 2.0
    # Defensive: tighter trailing stop to lock profits; hard stop unchanged
    return 1.50, 1.75


# Config
MAX_WATCHLIST_SIZE = 30
# TIER_BUILDING_MIN imported from signal_rules.py



def _readiness_sizing_multiplier(readiness: float) -> float:
    """Scale position size by readiness conviction (mirrors trading_bot.py v2.5)."""
    if readiness >= 80:
        return 2.0
    if readiness >= 75:
        return 1.0
    if readiness >= 72:
        return 0.5
    return 0.0


def _tier_position_cap(tier: str) -> float:
    """Max position % cap by tier (mirrors trading_bot.py)."""
    if tier == "PRIME":
        return 0.12
    return 0.08


def _entry_gate_reason(s: dict, conf_count: int, hard_count: int) -> str:
    """Short reason why a symbol is or is not entry-eligible."""
    readiness = s.get("readiness_score", 0) or 0
    conf = s.get("confirmations", {})
    above_ema = conf.get("above_ema", False)
    if is_entry_eligible(readiness, conf_count, above_ema, hard_count, confirmations=conf):
        return "eligible"
    if not above_ema:
        return "below_ema"
    if readiness < ENTRY_READINESS_MIN:
        return f"readiness_{readiness:.0f}"
    if conf_count < ENTRY_MIN_CONFIRMATIONS:
        return f"conf_{conf_count}"
    if hard_count < 1:
        return "needs_hard_confirm"
    return "not_eligible"


def _entry_eligible_from_signal(s: dict) -> bool:
    """Canonical entry gate using signal_rules.py (single source of truth)."""
    conf = s.get("confirmations", {})
    return is_entry_eligible(
        readiness=s.get("readiness_score", 0),
        confirmation_count=compute_confirmation_count(conf),
        above_ema=conf.get("above_ema", False),
        hard_confirmations=s.get("hard_confirmations", 0),
        confirmations=conf,
    )


def _compute_target_sizing(
    tier: str,
    readiness: float,
    price: float,
    current_weight_pct: float,
    portfolio_value: float,
    is_add: bool,
    regime: Optional[Dict] = None,
) -> dict:
    """Compute display-only target position size for queued/add candidates.

    Returns dict with target_pct, target_notional, target_shares.
    Values are approximate and may change with live prices / risk rules.
    """
    if portfolio_value <= 0 or price <= 0:
        return {"target_pct": 0.0, "target_notional": 0.0, "target_shares": 0}

    cap = _tier_position_cap(tier)
    multiplier = regime_sizing_multiplier(regime or {}, readiness)
    raw_target_pct = min(cap * multiplier, 0.12)  # global 12% hard ceiling

    if is_add:
        target_pct = max(0.0, raw_target_pct - current_weight_pct / 100.0) * 100.0
    else:
        target_pct = raw_target_pct * 100.0

    target_notional = portfolio_value * target_pct / 100.0
    target_shares = int(round(target_notional / price))

    return {
        "target_pct": round(target_pct, 1),
        "target_notional": round(target_notional, 0),
        "target_shares": target_shares,
    }



def load_signals() -> List[Dict]:
    """Load signals from the trading bot's signal engine output."""
    if not SIGNALS_FILE.exists():
        raise FileNotFoundError(f"Signals file not found: {SIGNALS_FILE}")
    with open(SIGNALS_FILE) as f:
        data = json.load(f)
    return data.get("signals", [])


def load_previous_watchlist() -> List[str]:
    """Load the previous watchlist symbols for change detection."""
    if not WATCHLIST_CHANGES_FILE.exists():
        return []
    try:
        with open(WATCHLIST_CHANGES_FILE) as f:
            data = json.load(f)
        return data.get("new_watchlist", [])
    except Exception as e:
        logger.warning(f"Silent error suppressed: {type(e).__name__}: {e}")
        return []


def load_previous_tiers() -> Dict[str, str]:
    """Load previous tier assignments for change detection."""
    if not WATCHLIST_CHANGES_FILE.exists():
        return {}
    try:
        with open(WATCHLIST_CHANGES_FILE) as f:
            data = json.load(f)
        tiers = {}
        for tier_name, symbols in data.get("tiers", {}).items():
            for s in symbols:
                tiers[s] = tier_name
        return tiers
    except Exception as e:
        logger.warning(f"Silent error suppressed: {type(e).__name__}: {e}")
        return {}


def assign_tier(backend_tier: str, entry_eligible: bool = False) -> str:
    """Re-export from signal_rules.py for local call sites."""
    from signal_rules import assign_tier as _assign_tier
    return _assign_tier(backend_tier, entry_eligible)


def load_tier_history() -> List[Dict]:
    """Load tier change history."""
    if not TIER_HISTORY_FILE.exists():
        return []
    try:
        with open(TIER_HISTORY_FILE) as f:
            return json.load(f)
    except Exception as e:
        logger.warning(f"Silent error suppressed: {type(e).__name__}: {e}")
        return []


def save_tier_history(history: List[Dict]):
    """Save tier change history."""
    try:
        with open(TIER_HISTORY_FILE, "w") as f:
            json.dump(history[-500:], f, indent=2)  # keep last 500 events
    except Exception as e:
        print(f"⚠️ Could not save tier history: {e}")


def detect_tier_changes(
    current_symbols: List[Dict],
    previous_tiers: Dict[str, str],
) -> List[Dict]:
    """Detect tier promotions and demotions."""
    changes = []
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    # Ordering for promotion/demotion detection (higher index = higher tier)
    tier_order = {"TRACKER": 0, "DIP": 1, "SETUP": 2, "CONVICTION": 3, "PRIME": 4}

    for sig in current_symbols:
        symbol = sig["symbol"]
        new_tier = sig.get("tier", "TRACKER")
        old_tier = previous_tiers.get(symbol)

        if old_tier and old_tier != new_tier:
            new_rank = tier_order.get(new_tier, 0)
            old_rank = tier_order.get(old_tier, 0)
            change_type = "promote" if new_rank > old_rank else "demote"
            changes.append({
                "symbol": symbol,
                "change_type": change_type,
                "from_tier": old_tier,
                "to_tier": new_tier,
                "readiness_score": sig.get("readiness_score", 0),
                "composite_score": sig.get("composite_score", 0),
                "reason": sig.get("tier_reason", ""),
                "timestamp": now,
            })

    return changes


def build_watchlist(signals: List[Dict], regime: Optional[Dict] = None) -> Dict:

    """Build the watchlist update payload from ranked signals.
    Always fills to MAX_WATCHLIST_SIZE by backfilling from the universe."""
    from signal_engine import SignalEngine, DEFAULT_UNIVERSE, COMPANY_NAMES
    regime = regime or {}

    # Compute composite Alpaca+FMP tiers for every signal first.
    signals = rank_by_composite(signals)

    # Reserve slots for beaten-down growth dip candidates so the watchlist isn't
    # entirely defensive/quality momentum when the market is choppy. PRIME still
    # gets priority, but we guarantee at least a few DIP names are surfaced.
    DIP_SLOT_MIN = 3
    DIP_SLOT_MAX = 8
    # Composite bonus applied when sorting/re-ranking scored DIP candidates.
    DIP_COMPOSITE_BONUS = 4.0

    def _rank_key(s):
        base = s.get("composite_score", 0)
        if s.get("dip_candidate"):
            base += DIP_COMPOSITE_BONUS
        return (base, s.get("total_score", 0))

    # Pull top dip candidates first, then fill remainder with highest-readiness PRIME/BUILDING names.
    dip_signals = [s for s in signals if s.get("dip_candidate")]
    dip_signals.sort(key=_rank_key, reverse=True)
    dip_picks = dip_signals[:DIP_SLOT_MAX]

    # Exclude dip picks from the main ranking, then take enough non-dip names to fill the watchlist.
    dip_syms = {s["symbol"] for s in dip_picks}
    non_dip = [s for s in signals if s["symbol"] not in dip_syms]
    non_dip.sort(key=_rank_key, reverse=True)

    # Ensure we always show at least DIP_SLOT_MIN dip names if they exist
    guaranteed_dips = dip_picks[:DIP_SLOT_MIN]
    remaining_slots = MAX_WATCHLIST_SIZE - len(guaranteed_dips)
    mixed_dips = [s for s in dip_picks[DIP_SLOT_MIN:] if remaining_slots > 0]
    # Take extra dip picks only if they beat the next non-dip candidate in readiness
    extra_dips = []
    for d in mixed_dips:
        if remaining_slots <= 0:
            break
        cutoff = non_dip[len(non_dip) - remaining_slots]["readiness_score"] if len(non_dip) >= remaining_slots else 0
        if d.get("readiness_score", 0) >= cutoff - 5.0:  # small DIP preference
            extra_dips.append(d)
            remaining_slots -= 1
        else:
            break

    selected_dips = guaranteed_dips + extra_dips
    dip_syms = {s["symbol"] for s in selected_dips}
    non_dip = [s for s in signals if s["symbol"] not in dip_syms]
    non_dip.sort(key=_rank_key, reverse=True)
    non_dip_picks = non_dip[:MAX_WATCHLIST_SIZE - len(selected_dips)]

    # Combine and re-rank: tier order first, then composite score within tier.
    tier_order = {"PRIME": 0, "CONVICTION": 1, "SETUP": 2, "DIP": 3, "TRACKER": 4}
    combined = list(selected_dips) + list(non_dip_picks)
    combined.sort(key=lambda s: (tier_order.get(s.get("tier", "TRACKER"), 99), -s.get("composite_score", 0)))
    top = combined

    # Assign rank after final sort so every watchlist member has a numeric rank.
    for i, s in enumerate(top, start=1):
        s["rank"] = i

    current_symbols = [s["symbol"] for s in top]

    # Load held positions so they stay visible on the watchlist
    held_symbols = set()
    try:
        with open('/opt/stonk-ai/portfolio_data.json') as _pf:
            _portfolio = json.load(_pf)
        held_symbols = {p["symbol"] for p in _portfolio.get("positions", []) if p.get("symbol")}
    except Exception as e:
        logger.warning(f"Portfolio load failed: {type(e).__name__}: {e}")
        pass

    # Always include held positions in the watchlist
    # Build a lookup of all signals for held positions
    _all_signals_lookup = {s["symbol"]: s for s in signals}

    # Load previous watchlist to reuse real signal data for held positions
    _prev_prices = {}
    try:
        # REMOVED inner json import - use module-level json
        with open("/var/www/hedge-fund-website/ai_watchlist_live.json") as _f:
            _prev = json.load(_f)
        _prev_prices = _prev.get("prices", {})
        # Only reuse if previous data has real readiness_score (>0)
        _prev_prices = {k: v for k, v in _prev_prices.items() if v.get("readiness_score", 0) > 0}
    except Exception as e:
        logger.warning(f"Silent error suppressed: {type(e).__name__}: {e}")
        pass
    for symbol in held_symbols:
        if symbol not in current_symbols:
            # Use actual signal data if available, otherwise reuse previous real data
            sig = _all_signals_lookup.get(symbol, {})
            if sig:
                # Copy signal data but mark as held
                held_sig = dict(sig)
                held_sig["tier_reason"] = "Held position — kept visible"
                held_sig["entry_eligible"] = False
                top.append(held_sig)
            elif symbol in _prev_prices:
                # Reuse previous real signal data (prevents 0.0 flapping when signal engine temporarily drops held positions)
                held_sig = dict(_prev_prices[symbol])
                held_sig["tier_reason"] = "Held position — kept visible"
                held_sig["entry_eligible"] = False
                top.append(held_sig)
            else:
                # Last-resort placeholder (no signal data found and no previous data to reuse)
                top.append({
                    "symbol": symbol,
                    "total_score": 0.0,
                    "readiness_score": 0.0,
                    "momentum_score": 0.0,
                    "quality_score": 0.0,
                    "risk_score": 0.0,
                    "regime_score": 0.0,
                    "tier": "MONITOR",
                    "entry_eligible": False,
                    "confirmation_count": 0,
                    "tier_reason": "Held position — kept visible",
                    "rank": 0,
                    "price": 0.0,
                    "atr14": 0.0,
                    "rsi14": 50.0,
                    "momentum_20d": 0.0,
                    "momentum_50d": 0.0,
                    "volatility_20d": 0.0,
                    "avg_volume": 0,
                    "spy_corr_20d": 0.0,
                    "ai_score": None,
                    "sector": SignalEngine._sector(symbol),
                    "company": COMPANY_NAMES.get(symbol, symbol),
                    "confirmations": {},
                })
            current_symbols.append(symbol)

    # ── Validation: held positions must survive ──
    try:
        with open('/opt/stonk-ai/portfolio_data.json') as _pf:
            _portfolio_check = json.load(_pf)
        _held_check = {p["symbol"] for p in _portfolio_check.get("positions", []) if p.get("symbol")}
        _watchlist_syms = {s["symbol"] for s in top}
        _missing = _held_check - _watchlist_syms
        if _missing:
            logger.error(f"HELD_POSITION_MISSING: {_missing} — portfolio has them but watchlist dropped them")
    except Exception as e:
        logger.warning(f"Held position validation failed: {type(e).__name__}: {e}")
        pass

    # Backfill to ensure exactly MAX_WATCHLIST_SIZE names
    signal_symbols = set(current_symbols)
    backfill_syms = []
    for symbol in DEFAULT_UNIVERSE:
        if len(backfill_syms) >= MAX_WATCHLIST_SIZE - len(top):
            break
        if symbol in signal_symbols or symbol in held_symbols:
            continue
        backfill_syms.append(symbol)

    # Batch fetch real prices for backfill stocks via Alpaca data hub
    backfill_prices = {}
    if backfill_syms:
        try:
            _hub = get_data_hub()
            backfill_prices = _hub.get_latest_prices(backfill_syms)
        except Exception as _e:
            print(f"Warning: could not fetch backfill prices: {_e}")

    for symbol in backfill_syms:
        _price = backfill_prices.get(symbol, 0.0)
        # Add a placeholder signal so the watchlist stays at 15 names
        top.append({
            "symbol": symbol,
            "total_score": 0.0,
            "readiness_score": 0.0,
            "momentum_score": 0.0,
            "quality_score": 0.0,
            "risk_score": 0.0,
            "regime_score": 0.0,
            "tier": "TRACKING",
            "entry_eligible": False,
            "confirmation_count": 0,
            "tier_reason": "Universe tracking",
            "rank": 0,
            "price": _price,
            "atr14": 0.0,
            "rsi14": 50.0,
            "momentum_20d": 0.0,
            "momentum_50d": 0.0,
            "volatility_20d": 0.0,
            "avg_volume": 0,
            "spy_corr_20d": 0.0,
            "ai_score": None,
            "sector": SignalEngine._sector(symbol),
            "company": COMPANY_NAMES.get(symbol, symbol),
            "confirmations": {},
        })
        current_symbols.append(symbol)

    # ── Fetch extended hours data (pre-market + after-hours) ──
    ext_hours_data = {}
    try:
        _hub_ext = get_data_hub()
        ext_hours_data = _hub_ext.get_extended_hours_bars(current_symbols)
        print(f"Extended hours data for {len(ext_hours_data)} symbols")
    except Exception as _e:
        print(f"Warning: could not fetch extended hours data: {_e}")

    # ── Fetch live snapshot data for intraday range/high/low/volume ──
    snap_data = {}
    try:
        _hub_snap = get_data_hub()
        snap_data = _hub_snap.get_snapshots(current_symbols)
        print(f"Snapshot data for {len(snap_data)} symbols")
    except Exception as _e:
        print(f"Warning: could not fetch snapshot data: {_e}")

    previous = load_previous_watchlist()
    previous_tiers = load_previous_tiers()
    added = [s for s in current_symbols if s not in previous]
    removed = [s for s in previous if s not in current_symbols]
    kept = [s for s in current_symbols if s in previous]

    # User-friendly display tier labels. Action-based:
    # PRIME = top conviction, CONVICTION = strong composite, SETUP = promising,
    # DIP = beaten-down growth with intact fundamentals, TRACKER = below threshold
    DISPLAY_TIER = {
        "PRIME": "PRIME",
        "CONVICTION": "CONVICTION",
        "SETUP": "SETUP",
        "DIP": "DIP",
        "TRACKER": "TRACKER",
    }

    # Build tiers from composite tier engine output
    tiers = {"PRIME": [], "CONVICTION": [], "SETUP": [], "DIP": [], "TRACKER": []}
    for s in top:
        tier = s.get("tier", "TRACKER")
        tiers[tier].append(s["symbol"])

    # Detect tier changes
    tier_changes = detect_tier_changes(top, previous_tiers)

    # Save tier history
    tier_history = load_tier_history()
    tier_history.extend(tier_changes)
    save_tier_history(tier_history)

    # Build live watchlist price data in the format the website expects
    prices = {}
    for s in top:
        symbol = s["symbol"]
        readiness = s.get("readiness_score", 0)
        total_score = s.get("total_score", 0)
        is_scored = total_score > 0 or readiness > 0
        tier = assign_tier(s.get("tier", "MONITOR"), s.get("entry_eligible", False)) if is_scored else "TRACKING"
        # Promote beaten-down growth candidates to a separate DIP tier
        if is_scored and s.get("dip_candidate"):
            tier = "DIP"
        # Use snapshot price (last trade, includes after-hours) over signal price (daily close)
        _snap = snap_data.get(symbol, {})
        price = _snap.get("price") or s.get("price", 0)
        # Fall back to prev_close when no live price (market closed)
        if not price or price == 0:
            price = s.get("prev_close", 0) or 0
        change_pct = round(s.get("momentum_20d", 0) * 100, 2)
        change_amount = round(price * change_pct / 100, 2) if price else 0
        rsi = s.get("rsi14", 50)
        # Map readiness to ai_score for website compatibility
        ai_score = int(min(100, max(30, readiness))) if is_scored else 40
        sentiment = 50
        sentiment_label = "Neutral"
        volume = s.get("avg_volume", 0)
        avg_volume = volume

        # Conservative/aggressive targets for website compatibility
        conservative_target = round(price * 1.08, 2) if price else 0
        aggressive_target = round(price * 1.12, 2) if price else 0
        stop_loss = round(price * 0.90, 2) if price else 0
        profit_25 = round(price * 1.25, 2) if price else 0
        profit_50 = round(price * 1.50, 2) if price else 0

        # Compute action-based tier using composite tier engine result.
        entry_eligible = s.get("entry_eligible", _entry_eligible_from_signal(s))
        conf_count = compute_confirmation_count(s.get("confirmations", {}))
        hard_count = hard_confirmation_count(s.get("confirmations", {}))
        entry_gate_reason = _entry_gate_reason(s, conf_count, hard_count)
        tier = s.get("tier", "TRACKER")
        tier_reason = s.get("tier_reason", f"Composite {s.get('composite_score', 0):.1f}")
        composite = s.get("composite_score", 0)
        # Build council note from composite tier
        if not is_scored:
            council_note = "Universe tracking"
        elif tier == "PRIME":
            council_note = f"PRIME | Composite {composite:.1f} | {conf_count}/15 conf | top-conviction across technicals + fundamentals"
        elif tier == "CONVICTION":
            council_note = f"CONVICTION | Composite {composite:.1f} | {conf_count}/15 conf | strong setup, high confidence"
        elif tier == "SETUP":
            council_note = f"SETUP | Composite {composite:.1f} | {conf_count}/15 conf | promising, awaiting trigger"
        elif tier == "DIP":
            council_note = f"DIP | Composite {composite:.1f} | {conf_count}/15 conf | quality pullback — size smaller"
        else:
            council_note = f"TRACKER | Composite {composite:.1f} | {conf_count}/15 conf | below setup threshold"

        targets = {
            "target": symbol,
            "signal": tier,
            "score": round(readiness, 1),
            "confidence": 0,
            "conservative_target": conservative_target,
            "aggressive_target": aggressive_target,
            "stop_loss": stop_loss,
            "position_size": None,
            "profit_25": profit_25,
            "profit_50": profit_50,
            "rationale": tier_reason,
            "entry_eligible": entry_eligible,
            "confirmations": conf_count,
            "council_note": council_note,
            "symbol": symbol,
            "display_tier": tier,
            "expected_display_tier": expected_display_tier_for_signal(s),
        }

        snap = snap_data.get(symbol, {})
        daily_vwap = s.get("daily_vwap") or snap.get("daily_vwap")
        daily_high = snap.get("daily_high") or s.get("daily_high")
        daily_low = snap.get("daily_low") or s.get("daily_low")
        prev_close = s.get("prev_close") or snap.get("prev_close")
        if snap.get("daily_volume"):
            volume = snap["daily_volume"]
            avg_volume = s.get("avg_volume", 0)
        # If we have prev_close, compute real change from it
        if prev_close and prev_close > 0 and price:
            change_pct = round((price - prev_close) / prev_close * 100, 2)
            change_amount = round(price - prev_close, 2)
        if daily_vwap and daily_vwap > 0 and price:
            # Use real bid/ask spread relative to VWAP instead of synthetic
            vwap_dev = (price - daily_vwap) / daily_vwap
        # Merge extended hours data if signal doesn't already have it
        ext = ext_hours_data.get(symbol, {})
        premarket_change = s.get("premarket_change_pct") if s.get("premarket_change_pct") is not None else ext.get("premarket_change_pct")
        premarket_vol = s.get("premarket_volume") if s.get("premarket_volume") is not None else ext.get("premarket_volume")
        afterhours_change = s.get("afterhours_change_pct") if s.get("afterhours_change_pct") is not None else ext.get("afterhours_change_pct")
        afterhours_vol = s.get("afterhours_volume") if s.get("afterhours_volume") is not None else ext.get("afterhours_volume")

        display_tier_name = TIER_DISPLAY_MAP.get(tier, tier)
        prices[symbol] = {
            "price": price,
            "change_pct": change_pct,
            "change_amount": change_amount,
            "rsi": rsi,
            "bid": round(price * 0.999, 2) if price else 0,
            "ask": round(price * 1.001, 2) if price else 0,
            "volume": volume,
            "avg_volume": avg_volume,
            "ai_score": ai_score,
            "sentiment": sentiment,
            "sentiment_label": sentiment_label,
            "total_score": total_score,
            "readiness_score": readiness,
            "momentum_score": s.get("momentum_score", 0),
            "daily_vwap": daily_vwap,
            "daily_high": daily_high,
            "daily_low": daily_low,
            "prev_close": prev_close,
            "intraday_vwap": s.get("intraday_vwap"),
            "intraday_vol_ratio": s.get("intraday_vol_ratio"),
            "momentum_5m_up": s.get("momentum_5m_up", False),
            "volume_5m_surge": s.get("volume_5m_surge", False),
            "price_above_5m_vwap": s.get("price_above_5m_vwap", False),
            "intraday_5m_return": s.get("intraday_5m_return"),
            "intraday_5m_vwap": s.get("intraday_5m_vwap"),
            "options_implied_vol": s.get("options_implied_vol"),
            "options_volume": s.get("options_volume"),
            "options_call_put_ratio": s.get("options_call_put_ratio"),
            "options_unusual_volume": s.get("options_unusual_volume", False),
            "near_term_bullish_flow": s.get("near_term_bullish_flow", False),
            "options_flow_score": s.get("options_flow_score", 50.0),
            "bid_ask_spread_pct": s.get("bid_ask_spread_pct"),
            "wide_spread": s.get("wide_spread", False),
            "spread_ok": s.get("spread_ok", True),
            "bid_ask_imbalance": s.get("bid_ask_imbalance"),
            "bid_ask_bullish": s.get("bid_ask_bullish", False),
            "has_upcoming_dividend": s.get("has_upcoming_dividend", False),
            "has_upcoming_split": s.get("has_upcoming_split", False),
            "has_upcoming_merger": s.get("has_upcoming_merger", False),
            "has_upcoming_spinoff": s.get("has_upcoming_spinoff", False),
            "corporate_action_risk": s.get("corporate_action_risk", False),
            "no_corporate_action_risk": not s.get("corporate_action_risk", False),
            "momentum_20d": s.get("momentum_20d"),
            "momentum_50d": s.get("momentum_50d"),
            "regime_score": s.get("regime_score"),
            "volatility_20d": s.get("volatility_20d"),
            "strategy_type": s.get("strategy_type", "momentum"),
            "atr14": s.get("atr14"),
            "spy_corr_20d": s.get("spy_corr_20d"),
                        "quality_score": s.get("quality_score", 0),
            "risk_score": s.get("risk_score", 0),
            "regime_score": s.get("regime_score", 0),
            "smart_money_score": s.get("smart_money_score"),
            "smart_money_tags": s.get("smart_money_tags", []),
            "smart_money_breakdown": s.get("smart_money_breakdown", {}),
            "composite_score": s.get("composite_score"),
            "technical_score": s.get("technical_score"),
            "fundamental_score": s.get("fundamental_score"),
            "flow_score": s.get("flow_score"),
            "risk_score": s.get("risk_score"),
            "sector": s.get("sector", "Other"),
            "company": s.get("company", COMPANY_NAMES.get(symbol, symbol)),
            "is_scored_signal": is_scored,
            "signal_tier": tier,
            "signal": tier,
            "display_tier": display_tier_name,
            "backend_tier": s.get("tier") or "MONITOR",
            "hard_confirmation_count": hard_count,
            "entry_gate_reason": entry_gate_reason,
            "entry_eligible": entry_eligible,
            "confirmation_count": conf_count,
            "confirmations": s.get("confirmations", {}),
            "factor_breakdown": s.get("factor_breakdown", {}),
            "tier_reason": tier_reason,
            "targets": targets,
            "premarket_change_pct": premarket_change,
            "premarket_volume": premarket_vol,
            "afterhours_change_pct": afterhours_change,
            "afterhours_volume": afterhours_vol,
        }

    # Ensure display_tier / backend_tier are set on all price dicts (frontend fallback)
    for symbol, pdata in prices.items():
        if "display_tier" not in pdata:
            pdata["display_tier"] = pdata.get("signal_tier", "TRACKING")
        if "backend_tier" not in pdata or pdata["backend_tier"] is None:
            pdata["backend_tier"] = assign_tier(pdata.get("signal_tier"), pdata.get("entry_eligible", False))

    # Compute buy candidates: mirrors the bot's first-order entry gate
    # Load current portfolio positions and weights
    portfolio_positions = {}
    portfolio_value = 0.0
    portfolio = {}
    try:
        portfolio = json.loads(Path("/var/www/hedge-fund-website/portfolio_data.json").read_text())
        # Prefer total account value (cash + equity), then fall back to legacy fields
        portfolio_value = float(
            portfolio.get("account", {}).get("portfolio_value")
            or portfolio.get("total_value")
            or portfolio.get("portfolio_value")
            or 0
        )
        positions = portfolio.get("positions", [])
        # If no explicit total, sum market values
        if not portfolio_value:
            portfolio_value = sum(float(p.get("market_value", 0) or 0) for p in positions)
        for p in positions:
            sym = p.get("symbol")
            if not sym:
                continue
            mv = float(p.get("market_value", 0) or 0)
            portfolio_positions[sym] = {"market_value": mv, "weight": (mv / portfolio_value * 100) if portfolio_value else 0}
    except Exception as e:
        logger.warning(f"Silent error suppressed: {type(e).__name__}: {e}")
        pass
    # Target weight threshold: under this, a held eligible position is an "add" candidate
    ADD_WEIGHT_THRESHOLD = 6.0  # percent of portfolio

    # High-beta basket guard for Next Buys display
    high_beta_symbols = load_high_beta_symbols()
    if portfolio_value > 0:
        high_beta_mv = sum(p.get("market_value", 0) for p in portfolio.get("positions", []) if p.get("symbol") in high_beta_symbols)
        high_beta_pct = high_beta_mv / portfolio_value
    else:
        high_beta_pct = 0.0

    # Sector exposures for diversification status
    sector_exposures = {}
    if portfolio:
        for p in portfolio.get("positions", []):
            sector = _symbol_sector(p.get("symbol"))
            sector_exposures[sector] = sector_exposures.get(sector, 0.0) + p.get("market_value", 0)

    # Precompute over-cap flag so held high-beta positions can surface it too
    high_beta_over_cap = high_beta_pct > MAX_HIGH_BETA_DEPLOYED_PCT

    buy_candidates = []
    regime = load_market_regime()
    for symbol, pdata in prices.items():
        tier = pdata.get("signal_tier", "TRACKING")
        entry_eligible = pdata.get("entry_eligible", False)
        price = pdata.get("price", 0)
        readiness = pdata.get("readiness_score", 0)
        held_info = portfolio_positions.get(symbol)
        is_high_beta = symbol in high_beta_symbols

        if held_info:
            # Held positions should never render as TRACKER in the UI,
            # even if the current composite score has cooled. They are real positions
            # and must stay visible at least at SETUP tier.
            if tier == "TRACKER":
                tier = "SETUP"
                pdata["signal_tier"] = tier
                pdata["signal"] = tier
                pdata["display_tier"] = TIER_DISPLAY_MAP.get(tier, tier)
            if entry_eligible and held_info.get("weight", 0) < ADD_WEIGHT_THRESHOLD:
                # Held adds still subject to regime gate
                gate_status, gate_reason = regime_buy_gate(regime, tier, readiness)
                if gate_status in ("queued", "add"):
                    status = "add"
                    reason = f"Held, underweight ({held_info['weight']:.1f}%) and still eligible — {gate_reason}"
                else:
                    status = "hold"
                    reason = f"Held, underweight but {gate_reason}"
            elif is_high_beta and high_beta_over_cap:
                status = "hold"
                reason = f"Held at {held_info['weight']:.1f}% — high-beta basket over cap ({high_beta_pct:.1%})"
            else:
                status = "hold"
                reason = f"Held at {held_info['weight']:.1f}% — no add planned"
        elif is_high_beta and high_beta_pct >= MAX_HIGH_BETA_DEPLOYED_PCT:
            # Opportunistic headroom: exceptional PRIME candidates may queue up to the higher cap
            if tier == "PRIME" and readiness >= TIER_STRONG_NOW_MIN and high_beta_pct <= OPPORTUNISTIC_HIGH_BETA_CAP:
                status = "queued"
                reason = f"Queued (opportunistic high-beta, basket {high_beta_pct:.1%})"
            elif tier in ("CONVICTION", "SETUP"):
                status = "queued"
                reason = f"Queued ({tier}-tier growth name)"
            else:
                status = "high_beta_blocked"
                reason = f"High-beta basket at {high_beta_pct:.1%} (cap {MAX_HIGH_BETA_DEPLOYED_PCT:.1%})"
        elif not entry_eligible:
            status = "not_ready"
            reason = f"Readiness {readiness:.1f} / {pdata.get('confirmation_count', 0)} confirmations"
        elif tier not in ("PRIME", "CONVICTION", "SETUP", "DIP"):
            status = "tier_too_low"
            reason = f"Tier {tier} below entry gate"
        else:
            gate_status, gate_reason = regime_buy_gate(regime, tier, readiness)
            if gate_status == "blocked":
                status = "regime_blocked"
                reason = gate_reason
            elif not price or price <= 0:
                status = "no_price"
                reason = "No live price"
            else:
                status = "queued"
                reason = gate_reason
        target_sizing = {}
        plan_price = None
        hard_stop = None
        trailing_stop = None
        if status in ("queued", "add") and portfolio_value > 0 and price > 0:
            target_sizing = _compute_target_sizing(
                tier=tier,
                readiness=readiness,
                price=price,
                current_weight_pct=held_info.get("weight", 0) if held_info else 0,
                portfolio_value=portfolio_value,
                is_add=(status == "add"),
                regime=regime,
            )
            # ATR-based trading plan for Orders tab (mirrors risk_engine.py stop logic)
            atr14 = pdata.get("atr14") or pdata.get("atr_14", 0)
            atr_pct = (atr14 / price) if atr14 and price > 0 else 0.0
            plan_price = round(price, 2)
            hard_mult, trail_mult = regime_atr_multiplier(regime)
            raw_hard_pct = max(min(atr_pct * hard_mult, 0.08), 0.03)
            raw_trail_pct = max(min(atr_pct * trail_mult, 0.10), 0.03)
            hard_stop = round(price * (1 - raw_hard_pct), 2)
            # In Defensive, only apply a tighter trailing stop once a position
            # is in profit (+1R or better). Otherwise leave the normal trailing
            # stop in place so a gap-down crash-override doesn't liquidate an
            # underwater entry at the worst print.
            if label == "Defensive" and held_info:
                entry_price = held_info.get("avg_entry_price")
                if entry_price and entry_price > 0:
                    r_pct = (entry_price - hard_stop) / entry_price if entry_price != hard_stop else raw_hard_pct
                    unrealized_r = ((price - entry_price) / entry_price) / max(r_pct, 1e-6)
                    if unrealized_r >= 1.0:
                        raw_trail_pct = max(min(atr_pct * trail_mult, 0.10), 0.03)
                    else:
                        raw_trail_pct = max(min(atr_pct * 2.0, 0.10), 0.03)
                else:
                    raw_trail_pct = max(min(atr_pct * 2.0, 0.10), 0.03)
            trailing_stop = round(price * (1 - raw_trail_pct), 2)

        buy_candidates.append({
            "symbol": symbol,
            "display_tier": TIER_DISPLAY_MAP.get(tier, tier),
            "tier": tier,
            "status": status,
            "reason": reason,
            "readiness_score": readiness,
            "confirmation_count": pdata.get("confirmation_count", 0),
            "entry_eligible": entry_eligible,
            "weight_pct": held_info.get("weight", 0) if held_info else 0,
            "target_pct": target_sizing.get("target_pct", 0.0),
            "target_notional": target_sizing.get("target_notional", 0.0),
            "target_shares": target_sizing.get("target_shares", 0),
            "plan_price": plan_price,
            "hard_stop": hard_stop,
            "trailing_stop": trailing_stop,
        })

    # Unify buy_status/reason into each symbol's price dict so consumers don't need to cross-reference buy_candidates
    candidate_status_by_symbol = {c["symbol"]: c for c in buy_candidates}
    for symbol, pdata in prices.items():
        cdata = candidate_status_by_symbol.get(symbol, {})
        pdata["buy_status"] = cdata.get("status")
        pdata["buy_status_reason"] = cdata.get("reason")
        pdata["target_pct"] = cdata.get("target_pct", 0.0)
        pdata["target_notional"] = cdata.get("target_notional", 0.0)
        pdata["target_shares"] = cdata.get("target_shares", 0)
        pdata["plan_price"] = cdata.get("plan_price")
        pdata["hard_stop"] = cdata.get("hard_stop")
        pdata["trailing_stop"] = cdata.get("trailing_stop")
        # Preserve the rank assigned earlier in top; fallback to 0 if missing.
        if pdata.get("rank") is None or pdata.get("rank", 0) == 0:
            pdata["rank"] = next((s.get("rank", 0) for s in top if s["symbol"] == symbol), 0)

    update_log = {
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "source": "signals.json",
        "regime": regime.get("regime", "Caution / Chop"),
        "regime_score": regime.get("regime_score"),
        "exposure_target": regime.get("exposure_target"),
        "added": [{"symbol": a, "reason": "Top readiness score"} for a in added],
        "removed": [{"symbol": r, "reason": "Fell out of top readiness"} for r in removed],
        "new_watchlist": current_symbols,
        "kept": kept,
        "tiers": tiers,
        "tier_changes": tier_changes,
        "buy_candidates": buy_candidates,
        "summary": {
            "total": len(current_symbols),
            "prime_count": len(tiers.get("PRIME", [])),
            "conviction_count": len(tiers.get("CONVICTION", [])),
            "setup_count": len(tiers.get("SETUP", [])),
            "dip_count": len(tiers.get("DIP", [])),
            "added_count": len(added),
            "removed_count": len(removed),
            "tier_changes_count": len(tier_changes),
            "queued_count": sum(1 for c in buy_candidates if c["status"] == "queued"),
            "held_count": sum(1 for c in buy_candidates if c["status"] == "held"),
            "regime_blocked_count": sum(1 for c in buy_candidates if c["status"] == "regime_blocked"),
        },
    }

    live_data = {
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "prices": prices,
        "buy_candidates": buy_candidates,
        "signals_source": str(SIGNALS_FILE),
        "regime": regime,
    }

    return {
        "watchlist_changes": update_log,
        "live_watchlist": live_data,
    }


def write_outputs(payload: Dict, dry_run: bool = False):
    """Write watchlist files for the website (or skip writes if dry_run)."""
    WATCHLIST_CHANGES_FILE.parent.mkdir(parents=True, exist_ok=True)
    LIVE_WATCHLIST_FILE.parent.mkdir(parents=True, exist_ok=True)

    live_data = payload["live_watchlist"]
    prices = live_data.get("prices", {})
    if len(prices) > MAX_WATCHLIST_SIZE:
        logger.warning(f"Watchlist has {len(prices)} symbols; truncating to {MAX_WATCHLIST_SIZE}")
        # Protect held positions from being dropped
        held_symbols = set()
        try:
            with open('/opt/stonk-ai/portfolio_data.json') as _pf:
                _portfolio = json.load(_pf)
            held_symbols = {p["symbol"] for p in _portfolio.get("positions", []) if p.get("symbol")}
        except Exception as e:
            logger.warning(f"Silent error suppressed: {type(e).__name__}: {e}")
            pass
        # Always keep held symbols; fill remaining slots by ai_score
        non_held = [s for s in prices.keys() if s not in held_symbols]
        non_held.sort(key=lambda s: prices[s].get("ai_score", 0), reverse=True)
        remaining_slots = max(0, MAX_WATCHLIST_SIZE - len(held_symbols))
        kept = list(held_symbols) + non_held[:remaining_slots]
        live_data["prices"] = {s: prices[s] for s in kept}
        # Also truncate buy_candidates to symbols in kept prices if present
        if "buy_candidates" in live_data:
            live_data["buy_candidates"] = [c for c in live_data["buy_candidates"] if c.get("symbol") in live_data["prices"]]

    if dry_run:
        print(f"[DRY RUN] Would write {WATCHLIST_CHANGES_FILE}")
    else:
        with open(WATCHLIST_CHANGES_FILE, "w") as f:
            json.dump(payload["watchlist_changes"], f, indent=2)

    # Also write canonical watchlist array for consumers expecting \"watchlist\" key
    watchlist_prices = list(live_data["prices"].values())
    for sym, item in zip(live_data["prices"].keys(), watchlist_prices):
        item["symbol"] = sym
    live_data["watchlist"] = watchlist_prices
    with open(LIVE_WATCHLIST_FILE, "w") as f:
        json.dump(live_data, f, indent=2)

    # Atomic write to /opt/stonk-ai/ so downstream consumers (monitor, heartbeat) stay in sync
    # Also write the legacy dm_paper/sleeve_watchlist.json shape used by the homepage cards.
    OPT_WATCHLIST_FILE = Path("/opt/stonk-ai/ai_watchlist_live.json")
    SLEEVE_WATCHLIST_FILE = Path("/opt/stonk-ai/dm_paper/sleeve_watchlist.json")
    SLEEVE_WATCHLIST_WEB_FILE = Path("/var/www/hedge-fund-website/dm_paper/sleeve_watchlist.json")
    legacy_watchlist = {
        "date": live_data.get("timestamp", datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'))[:10],
        "watchlist": watchlist_prices,
        "live_updated_at": live_data.get("timestamp", datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')),
        "session_label": "Live",
    }
    if dry_run:
        print(f"[DRY RUN] Would write {LIVE_WATCHLIST_FILE} and {OPT_WATCHLIST_FILE}")
    else:
        try:
            atomic_write_json(OPT_WATCHLIST_FILE, live_data, owner="stonkai")
            atomic_write_json(SLEEVE_WATCHLIST_FILE, legacy_watchlist, owner="stonkai")
            atomic_write_json(SLEEVE_WATCHLIST_WEB_FILE, legacy_watchlist, owner="stonkai")
        except Exception as e:
            print(f"⚠️ Failed to write opt/sleeve watchlist files: {e}")


def update_watchlist(dry_run: bool = False):
    print(f"\n🔄 Watchlist Sync — {datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')}")
    signals = load_signals()
    if not signals:
        print("⚠️ No signals found. Skipping watchlist update.")
        return

    regime = load_market_regime()
    if regime:
        print(f"🌦️ Market regime: {regime.get('regime')} (score {regime.get('regime_score')}, exposure {regime.get('exposure_target', 0):.0%})")
    else:
        print("🌦️ Market regime: unavailable (defaulting to cautious)")

    payload = build_watchlist(signals, regime=regime)
    write_outputs(payload, dry_run=dry_run)

    wc = payload["watchlist_changes"]
    tiers = wc["tiers"]
    print(f"📊 Watchlist: {wc['summary']['total']} symbols")
    print(f"  🚀 PRIME ({len(tiers.get('PRIME', []))}): {', '.join(tiers.get('PRIME', [])) if tiers.get('PRIME') else 'None'}")
    print(f"  🎯 CONVICTION ({len(tiers.get('CONVICTION', []))}): {', '.join(tiers.get('CONVICTION', [])) if tiers.get('CONVICTION') else 'None'}")
    print(f"  🔧 SETUP ({len(tiers.get('SETUP', []))}): {', '.join(tiers.get('SETUP', [])) if tiers.get('SETUP') else 'None'}")
    print(f"  💧 DIP ({len(tiers.get('DIP', []))}): {', '.join(tiers.get('DIP', [])) if tiers.get('DIP') else 'None'}")
    print(f"  🔥 BUILDING ({len(tiers.get('BUILDING', []))}): {', '.join(tiers.get('BUILDING', [])) if tiers.get('BUILDING') else 'None'}")
    print(f"  🔍 TRACKING ({len(tiers.get('TRACKING', []))}): {', '.join(tiers.get('TRACKING', [])) if tiers.get('TRACKING') else 'None'}")
    print(f"  🔍 TRACKER ({len(tiers.get('TRACKER', []))}): {', '.join(tiers.get('TRACKER', [])) if tiers.get('TRACKER') else 'None'}")
    print(f"  ⏸️ Regime-blocked: {wc['summary'].get('regime_blocked_count', 0)}")
    if wc["added"]:
        print(f"  ➖ Removed: {', '.join(r['symbol'] for r in wc['removed'])}")
    if wc.get("tier_changes"):
        for tc in wc["tier_changes"]:
            print(f"  {'⬆️' if tc['change_type'] == 'promote' else '⬇️'} {tc['symbol']}: {tc['from_tier']} → {tc['to_tier']} ({tc['reason']})")
    if dry_run:
        print(f"[DRY RUN] Skipped writing to {WATCHLIST_CHANGES_FILE} and {LIVE_WATCHLIST_FILE}\n")
    else:
        print(f"💾 Written to {WATCHLIST_CHANGES_FILE} and {LIVE_WATCHLIST_FILE}\n")


def _record_heartbeat():
    try:
        subprocess.run(
            ["/usr/bin/python3", "/opt/stonk-ai/heartbeat_tracker.py", "dynamic_watchlist_manager"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as e:
        logger.warning(f"Silent error suppressed: {type(e).__name__}: {e}")
        pass


def _parse_args():
    parser = argparse.ArgumentParser(description="Dynamic Watchlist Manager")
    parser.add_argument("--dry-run", action="store_true", help="Run without writing files")
    return parser.parse_args()


if __name__ == "__main__":
    args = _parse_args()
    update_watchlist(dry_run=args.dry_run)
    _record_heartbeat()