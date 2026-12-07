"""strategy_config.py — Single source of truth for all strategy parameters.

Every module that needs a strategy constant MUST import from here.
Never hardcode strategy values in individual files.

When you change a strategy parameter, change it HERE and only here.
Then run: python3 -c "import strategy_config; strategy_config.validate()"
"""
from typing import Dict, Any, Set, List

# =============================================================================
# Entry Gate
# =============================================================================
# Relaxed 2026-08-13: cash drag was locking the bot out of a constructive tape.
# Allow WATCH-tier entry, lower readiness to 65, require only 3 total confirmations.
# Keep vwap_confirmed as the required positive-edge hard confirmation (the one
# factor with positive live edge in factor attribution). Position caps and stops
# unchanged. Revisit in one week; if cash stays >60%, the issue is signal scoring.
# 2026-09-05: thresholds raised for candidate signal redesign. Lowered from old WATCH=55 to reduce marginal setups.
ENTRY_READINESS_MIN: float = 70.0
ENTRY_MIN_CONFIRMATIONS: int = 2
ENTRY_MIN_HARD_CONFIRMATIONS: int = 1
ENTRY_HARD_CONFIRMATIONS_STRICT: int = 1
ENTRY_HARD_CONFIRMATIONS_STRICT_BELOW: int = 7
ENTRY_ABOVE_EMA_REQUIRED: bool = True
ENTRY_TRADEABLE_TIER: str = "WATCH"

# v3 trend-pullback engine (experimental, do not enable without owner sign-off)
V3_ENABLED: bool = True
V3_MAX_POSITIONS: int = 20  # hard override ceiling; dynamic cap normally stays lower
V3_POSITION_PCT: float = 0.03
V3_HOLD_DAYS: int = 5
V3_SCORE_THRESHOLD: float = 0.5
V3_MELTDOWN_QQQ_5D_MAX: float = -0.08  # skip entries if QQQ 5d return worse than -8%
V3_EARNINGS_BLACKOUT_DAYS: int = 5

# --- Dynamic position-count cap ------------------------------------------------
# Replaces the hard MAX_POSITIONS=20 local constant in trading_bot.
# Cap is min(base ceiling, cash // min_position_size) + tier bonus, discounted
# when PF < 1.0 or QQQ is below 50DMA. Goal: stop expanding when cash is tight
# or performance/market is weak; allow more lines only when conditions support it.
DYN_MAX_POSITIONS_BASE: int = 12
DYN_MAX_POSITIONS_MIN_POSITION_SIZE: float = 3000.0
DYN_MAX_POSITIONS_STRONG_NOW_BONUS: int = 2
DYN_MAX_POSITIONS_FLOOR: int = 10

# =============================================================================
# Entry Persistence Gate (permanent replacement for the 2026-08-13 experiment override)
# =============================================================================
# Relaxed from 2-scan to 1-scan on 2026-08-13 to fix cash drag. Kept as a config
# knob so we can dial it back without another hot patch. Add-ons / pyramiding
# always require 2 scans regardless of this setting, because adding to an
# existing position should demand more confirmation, not less.
ENTRY_PERSISTENCE_SCANS: int = 1              # 1 = first-scan entries allowed, 2 = require 2 consecutive scans
ENTRY_PERSISTENCE_MAX_AGE_MINUTES: int = 15   # previous scan state expires after this
ENTRY_PERSISTENCE_TIER_RELAXATION: bool = True  # allow WATCH tier (per ENTRY_TRADEABLE_TIER), not only STRONG_NOW

# =============================================================================
# Signal Quality / Stale-Data Policy
# =============================================================================
# 2026-08-14: instead of a binary fresh/stale stop, degrade gracefully when the
# data feed hiccups. "strict" = current behavior (skip entries on stale signals).
# "fail_open_recent" = if the last-good signal is recent, allow entry with a size
# penalty and an extra hard-confirmation requirement. All fail-open decisions are
# logged to gate_blocks.jsonl for attribution.
SIGNAL_FRESHNESS_POLICY: str = "fail_open_recent"  # "strict" | "fail_open_recent"
SIGNAL_MAX_STALE_MINUTES: int = 20                 # beyond this, signal is unusable
SIGNAL_FAIL_OPEN_MAX_STALE_MINUTES: int = 30       # within this, degrade gracefully
SIGNAL_FAIL_OPEN_SIZE_MULT: float = 0.5            # halve position size on degraded signal
SIGNAL_FAIL_OPEN_EXTRA_HARD_CONF: int = 1          # require +N extra hard confirmations

