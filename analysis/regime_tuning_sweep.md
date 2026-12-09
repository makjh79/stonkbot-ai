# Regime Tuning Sweep — 2018-2024

Generated: 2026-12-09 ~08:52 HKT. Analysis-only A/B sweep; **no production constants changed**.
Component scores computed once per day (production math, VIX variant A); 8 hysteresis
configurations run in lockstep on identical raw scores. Overlay economics use 1-day
execution lag, cash = 0%.

## Results

| config | CAGR | maxDD | Sharpe | 2023-24 vs B&H | switches | COVID entry | Risk-On after 2020 trough |
|---|---|---|---|---|---|---|---|
| **base** (production) | 9.39 | −18.5 | 0.85 | 38.8 vs 58.2 | 205 | 2020-02-27, −12.0% | 2020-05-29, +47td, +36.7% |
| **fast_crash** (VIX 25) | 10.01 | −18.5 | **0.91** | 38.9 | 206 | **2020-02-24, −4.7%** | 2020-05-29, +47td |
| spike (+40%/2d) | 9.46 | −18.5 | 0.87 | 40.1 | 217 | 2020-02-24, −4.7% | 2020-05-29 |
| no_friday | 9.37 | −18.5 | 0.85 | 39.4 | 240 | 2020-02-27 | 2020-05-29 |
| persist2 | 9.39 | −18.5 | 0.85 | 38.8 | 205 | 2020-02-27 | 2020-05-29 |
| thr67 | 9.10 | −19.4 | 0.81 | 40.4 | 222 | 2020-02-27 | 2020-05-27, +45td |
| thr65 | 9.44 | −19.6 | 0.82 | 42.2 | 197 | 2020-02-27 | 2020-05-22, +43td |
| combo (fast+thr65) | 10.06 | −19.6 | 0.88 | 42.2 | 197 | 2020-02-24 | 2020-05-22, +43td |

## Findings

1. **`fast_crash` (REGIME_CRASH_VIX_LEVEL 30→25) is the clean winner.** +0.62pts CAGR,
   Sharpe 0.85→0.91, COVID crash entry 3 days earlier at −4.7% off peak instead of −12.0%.
   Cost: exactly 1 extra regime switch in 7 years. MaxDD unchanged (−18.5%, set by 2022).
   The backwardation guard (VIX/VXV > 1.05) stays, so plain high-VIX contango days don't trigger.

2. **Recovery lag is structural, not hysteresis-driven.** Risk-On after the 2020 trough
   lands 2020-05-29 (+47td) in *every* hysteresis variant — Friday rule, persistence,
   and crash settings are irrelevant. The bottleneck is the composite score rebuilding
   to ≥70 (price vs long-MA + breadth need ~6–8 weeks after a crash).

3. **Lowering the Risk-On threshold doesn't pay.** thr65/thr67 recapture only ~3pts of
   the 2023-24 lag tax, *worsen* maxDD (−19.6 vs −18.5) and Sharpe (0.82 vs 0.85), because
   Risk-On gets declared in weaker conditions (e.g. 2022 bear rallies). Recovery lag is
   the accepted cost of a close-based trend filter.

4. **Friday-only rule and 3-day persistence are nearly free** (no_friday +0.6pts of 23-24
   capture for +35 switches; persist2 identical to base). No reason to change them.

5. VIX spike trigger (+40%/2d): fixes crash entry like fast_crash but 19 trigger days and
   +12 switches for less benefit. Dominated by fast_crash.

## Recommendation

Adopt **fast_crash**: `REGIME_CRASH_VIX_LEVEL = 30.0 → 25.0` in `market_analyzer.py`.
Everything else: keep. Requires EXPERIMENT.md pre-registration + owner approval per
`strategy_parameter_change_protocol.md`.
