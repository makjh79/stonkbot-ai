#!/usr/bin/env python3
"""v3 patch: ATR-based scale-out profit-taking + evidence-based entry filter.

Changes:
1. risk_engine.py:
   - Add position_profit_tiers tracking (persisted in state)
   - Add scale-out config knobs
   - Insert ATR scale-out logic in check_exits() BEFORE trailing stop
2. signal_rules.py:
   - Remove intraday_confirmed from HARD_CONFIRMATION_KEYS (negative live edge)
   - Add V3 required: at least one of volume_confirmed OR vwap_confirmed must be true
"""

import re, sys

# ─── 1. risk_engine.py ───────────────────────────────────────────────────────

src = open("risk_engine.py").read()

# 1a. Add profit tier tracking after position_atr_pct init (line ~215)
old = """        self.position_atr_pct: Dict[str, float] = {}"""
new = """        self.position_atr_pct: Dict[str, float] = {}
        self.position_profit_tiers: Dict[str, set] = {}  # tracks which scale-out levels have fired per symbol"""
assert old in src, "1a: position_atr_pct init not found"
src = src.replace(old, new)

# 1b. Add profit tier persistence in state load (after position_atr_pct load)
old = """            self.position_atr_pct = data.get("position_atr_pct", {})"""
new = """            self.position_atr_pct = data.get("position_atr_pct", {})
            _raw_tiers = data.get("position_profit_tiers", {})
            self.position_profit_tiers = {k: set(v) if isinstance(v, list) else v for k, v in _raw_tiers.items()}"""
assert old in src, "1b: position_atr_pct load not found"
src = src.replace(old, new)

# 1c. Add profit tier persistence in state save (after position_atr_pct save)
old = """                    "position_atr_pct": self.position_atr_pct,"""
new = """                    "position_atr_pct": self.position_atr_pct,
                    "position_profit_tiers": {k: sorted(v) for k, v in self.position_profit_tiers.items()},"""
assert old in src, "1c: position_atr_pct save not found"
src = src.replace(old, new)

# 1d. Add cleanup of profit tiers when position is removed
old = """        self.position_atr_pct.pop(symbol, None)"""
# There are TWO occurrences (line 408 and 733). Patch both.
count = src.count(old)
assert count >= 1, f"1d: position_atr_pct.pop found {count} times"
# Replace all occurrences
src = src.replace(old, """        self.position_atr_pct.pop(symbol, None)
        self.position_profit_tiers.pop(symbol, None)""")
print(f"1d: patched {count} pop sites")

# 1e. Add scale-out config knobs to RiskConfig (after trim_profit_pct)
old = """    trim_profit_pct: float = 0.25                  # trim 1/3 at +25%"""
new = """    trim_profit_pct: float = 0.25                  # trim 1/3 at +25%
    # v3 2026-08-01: ATR-based scale-out profit-taking (before trailing stop)
    v3_scaleout_enabled: bool = True              # scale out at 1x and 2x ATR before trailing stop
    v3_scaleout_1_atr: float = 1.0               # first scale-out trigger: +1x ATR
    v3_scaleout_2_atr: float = 2.0               # second scale-out trigger: +2x ATR
    v3_scaleout_fraction: float = 0.33            # sell 1/3 of remaining at each level"""
assert old in src, "1e: trim_profit_pct not found"
src = src.replace(old, new)