# =============================================================================
# Off-Hours / Market-State Behavior
# =============================================================================
# 2026-08-14: stop running the full entry scan when the market is closed. Keep
# exit/stop checks, sync, and data refresh. Prevents entries on stale after-hours
# quotes and removes the confusing "off-hours high-beta check" + entry logic duality.
OFF_HOURS_BEHAVIOR: str = "maintain_only"  # "maintain_only" | "full_strategy"

# =============================================================================
# Hard Confirmation Keys (v3 2026-08-08, updated 2026-08-09)
# Evidence-based: only factors with positive live edge are hard confirmations.
# REMOVED: macd_turning (live edge -15.5pp), intraday_confirmed (-8.9pp)
# REMOVED on 2026-08-09: options_confirmed (live edge -5pp).
# REQUIRED: vwap_confirmed (the strongest live edge).
# volume_confirmed and relvol_confirmed remain positive chips but are no longer
# sufficient on their own for the positive-edge gate.
# =============================================================================
# 2026-09-05 signal redesign: hard keys reduced to the only factors with positive live edge.
# Removed from hard keys: volume_confirmed (-20.7pp), vwap_confirmed (-27.8pp),
# options_confirmed (-37.5pp), relvol_confirmed (+5.5pp but avg pnl negative).
# Entry gate now relies on above_ema + spread_ok + no_corporate_action_risk as hard filters,
# with readiness + momentum_score as the primary score.
HARD_CONFIRMATION_KEYS: Set[str] = {
    "above_ema",
    "spread_ok",
    "no_corporate_action_risk",
}

# Positive-edge gate is disabled in candidate redesign; kept empty for compatibility.
REQUIRED_POSITIVE_HARD_KEYS: Set[str] = set()

# Fallback bundles cleared; not used by candidate score.
REQUIRED_POSITIVE_FALLBACK_BUNDLES: List[Set[str]] = []

# Display-only keys: still computed and shown in UI, but NOT used for entry
DISPLAY_ONLY_CONFIRMATION_KEYS: Set[str] = {
    "macd_turning",
    "intraday_confirmed",
}

# =============================================================================
# Position Caps by Tier
# =============================================================================
TIER_MAX_POSITION_PCT: Dict[str, float] = {
    "STRONG_NOW": 0.12,
    "NOW": 0.08,
    "WATCH": 0.08,
    "MONITOR": 0.08,
}
MAX_SINGLE_POSITION_PCT: float = 0.12
MAX_SECTOR_PCT: float = 0.25

# =============================================================================
# Stop Parameters
# =============================================================================
HARD_STOP_ATR_MULTIPLIER: float = 1.5
HARD_STOP_MIN_PCT: float = 0.05       # v3: widened from 3% to 5% on 2026-08-01
HARD_STOP_MAX_PCT: float = 0.11
TRAILING_STOP_PCT: float = -0.10
TRAILING_STOP_ATR_MULTIPLIER: float = 2.0
TRAILING_STOP_MIN_PCT: float = 0.05   # v3: widened from 3% to 5%
TRAILING_STOP_MAX_PCT: float = 0.14
ABS_HARD_CUT_PCT: float = -0.05      # v3: widened from -3% to -5%
VWAP_STOP_MAX_PCT: float = 0.02
VWAP_STOP_ATR_MULTIPLIER: float = 1.0

