"""
tier_engine.py — Composite tiering that fuses Alpaca technical/live data with FMP fundamentals.

Replaces the old readiness-only tier mapping with a multi-pillar score:
  - technical_pillar   (Alpaca): momentum, RSI, relative strength, price/vwap alignment
  - fundamental_pillar (FMP)   : smart_money_score from earnings / quality / FCF
  - flow_pillar        (Alpaca): options flow, volume surge, bid/ask bullishness
  - risk_pillar                : volatility, spread, ATR, corporate-action risk

Composite score = weighted blend of the four pillars.
Tiers are assigned from the composite score plus a special DIP rule.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


# Tunable weights (sum to 1.0)
TECHNICAL_WEIGHT = 0.40
FUNDAMENTAL_WEIGHT = 0.35
FLOW_WEIGHT = 0.15
RISK_WEIGHT = 0.10

# Tier thresholds (composite score 0-100). Calibrated for partial FMP cache:
# many symbols still carry neutral smart_money_score=50, so top names land ~66-71.
TIER_PRIME_MIN = 70.0
TIER_CONVICTION_MIN = 65.0
TIER_SETUP_MIN = 60.0
TIER_DIP_MIN = 55.0

# Minimum fundamental quality to be a DIP so we don't buy junk dips
DIP_MIN_SMART_MONEY = 55.0

# Entry gate constants (kept in sync with dynamic_watchlist_manager / readiness_score)
ENTRY_READINESS_MIN = 70.0
ENTRY_MIN_CONFIRMATIONS = 2
ENTRY_MIN_HARD_CONFIRMATIONS = 1


@dataclass(frozen=True)
class TierResult:
    composite_score: float
    technical_score: float
    fundamental_score: float
    flow_score: float
    risk_score: float
    tier: str
    display_tier: str
    tier_reason: str
    entry_eligible: bool
    entry_reason: str
    is_dip: bool


def _clamp(value: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, value))


def _technical_pillar(s: Dict[str, Any]) -> float:
    """Alpaca technical/live pillar: momentum + price alignment + relative strength."""
    # Use already-normalized sub-scores where available
    momentum = s.get("momentum_score", 0) or 0.0
    readiness = s.get("readiness_score", 0) or 0.0
    regime = s.get("regime_score", 0) or 50.0
    rsi = s.get("rsi14", 50.0) or 50.0

    # RSI: best when 50-70; penalize <30 or >80
    rsi_score = 100.0 - abs(rsi - 60.0) * 2.5
    rsi_score = _clamp(rsi_score)

    # VWAP / EMA alignment
    above_ema = 1.0 if s.get("above_ema20") else 0.0
    above_5m_vwap = 1.0 if s.get("price_above_5m_vwap") else 0.0
    intraday_5m = s.get("intraday_5m_return", 0) or 0.0
    # normalize 5m return to 0-100 roughly
    intraday_score = _clamp(50.0 + intraday_5m * 500.0)

    # Sector strength
    sector_strong = 1.0 if s.get("sector_strong") else 0.0
    sector_20d = s.get("sector_20d_roc", 0) or 0.0
    sector_score = _clamp(50.0 + (sector_20d * 500.0) + sector_strong * 10.0)

    blend = (
        0.25 * momentum
        + 0.25 * readiness
        + 0.10 * rsi_score
        + 0.10 * regime
        + 0.10 * (above_ema * 100.0)
        + 0.10 * intraday_score
        + 0.10 * sector_score
    )
    return _clamp(blend)


def _fundamental_pillar(s: Dict[str, Any]) -> float:
    """FMP fundamentals pillar: reuse smart_money_score directly."""
    score = s.get("smart_money_score", 50.0) or 50.0
    return _clamp(score)


def _flow_pillar(s: Dict[str, Any]) -> float:
    """Alpaca flow/sentiment pillar: options, volume, bid/ask."""
    options_flow = s.get("options_flow_score", 0) or 0.0
    unusual_vol = s.get("options_unusual_volume", 0) or 0.0
    call_put = s.get("options_call_put_ratio", 1.0) or 1.0
    volume_surge = s.get("volume_ratio", 1.0) or 1.0
    volume_5m_surge = s.get("volume_5m_surge", 1.0) or 1.0
    bid_ask_bullish = 1.0 if s.get("bid_ask_bullish") else 0.0
    near_term_flow = 1.0 if s.get("near_term_bullish_flow") else 0.0

    # call/put bullishness: 1.0 neutral, >1 calls, <1 puts
    cp_score = _clamp(50.0 + (call_put - 1.0) * 50.0)

    # volume surge: mild bonus, extreme penalty
    vol_score = _clamp(50.0 + (max(volume_surge, volume_5m_surge) - 1.0) * 25.0)

    blend = (
        0.30 * options_flow
        + 0.20 * (unusual_vol * 100.0)
        + 0.20 * cp_score
        + 0.15 * vol_score
        + 0.10 * (bid_ask_bullish * 100.0)
        + 0.05 * (near_term_flow * 100.0)
    )
    return _clamp(blend)


def _risk_pillar(s: Dict[str, Any]) -> float:
    """Risk/execution pillar: lower volatility/spread = higher score."""
    vol = s.get("volatility_20d", 0.25) or 0.25
    spread_pct = s.get("bid_ask_spread_pct", 0.005) or 0.005
    atr14 = s.get("atr14", 0) or 0
    price = s.get("price", 0) or 0
    wide_spread = 1.0 if s.get("wide_spread") else 0.0
    corp_risk = 1.0 if s.get("corporate_action_risk") else 0.0
    spy_corr = s.get("spy_corr_20d", 0.6) or 0.6

    # Volatility: 10% annualized = 50; lower = better
    vol_score = _clamp(100.0 - (vol / 0.20) * 50.0)

    # Spread: 0.05% = 100, 0.5% = 0
    spread_score = _clamp(100.0 - (spread_pct / 0.005) * 50.0)

    # ATR % of price
    atr_pct = (atr14 / price) if price > 0 else 0.05
    atr_score = _clamp(100.0 - (atr_pct / 0.05) * 50.0)

    # Correlation to SPY: moderate is fine, very high is bad (no edge)
    corr_score = _clamp(100.0 - abs(spy_corr - 0.5) * 100.0)

    # Penalties
    execution_penalty = (wide_spread * 25.0) + (corp_risk * 20.0)

    blend = 0.35 * vol_score + 0.25 * spread_score + 0.20 * atr_score + 0.20 * corr_score - execution_penalty
    return _clamp(blend)


def _entry_eligible(s: Dict[str, Any]) -> tuple[bool, str]:
    readiness = s.get("readiness_score", 0) or 0.0
    conf_count = s.get("confirmation_count", 0) or 0
    hard_count = s.get("confirmations", {}).get("hard_count", 0) if isinstance(s.get("confirmations"), dict) else 0
    spread_ok = bool(s.get("spread_ok"))
    price = s.get("price", 0) or 0.0
    above_ema = bool(s.get("above_ema20"))

    reasons: List[str] = []
    if readiness < ENTRY_READINESS_MIN:
        reasons.append(f"readiness {readiness:.1f}<{ENTRY_READINESS_MIN}")
    if conf_count < ENTRY_MIN_CONFIRMATIONS:
        reasons.append(f"confirmations {conf_count}<{ENTRY_MIN_CONFIRMATIONS}")
    if hard_count < ENTRY_MIN_HARD_CONFIRMATIONS:
        reasons.append(f"hard {hard_count}<{ENTRY_MIN_HARD_CONFIRMATIONS}")
    if not spread_ok:
        reasons.append("spread")
    if not above_ema:
        reasons.append("below_ema20")
    if price <= 0:
        reasons.append("no_price")

    if reasons:
        return False, "; ".join(reasons)
    return True, "entry gate passed"


def compute_tier(s: Dict[str, Any]) -> TierResult:
    """Return the new composite tiering result for a single signal dict."""
    technical = _technical_pillar(s)
    fundamental = _fundamental_pillar(s)
    flow = _flow_pillar(s)
    risk = _risk_pillar(s)

    composite = (
        TECHNICAL_WEIGHT * technical
        + FUNDAMENTAL_WEIGHT * fundamental
        + FLOW_WEIGHT * flow
        + RISK_WEIGHT * risk
    )
    composite = _clamp(composite)

    entry_eligible, entry_reason = _entry_eligible(s)
    is_dip = bool(s.get("dip_candidate"))

    if composite >= TIER_PRIME_MIN:
        tier = "PRIME"
        reason = "Top-quartile composite across technicals, fundamentals, flow, and risk"
    elif composite >= TIER_CONVICTION_MIN:
        tier = "CONVICTION"
        reason = "Strong composite score; high-confidence setup"
    elif composite >= TIER_SETUP_MIN:
        tier = "SETUP"
        reason = "Promising setup; waiting for trigger or momentum confirmation"
    elif is_dip and composite >= TIER_DIP_MIN and fundamental >= DIP_MIN_SMART_MONEY:
        tier = "DIP"
        reason = f"Quality pullback (smart_money {fundamental:.1f}); counter-trend opportunity"
    else:
        tier = "TRACKER"
        reason = "Below setup threshold; tracking for improvement"

    display_map = {
        "PRIME": "PRIME",
        "CONVICTION": "CONVICTION",
        "SETUP": "SETUP",
        "DIP": "DIP",
        "TRACKER": "TRACKER",
    }

    return TierResult(
        composite_score=round(composite, 2),
        technical_score=round(technical, 2),
        fundamental_score=round(fundamental, 2),
        flow_score=round(flow, 2),
        risk_score=round(risk, 2),
        tier=tier,
        display_tier=display_map[tier],
        tier_reason=reason,
        entry_eligible=entry_eligible,
        entry_reason=entry_reason,
        is_dip=is_dip,
    )


def rank_signals(signals: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Annotate each signal with composite tier fields and return sorted by composite score."""
    annotated: List[Dict[str, Any]] = []
    for s in signals:
        tier = compute_tier(s)
        s = dict(s)
        s["composite_score"] = tier.composite_score
        s["technical_score"] = tier.technical_score
        s["fundamental_score"] = tier.fundamental_score
        s["flow_score"] = tier.flow_score
        s["risk_score"] = tier.risk_score
        s["tier"] = tier.tier
        s["display_tier"] = tier.display_tier
        s["tier_reason"] = tier.tier_reason
        s["entry_eligible"] = tier.entry_eligible
        s["entry_reason"] = tier.entry_reason
        annotated.append(s)

    annotated.sort(key=lambda x: x["composite_score"], reverse=True)
    for i, s in enumerate(annotated, start=1):
        s["rank"] = i
    return annotated