# 1f. Insert ATR scale-out logic in check_exits(), right BEFORE the trailing stop check.
#     We find the "# 2. Trailing stop" comment and insert before it.
old = """            # 2. Trailing stop — pure ATR-based (2.0x ATR from peak)"""
new = """            # 1.5. v3 ATR scale-out profit-taking (2026-08-01)
            # Scale out 1/3 at +1x ATR, another 1/3 at +2x ATR.
            # This runs BEFORE the trailing stop so winners get harvested.
            if self.config.v3_scaleout_enabled and atr_pct and atr_pct > 0:
                _tiers_done = self.position_profit_tiers.get(symbol, set())
                # Tier 1: +1x ATR
                if "t1" not in _tiers_done and plpc >= self.config.v3_scaleout_1_atr * atr_pct:
                    trim_qty = max(1, int(qty * self.config.v3_scaleout_fraction))
                    if trim_qty < qty:
                        trades.append({
                            "symbol": symbol,
                            "qty": trim_qty,
                            "action": "SELL",
                            "reason": f"v3 scale-out T1: {plpc:.1%} (target +{self.config.v3_scaleout_1_atr:.0f}x ATR = {self.config.v3_scaleout_1_atr * atr_pct:.1%}), selling {trim_qty}/{qty}",
                        })
                        logger.info(f"V3 SCALE-OUT T1: {symbol} at {plpc:.1%}, sell {trim_qty}")
                        _tiers_done.add("t1")
                        self.position_profit_tiers[symbol] = _tiers_done
                        continue
                # Tier 2: +2x ATR
                if "t2" not in _tiers_done and plpc >= self.config.v3_scaleout_2_atr * atr_pct:
                    trim_qty = max(1, int(qty * self.config.v3_scaleout_fraction))
                    if trim_qty < qty:
                        trades.append({
                            "symbol": symbol,
                            "qty": trim_qty,
                            "action": "SELL",
                            "reason": f"v3 scale-out T2: {plpc:.1%} (target +{self.config.v3_scaleout_2_atr:.0f}x ATR = {self.config.v3_scaleout_2_atr * atr_pct:.1%}), selling {trim_qty}/{qty}",
                        })
                        logger.info(f"V3 SCALE-OUT T2: {symbol} at {plpc:.1%}, sell {trim_qty}")
                        _tiers_done.add("t2")
                        self.position_profit_tiers[symbol] = _tiers_done
                        continue

            # 2. Trailing stop — pure ATR-based (2.0x ATR from peak)"""
assert old in src, "1f: trailing stop comment not found"
src = src.replace(old, new)

open("risk_engine.py", "w").write(src)
print("risk_engine.py patched OK")

# ─── 2. signal_rules.py ─────────────────────────────────────────────────────

src = open("signal_rules.py").read()

# 2a. Remove intraday_confirmed from HARD_CONFIRMATION_KEYS (negative live edge)
old = """HARD_CONFIRMATION_KEYS = {
    "volume_confirmed",
    "intraday_confirmed",
    "options_confirmed",
    "vwap_confirmed",
    "relvol_confirmed",
}"""
new = """HARD_CONFIRMATION_KEYS = {
    "volume_confirmed",
    "options_confirmed",
    "vwap_confirmed",
    "relvol_confirmed",
}

# v3 2026-08-01: intraday_confirmed REMOVED from hard keys (live attribution -8.9pp edge).
# v3 2026-08-01: at least one of volume OR vwap must be true for entry (the only
# consistently positive-edge hard confirmations in the live window).
V3_REQUIRED_POSITIVE_KEYS = {"volume_confirmed", "vwap_confirmed"}"""
assert old in src, "2a: HARD_CONFIRMATION_KEYS not found"
src = src.replace(old, new)

# 2b. Update entry_eligible to require at least one positive-edge hard confirmation
old = """    min_hard = 1 if confirmation_count >= 7 else ENTRY_MIN_HARD_CONFIRMATIONS
    return (
        above_ema
        and readiness >= ENTRY_READINESS_MIN
        and confirmation_count >= ENTRY_MIN_CONFIRMATIONS
        and hard_confirmations >= min_hard
    )"""
new = """    min_hard = 1 if confirmation_count >= 7 else ENTRY_MIN_HARD_CONFIRMATIONS
    # v3: at least one positive-edge hard confirmation (volume or VWAP) required
    _has_positive = any(
        (confirmations or {}).get(k, False) for k in V3_REQUIRED_POSITIVE_KEYS
    )
    return (
        above_ema
        and readiness >= ENTRY_READINESS_MIN
        and confirmation_count >= ENTRY_MIN_CONFIRMATIONS
        and hard_confirmations >= min_hard
        and _has_positive
    )"""
assert old in src, "2b: entry_eligible not found"
src = src.replace(old, new)

open("signal_rules.py", "w").write(src)
print("signal_rules.py patched OK")