# =============================================================================
# Profit-Taking (v3 ATR Scale-Out)
# =============================================================================
V3_SCALEOUT_ENABLED: bool = True
V3_SCALEOUT_T1_ATR: float = 0.5       # first scale-out: +0.5x ATR, sell 1/3
V3_SCALEOUT_T2_ATR: float = 1.0       # second scale-out: +1x ATR, sell 1/3
V3_SCALEOUT_FRACTION: float = 0.33    # fraction to sell at each level
TRIM_PROFIT_PCT: float = 0.15          # legacy trim at +15%
FULL_EXIT_PROFIT_PCT: float = 0.30     # full exit at +30%

# =============================================================================
# Position Management
# =============================================================================
MIN_HOLD_DAYS: Dict[str, int] = {
    "RISK_ON": 5,
    "RISK_OFF": 3,
    "CRISIS": 0,
}
ROTATION_ENABLED: bool = False          # disabled 2026-08-01
THESIS_BROKEN_GATED_BY_MIN_HOLD: bool = True

# =============================================================================
# Pyramiding / Add-to-Winners (v3.1 2026-08-08)
# Active by owner decision. Adds to existing positions when they are winning
# AND the setup still passes the full v3 entry gate. Never averages down.
# =============================================================================
PYRAMIDING_ENABLED: bool = False
PYRAMIDING_MIN_UNREALIZED_PCT: float = 0.05     # position must be +5% or more
PYRAMIDING_MAX_ADDON_PCT_OF_ORIGINAL: float = 0.50  # add up to 50% of original shares
PYRAMIDING_COOLDOWN_DAYS: int = 5               # max one add-on per position per 5 days
PYRAMIDING_SUSPEND_IF_BELOW_PCT: float = 0.02  # if position drops below +2%, block for 10d
PYRAMIDING_SUSPEND_DAYS: int = 10
PYRAMIDING_REQUIRES_ENTRY_GATE: bool = True     # must pass full v3 entry gate incl. VWAP+options
PYRAMIDING_REQUIRES_ABOVE_VWAP: bool = True     # price must be above daily VWAP

# =============================================================================
# Cash & Risk Guardrails
# =============================================================================
CASH_FLOOR_PCT: float = 0.10
ENTRY_CASH_BUFFER_PCT: float = 0.12
HIGH_BETA_BASKET_CAP_PCT: float = 0.35
PORTFOLIO_DD_HALT_PCT: float = -0.10

# =============================================================================
# Gates
# =============================================================================
EARNINGS_BLACKOUT_DAYS: int = 2
IMPLIED_MOVE_MAX_ATR_MULT: float = 1.5
IMPLIED_MOVE_WINDOW_DAYS: tuple = (3, 7)
REENTRY_COOLDOWN_DAYS: int = 7
ATR_ENTRY_MAX_PCT: float = 0.07

# --- DIP (beaten-down growth) sizing ------------------------------------------------
# DIP names are contrarian bounces within an intact long-term trend. They should
# receive a smaller target weight than PRIME/STRONG_NOW momentum names.
DIP_WEIGHT_MULTIPLIER: float = 0.5   # DIP positions get 50% of a PRIME weight

# =============================================================================
# Validation
# =============================================================================
def validate() -> List[str]:
    """Check that all parameters are internally consistent. Returns list of issues."""
    issues = []
    if not (0 < DIP_WEIGHT_MULTIPLIER <= 1):
        issues.append(f"DIP_WEIGHT_MULTIPLIER ({DIP_WEIGHT_MULTIPLIER}) must be in (0, 1]")
    if HARD_STOP_MIN_PCT > HARD_STOP_MAX_PCT:
        issues.append(f"HARD_STOP_MIN_PCT ({HARD_STOP_MIN_PCT}) > HARD_STOP_MAX_PCT ({HARD_STOP_MAX_PCT})")
    if TRAILING_STOP_MIN_PCT > TRAILING_STOP_MAX_PCT:
        issues.append(f"TRAILING_STOP_MIN_PCT ({TRAILING_STOP_MIN_PCT}) > TRAILING_STOP_MAX_PCT ({TRAILING_STOP_MAX_PCT})")
    if not REQUIRED_POSITIVE_HARD_KEYS.issubset(HARD_CONFIRMATION_KEYS):
        issues.append(f"REQUIRED_POSITIVE_HARD_KEYS {REQUIRED_POSITIVE_HARD_KEYS} not subset of HARD_CONFIRMATION_KEYS {HARD_CONFIRMATION_KEYS}")
    if DISPLAY_ONLY_CONFIRMATION_KEYS & HARD_CONFIRMATION_KEYS:
        issues.append(f"DISPLAY_ONLY keys overlap with HARD keys: {DISPLAY_ONLY_CONFIRMATION_KEYS & HARD_CONFIRMATION_KEYS}")
    for regime, days in MIN_HOLD_DAYS.items():
        if days < 0:
            issues.append(f"MIN_HOLD_DAYS[{regime}] is negative: {days}")
    if V3_SCALEOUT_T1_ATR >= V3_SCALEOUT_T2_ATR:
        issues.append(f"V3_SCALEOUT_T1_ATR ({V3_SCALEOUT_T1_ATR}) >= V3_SCALEOUT_T2_ATR ({V3_SCALEOUT_T2_ATR})")
    if not (0 < V3_SCALEOUT_FRACTION < 1):
        issues.append(f"V3_SCALEOUT_FRACTION ({V3_SCALEOUT_FRACTION}) not in (0, 1)")
    if ENTRY_PERSISTENCE_SCANS not in (1, 2):
        issues.append(f"ENTRY_PERSISTENCE_SCANS must be 1 or 2, got {ENTRY_PERSISTENCE_SCANS}")
    if SIGNAL_FRESHNESS_POLICY not in ("strict", "fail_open_recent"):
        issues.append(f"SIGNAL_FRESHNESS_POLICY must be 'strict' or 'fail_open_recent', got {SIGNAL_FRESHNESS_POLICY}")
    if SIGNAL_MAX_STALE_MINUTES >= SIGNAL_FAIL_OPEN_MAX_STALE_MINUTES:
        issues.append(f"SIGNAL_MAX_STALE_MINUTES ({SIGNAL_MAX_STALE_MINUTES}) must be < SIGNAL_FAIL_OPEN_MAX_STALE_MINUTES ({SIGNAL_FAIL_OPEN_MAX_STALE_MINUTES})")
    if not (0 < SIGNAL_FAIL_OPEN_SIZE_MULT <= 1):
        issues.append(f"SIGNAL_FAIL_OPEN_SIZE_MULT ({SIGNAL_FAIL_OPEN_SIZE_MULT}) must be in (0, 1]")
    if OFF_HOURS_BEHAVIOR not in ("maintain_only", "full_strategy"):
        issues.append(f"OFF_HOURS_BEHAVIOR must be 'maintain_only' or 'full_strategy', got {OFF_HOURS_BEHAVIOR}")
    return issues


def export_for_website() -> Dict[str, Any]:
    """Export strategy parameters as a dict suitable for config_truth.json."""
    return {
        "entry_gate": {
            "readiness_min": ENTRY_READINESS_MIN,
            "confirmations_min": ENTRY_MIN_CONFIRMATIONS,
            "hard_confirmations_min": ENTRY_MIN_HARD_CONFIRMATIONS,
            "hard_confirmations_min_strict": ENTRY_HARD_CONFIRMATIONS_STRICT,
            "hard_confirmations_strict_when_below": ENTRY_HARD_CONFIRMATIONS_STRICT_BELOW,
            "above_ema": ENTRY_ABOVE_EMA_REQUIRED,
            "tradeable_tier": ENTRY_TRADEABLE_TIER,
            "hard_confirmation_keys": sorted(HARD_CONFIRMATION_KEYS),
            "hard_confirmation_note": "v3 2026-08-08: macd_turning and intraday_confirmed REMOVED (negative live edge). Updated 2026-08-09: options_confirmed REMOVED as a standalone positive-edge key. Entry gate uses has_required_positive_edge with fallback hierarchy: primary vwap_confirmed; fallback volume_confirmed + options_confirmed; fallback intraday_confirmed + relvol_confirmed + above_ema. volume_confirmed and relvol_confirmed remain supportive chips but no longer satisfy the positive-edge gate on their own.",
            "persistence_scans": ENTRY_PERSISTENCE_SCANS,
            "persistence_max_age_minutes": ENTRY_PERSISTENCE_MAX_AGE_MINUTES,
            "persistence_tier_relaxation": ENTRY_PERSISTENCE_TIER_RELAXATION,
            "signal_freshness_policy": SIGNAL_FRESHNESS_POLICY,
            "signal_max_stale_minutes": SIGNAL_MAX_STALE_MINUTES,
            "signal_fail_open_max_stale_minutes": SIGNAL_FAIL_OPEN_MAX_STALE_MINUTES,
            "signal_fail_open_size_mult": SIGNAL_FAIL_OPEN_SIZE_MULT,
            "signal_fail_open_extra_hard_conf": SIGNAL_FAIL_OPEN_EXTRA_HARD_CONF,
            "off_hours_behavior": OFF_HOURS_BEHAVIOR,
        },
        "position_management": {
            "rotation_enabled": ROTATION_ENABLED,
            "min_hold_days": MIN_HOLD_DAYS,
            "thesis_broken_exit": "gated by min_hold_days" if THESIS_BROKEN_GATED_BY_MIN_HOLD else "immediate",
            "profit_taking": f"v3 ATR scale-out: 1/3 at +{V3_SCALEOUT_T1_ATR:.1f}x ATR, 1/3 at +{V3_SCALEOUT_T2_ATR:.1f}x ATR, then trim at +{TRIM_PROFIT_PCT:.0%}; full exit at +{FULL_EXIT_PROFIT_PCT:.0%}",
            "v3_scaleout": {
                "enabled": V3_SCALEOUT_ENABLED,
                "tier_1": f"+{V3_SCALEOUT_T1_ATR:.1f}x ATR, sell {V3_SCALEOUT_FRACTION:.0%}",
                "tier_2": f"+{V3_SCALEOUT_T2_ATR:.1f}x ATR, sell {V3_SCALEOUT_FRACTION:.0%}",
            },
        },
        "caps": TIER_MAX_POSITION_PCT,
        "stops": {
            "trailing": f"{TRAILING_STOP_ATR_MULTIPLIER}x ATR from peak",
            "hard": f"{HARD_STOP_ATR_MULTIPLIER}x ATR",
            "abs_cut": f"max({ABS_HARD_CUT_PCT:.0%}, 1x ATR)",
            "vwap": "disabled 2026-08-09 — VWAP stops were noise-stopping entries on ordinary intraday dips; risk control now handled by ATR hard/trailing stops.",
        },
        # Raw values for the website Risk Guardrails panel — the panel renders
        # from these so it can never drift from strategy_config.py.
        "guardrails": {
            "hard_stop_atr_mult": HARD_STOP_ATR_MULTIPLIER,
            "hard_stop_min_pct": HARD_STOP_MIN_PCT,
            "hard_stop_max_pct": HARD_STOP_MAX_PCT,
            "trailing_stop_atr_mult": TRAILING_STOP_ATR_MULTIPLIER,
            "trailing_stop_min_pct": TRAILING_STOP_MIN_PCT,
            "trailing_stop_max_pct": TRAILING_STOP_MAX_PCT,
            "max_sector_pct": MAX_SECTOR_PCT,
            "cash_floor_pct": CASH_FLOOR_PCT,
            "entry_cash_buffer_pct": ENTRY_CASH_BUFFER_PCT,
            "atr_entry_max_pct": ATR_ENTRY_MAX_PCT,
            "earnings_blackout_days": EARNINGS_BLACKOUT_DAYS,
            "v3_earnings_blackout_days": V3_EARNINGS_BLACKOUT_DAYS,
            "implied_move_max_atr_mult": IMPLIED_MOVE_MAX_ATR_MULT,
            "high_beta_basket_cap_pct": HIGH_BETA_BASKET_CAP_PCT,
        },
    }


if __name__ == "__main__":
    issues = validate()
    if issues:
        print("VALIDATION FAILED:")
        for i in issues:
            print(f"  - {i}")
        raise SystemExit(1)
    else:
        print("strategy_config.py: all validations passed")
        import json
        print(json.dumps(export_for_website(), indent=2))
