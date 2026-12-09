# StonkBOT.AI — Pre-registered Experiment (Phase 2)

Registered: 2026-07-23, **before** outcome-tracker data lands.
Owner: Howie · Operator: Einstein

## Window
Jul 22 2026 (Phase 2 deploy: ATR-honest stops + min-hold rule) → Aug 15 2026 (~17 trading days).

**Frozen during window:** entry logic, stop widths, position caps, tier thresholds.
**Exceptions:** bot down, data-integrity failure, broker/API breakage.

## Primary metric
Profit factor (PF) of multi-day round trips (holds > 1 trading day), judged vs **QQQ** over the same window. Never SPY — a momentum book graded against SPY in a rotation gets killed for doing its job.

## Keep/kill rules (pre-committed)

1. **Momentum entries**
   - PF ≥ 1.3 (n ≥ 60 closed): validated → keep, window extends.
   - 1.0 ≤ PF < 1.3: marginal → raise readiness floor, add nothing new.
   - PF < 1.0 (n ≥ 60): **entries stop.** Bot to cash/index. No exceptions.

2. **Flips** (same-week exit → re-entry on same symbol): target 0.
   - More than 3 in window → anti-churn has regressed; fix machinery before ANY other work.

3. **Readiness score** (vs 5/10/20d forward returns, n ≥ 60)
   - r < 0.10 → delete the score and its UI.
   - 0.10–0.25 → simplify: cut the weakest factors.
   - r > 0.25 → keep.

4. **Confirmation count** — same thresholds as readiness.

5. **Below-VWAP trailing tightening** — if it produces another stop tighter than −3% twice more this week → ATR-gate it (tighten only when VWAP deviation > 0.5×ATR) or retire it. Base ATR stops are honest now; this component's original purpose is half-redundant.

## Regime gate — deliberately NOT built
Stops + re-entry lockout already express regime at position level: the 77% cash book *is* the detector working. A market-level gate is another unmeasured knob. Revisit only if the next rotation bleeds > 2% via stop-outs.

## Kill criterion (restated)
PF < 1.0 on multi-day holds (n ≥ 60) **and** trailing QQQ over the window → experiment ends, capital to index.

## Process rule
No midnight patches that reset the measurement clock. Every code change during the window gets logged here with a one-line justification.

## Change log
- 2026-07-23 21:20 HKT — comprehensive_monitor.py: removed portfolio_history.json from generic stale-file check (false DEGRADED 09:00-09:30 ET daily; dedicated check_portfolio_history_freshness covers it) and bumped ai_watchlist_live.json threshold 120s→700s to match DWM 5-min cron cadence. Monitoring-only; no trading logic touched.

---

# Amendment 1 — Stop architecture rework (pre-committed before code changes)

Registered: 2026-07-25 07:35 HKT (Saturday, market closed) · Owner approval: Howie, Telegram 07:22 HKT ("Do it")
Operator: Einstein

## Why amend early rather than wait for Aug 15
1. **The primary kill criterion is structurally unreachable.** It needs n≥60 *multi-day* holds, but the below-VWAP trailing-tightening floor (1× ATR) stops positions inside normal daily noise, so almost nothing survives to multi-day. The machine cannot generate the samples the criterion demands.
2. **The trade-level verdict is already statistically decisive:** 158 closed trades Jul 7→24 — win rate 27.2%, PF 0.46, expectancy ≈ −0.27%/trade (t ≈ −5). Portfolio −7.67% vs SPY −1.2% / QQQ −3.5% over the window.
3. **Item 5's trigger effectively fired.** VWAP-tightened stops kept landing sub−3% (AAPL −2.5% Jul 23 vs 2.4% ATR) and produced measured whipsaw: AAPL stopped 321.19 Jul 23 → re-entered 332.64 Jul 24 (+3.5% tax); ELF stopped 76.56 Jul 23 → re-bought ~77.1 Jul 24.
4. **Regime-gate revisit condition already met:** the doc said revisit if a rotation bleeds >2% via stop-outs; window bleed is −7.67%, predominantly stops.

## Changes (effective Monday Jul 27 2026 open)
A. **Retire below-VWAP trailing tightening** (risk_engine.py tighten + 1× ATR floor). Base ATR trailing (2.0× ATR, clamp 3–14%) becomes the only trailing stop. Executes item 5's "retire" option.
B. **VWAP stop ATR-gate:** buffer max(2%, 0.5×ATR) → max(2%, 1.0×ATR).
C. **Position size halved** (dollar risk ≈ constant under ~2× wider effective stops): STRONG_NOW cap 12% → 6%, other tiers 8% → 4%; target_position_risk 0.015 → 0.0075.
D. **Re-entry price discipline:** after a stop-out, re-entry in that symbol requires price ≤ stop-out price for 5 trading days (existing 20h cooldown subsumed). Blocked re-entries logged with prices for opportunity-cost measurement.
E. **High-beta basket trim hysteresis:** apply concentration-trim guardrails (0.5pp band, trim-to-1pp-below-cap, $250 min notional, 4h cooldown) to basket trims. Machinery hygiene — ROKU fired six ~$142 trims in 2 days on a 0.1pp breach.
F. **Diagnostics** (new trade_quality.json, refreshed daily): whipsaw tax (stop→re-entry pairs + $ spread), median holding period, rolling 20-trade expectancy, blocked-reentry opportunity cost.

## NOT changed (still frozen)
Entry logic (readiness floor, confirmation count, avg-in rules), tier thresholds, hard-stop stack (abs cut / 1.5× ATR hard stop), profit-take levels, high-beta basket 35% cap level, max 10 positions, 20-name watchlist.
QQQ-below-50DMA gate: weekend backtest vs Jul 7–24 decides; if added, ships as a separately-flagged toggle with independent before/after measurement.

## Amended keep/kill criteria (window: Jul 27 → Aug 29, or 40 closed round trips, whichever first)
1. **All-trades PF < 1.0 AND trailing QQQ → shelve momentum entries; capital to index.** (Primary. Multi-day PF reported as secondary.)
2. **Median holding period < 2 trading days by Aug 8** → stop rework failed mechanically; revisit before any new work.
3. **Whipsaw accounting weekly:** re-entry rule opportunity cost vs tax saved; net-negative two weeks running → rule adjusted openly, not silently dropped.
4. Readiness r < 0.10 → delete score (unchanged; judged on data through Aug 29).
5. Flips > 3 in amended window → fix machinery before any other work (unchanged).

## Process
This amendment was written and committed BEFORE any code change. Analysis reports (whipsaw tax, QQQ-gate backtest) land in /opt/stonk-ai/analysis/ as supporting evidence; each code patch is logged below.

### Amendment 1 change log
- 2026-07-25 10:20 HKT — risk_engine.py: retired below-VWAP trailing tightening (`vwap_trailing_tighten_enabled=False`, item 5 "retire" executed); VWAP stop buffer 0.5x→1.0x ATR; tier caps halved (12/8/5/3% → 6/4/2.5/1.5%); target_position_risk 0.015→0.0075; re-entry price discipline (7 calendar days, stop-out price stored, blocked attempts logged); legacy-cap grandfathering for pre-amendment holdings (seeded AAPL 12%, ELF 12%, ROKU 5%, PAYO 3%); high-beta basket trim hysteresis (+0.5pp band, trim-to-1pp-below, $250 min notional, 4h per-symbol cooldown).
- 2026-07-25 10:20 HKT — trading_bot.py: entry guardrails accept price and call `reentry_price_blocked`; `record_stop_out` now passes fill price.
- 2026-07-25 10:25 HKT — trade_quality_report.py deployed (cron `20 7,13,21 * * *` HKT) → trade_quality.json with PF, median hold, whipsaw tax, re-entry opp-cost, post-amendment scoreboard; comprehensive_monitor.py freshness check (26h).
- 2026-07-25 — Evidence: analysis/amendment1-evidence.md — 447 FIFO round trips Jul 7–24: PF 0.323, median hold 3.6h, same-day PF 0.178, whipsaw tax $7,872 ≈ entire window realized loss; 3 sub−3% trailing stops (item 5). **QQQ-below-50DMA gate REJECTED by backtest**: would have blocked the better half of entries (gated PF 0.459 vs allowed 0.218) — regime detection stays position-level per original design.
- Smoke test 29/29 passed (/tmp/amendment1_smoke.py): tier caps, retired tighten (noise dip survives / real break stops), 1.0x ATR VWAP gate, re-entry block/allow/expiry/persistence, legacy seed/prune/override, basket hysteresis.

---

# Amendment 2 — Event-risk data gates (veto-only; freeze override)

Registered: 2026-07-25 10:50 HKT (Saturday, market closed) · Owner directive: Howie, Telegram 10:42 HKT ("Let's override the freeze")
Operator: Einstein

## Scope decision
Earnings + implied-move gates go LIVE (both are veto-only: they prevent trades, never create them). Breadth + macro calendar ship as MEASUREMENT-ONLY — neither has supporting evidence in this book yet, and promotion must clear the same evidentiary bar that rejected the QQQ-50DMA gate.

## Attribution safeguard
Veto-only design + separate block logging (logs/gate_blocks.jsonl → trade_quality.json). Kill-criteria PF is computed on trades that occur; each gate's value is assessed from its block log + measured avoidance, not folded silently into PF.

## Changes (effective Monday Jul 27 2026 open)
A. **Earnings proximity gate (live):** block NEW entries and avg-ins when a confirmed earnings report is ≤2 calendar days away. Source: Finnhub /calendar/earnings, daily cache (earnings_cache.json), fail-open on missing/stale data (logged).
B. **Implied-move event gate (live):** when earnings is 3–7 days away, block entry if the ATM straddle implied move > 1.5× daily ATR% (Alpaca options snapshot, per-symbol daily cache, fail-open). Rationale: Amendment 1's wider stops do not control gap risk; event vol dominates the historical-vol sizing model.
C. **Market breadth (measure-only):** % of signal universe above own 50DMA, computed from existing Alpaca SIP bars (zero new deps), into trade_quality.json. NOT gating — the QQQ-gate backtest showed price-based gates can select against the better trades in this book.
D. **Macro calendar (measure-only):** CPI/FOMC dates; trades opened on those mornings flagged in trade_quality.json. NOT blocking — zero supporting evidence; cheapest to measure.

## NOT changed
Everything frozen under Amendment 1 (entry logic, stops, caps, tiers, regime approach).

## Rollback
Config flags (`earnings_gate_enabled`, `implied_move_gate_enabled`) → False. No code revert needed.

## Keep/kill
Gates evaluated at Aug 29 with Amendment 1 criteria. A gate showing zero measured avoidance value AND material blocked-winner cost gets retired, openly, in the change log.

### Amendment 2 change log
- 2026-07-25 11:15 HKT — earnings_calendar.py: Finnhub daily cache (cron 30 6,13 HKT) -> earnings_cache.json (1,498 symbols); trading_bot.py: earnings proximity gate (<=2d block) + implied-move event gate (3-7d, IV daily move > 1.5x ATR, uses signals' options_implied_vol.iv_30d), both veto-only, fail-open, logged to logs/gate_blocks.jsonl; risk_engine.py: gate config flags (rollback path).
- 2026-07-25 11:20 HKT — trade_quality_report.py: + gate-block accounting, market breadth (% universe above own 50DMA from existing SIP bars — first reading 64.6%), macro-calendar trade flagging (CPI/FOMC, measure-only), holdings earnings radar (<=7d).
- Gate smoke test 8/8 passed (run as stonkai): <=2d block, 3-7d high-IV block, low-IV allow, >7d allow, fail-open x2, config-flag rollback, jsonl logging.
- 2026-07-25 12:50 HKT — display-only frontend: popup stop levels now computed from amended rules (1.5x/2x ATR clamps; was stale fixed -10%%); trade_quality_report exports config_truth.json (caps/stops/gates/experiment meta from live risk_engine) + earnings.json; About tab: live experiment panel + earnings chip on popups. No trading-logic change.
- 2026-07-25 14:55 HKT — daily_diary.py: one diary entry per completed US session (facts-sheet + number-validated LLM prose, template fallback; idempotent; called from trade_quality_report cron). Trade Log modal: diary card (display-only, reads diary.json). No trading-logic change.
- 2026-07-25 15:50 HKT — all LLM queries moved to Ollama kimi-k2.7-code:cloud: daily_diary.py OpenRouter leg removed (Ollama -> template), vps_memory_maintenance.py default model swapped (was dead-key openrouter/k2.6, would 402 at 3AM). Narratives + thinking_explainers already ollama-default. No trading-logic change.
- 2026-07-25 16:10 HKT — narrative layer consolidation: diary card moved Trade Log modal -> top of thinking.html (one page for the bot's account of itself); thinking_journal.py day-digest generation retired (DIGESTS_ENABLED=False, existing entries age out). Trade Log back to raw tape. No trading-logic change.

## Terminated early - 2026-07-27 (owner decision)

Ended by owner decision before the Aug 29 verdict date. This is an early
termination with the record preserved, not an abandonment.

**Reasons:**
- 447-trade evidence (Jul 7-24): PF 0.323; whipsaw tax $7,872 ~= entire
  window loss. Jul 22 audit: same-day round trips net -$4,887 vs multi-day
  holds +$785.
- The amended window (~40 round trips to Aug 29) was statistically
  incapable of overturning the 447-trade base rate; its remaining value
  was anti-fiddling, which the owner exercised directly by ending it.
- Entry engine (15 scored factors) never validated; plumbing amendments
  were treating symptoms.

**What changed:**
- ALL new entries and avg-ins halted via sentinel
  `/opt/stonk-ai/ENTRIES_HALTED`, checked at the top of
  `_entry_blocked_by_guardrails` (covers all 3 buy paths).
- Exits, stops, trailing stops, tier-cap trims, crisis exits continue
  unchanged. Open positions close out under amended (Amendment 1) rules.
- A1 + A2 remain in force for exit-side behavior and gate measurement.

**Not a pause:** resumption requires an explicit owner decision AND a v3
pre-registration. Removing the sentinel without both is out of bounds.

**Data preserved (do not delete):**
- `trades_log.json`, `entry_factor_snapshots.json`,
  `analysis/amendment1-evidence.*`, `logs/gate_blocks.jsonl`,
  `trade_rationale.json`, portfolio history.
- `factor_attribution.py` cron continues (3x daily) for the post-mortem.

**Next:** factor-attribution deep-dive on the evidence window (Einstein).
Owner decides index-vs-v3 with the study as input, not as gatekeeper.

## Addendum - protocol ended, trading resumed (2026-07-27 10:12 HKT)

Owner decision: trading RESUMED per strategy at 10:12 HKT the same day.
Sentinel `/opt/stonk-ai/ENTRIES_HALTED` removed, service restarted 10:13 HKT,
entry gate banner verified live.

- The pre-registered experiment protocol (freeze, kill criteria, amendment
  process) is **formally ended and no longer in force**. The "Terminated
  early" section above stands as the record of the 09:54-10:12 halt.
- The bot now trades the A1+A2 strategy **unconstrained**: future changes
  require no pre-registration. Owner directive: "continue trading per the
  strategy but there should be no more freeze."
- The halt machinery (sentinel check in `_entry_blocked_by_guardrails`)
  remains in the code, dormant, available for future owner use.
- Measurement continues as the standing record: factor_attribution (3x
  daily), entry_factor_snapshots (15-min), gate_blocks.jsonl, risk_stats.
- No kill criteria are active. Any future halt/resume is an owner decision,
  executed via the sentinel mechanism.

## Post-protocol fix — 2026-08-01 (owner directive: fix the churn)

Owner: Howie · Operator: Einstein

### Problem diagnosed
Live factor attribution (167 closed trades, Jul 7 rebase window):
- Rotation strategy: 205 sells, −$2,241 realized; buy-and-hold of first
  purchases would be roughly flat vs the strategy's −$8,402 / −8.12%.
- Average hold: 0.4 days; profit exits/trims: 0; win-rate 29.3%; PF 0.56.
- Readiness score correlation with outcomes ≈ 0; MACD edge −15.5 pp,
  intraday edge −8.9 pp; volume + VWAP are the only positive-edge
  confirmations.

### Changes made (market closed, effective Monday Aug 3 2026 open)
1. `risk_engine.py` — `rotation_enabled = False` (was True).
   Disables the 2-hour-cooldown rotation loop that trims overweight
   low-readiness positions to fund new high-readiness entries.
2. `trading_bot.py` — minimum hold period raised:
   - RISK_ON: 2 → 5 days
   - RISK_OFF: 1 → 3 days
   - CRISIS: 0 days (unchanged)
3. `trading_bot.py` — thesis-broken exit (readiness < 40) now gated by
   the same min-hold period, preventing panic-sells on noisy signals.
4. `trading_bot.py` — hard-cut floor widened from 3% to **5%** (was
   `max(3%, 1×ATR)`; now `max(5%, 1×ATR)`) to match the advertised
   risk_engine guardrail and reduce noise stops.
5. `website/index.html` + `trade_quality_report.py` — aligned public
   copy and `config_truth.json` export to reflect rotation disabled,
   min-hold rules, and the 5% hard-cut floor.

### Backups
- `/opt/stonk-ai/backups/risk_engine-pre-rotation-disable-20260801-1455.py`
- `/opt/stonk-ai/backups/trading_bot-pre-minhold-20260801-1458.py`
- `/opt/stonk-ai/backups/trade_quality_report-pre-website-align-20260801-1504.py`
- `/opt/stonk-ai/backups/website-index-pre-align-20260801-1504.html`

### Next
Monitor early-week turnover and forward returns. If churn drops but
winner capture remains poor, next candidates are: profit-taking rule,
and demoting MACD/intraday confirmations.


# v3 Signal Pre-registration Addendum

Registered: 2026-08-08 11:04 HKT (Saturday, US market closed) · Operator: Jeeves
Owner directive: patch active paper bot immediately; 30-day paper evaluation window.

## Motivation
Live factor attribution (188 closed trades, Jul 7 rebase window through Aug 7) shows:
- Readiness score correlation with outcomes ≈ 0.048 (no edge).
- MACD edge ≈ −21 pp; intraday edge ≈ +2 pp (noise).
- VWAP confirmed edge ≈ +28 pp; near-term bullish options-flow edge ≈ +11 pp.
- Volume / relative volume also positive but already embedded in the hard-confirmation gate.

The current signal weights MACD/intraday as positive contributors and treats RSI as a
momentum sweet-spot signal.  Both behaviors contradict the live evidence and suppress
the only factors that are working.

## Changes (effective Monday Aug 10 2026 open)

1. `readiness_score.py` — factor reweighting and reshaping
   - RSI: reintroduced at weight 0.06 as a **negative veto** only.
     - RSI > 70 → negative contributor (overbought veto).
     - RSI 40–60 → neutral / small positive only.
     - Missing RSI returns neutral (no discard).
   - MACD: reintroduced at weight 0.05 as **fresh-cross positive / late-stage negative**.
     - Score is positive (100) only on a histogram cross from negative to positive.
     - Strongly positive histogram (late-stage momentum) is scored negative.
     - Old "positive and rising" bucket removed because it had −21 pp live edge.
   - VWAP deviation: weight raised 0.10 → 0.15 (strongest live edge, +28 pp).
   - Options sentiment: weight raised 0.10 → 0.14; unusual bullish flow gets an
     extra +8 lift when price is above intraday VWAP, reducing false positives
     from contrarian/hedge flow.
   - Added **QQQ relative-strength gate**: if symbol 5-day return is below QQQ 5-day
     return, readiness is reduced by at least 15 points (up to 25 points for large
     underperformance). Positive/missing delta is neutral.

2. `signal_engine.py` — enriched inputs and hard confirmation gate
   - Passes `daily_vwap`, `minute_vwap` (snapshot VWAP), `options_flow_score`,
     `options_unusual_volume`, `near_term_bullish_flow`, and `vs_qqq_5d_return_delta`
     (computed from existing daily bars vs QQQ) into `compute_readiness`.
   - Added hard confirmation requirement: `entry_eligible` now additionally requires
     `vwap_confirmed=True` **AND** `options_confirmed=True` on top of the existing
     readiness ≥75, ≥5 confirmations, ≥1 hard, above_ema.  This is enforced identically
     in strategy_config.py, signal_rules.py, readiness_score.py, signal_engine.py,
     and trading_bot.py (paper fallback) — the positive-edge gate is now the same
     everywhere, and verify_strategy_alignment.py + validate_strategy_consistency.py
     detect any future drift.
   - New `vs_qqq_5d_return_delta` field persisted on each `Signal` output.

3. No tier thresholds, `ENTRY_READINESS_MIN`, or `signal_rules.py` constants were changed.

## Rollback
- Backups written to:
  - `/opt/stonk-ai/backups/readiness_score-pre-v3-20260808-1053.py`
  - `/opt/stonk-ai/backups/signal_engine-pre-v3-20260808-1053.py`
- Revert is `cp backups/*-pre-v3-20260808-1053.py .`, `systemctl restart stonk-ai.service`.

## 30-day paper evaluation window

Window: Aug 10 2026 open → Sep 11 2026 close (≈ 22 trading days), or until 60 closed
round trips are generated under the new signal, whichever first.

### Keep/kill criteria
1. **Readiness correlation with 5-day forward returns** ≥ 0.15 (n ≥ 60) → keep.
   < 0.10 → revert to v2.1 and reassess.
2. **Entry-eligible subset profit factor** ≥ 1.1 on multi-day holds (n ≥ 30) → continue.
   < 0.9 → disable new hard confirmation gate first; if PF still < 0.9, revert weights.
3. **VWAP/options hard confirmation count**: if either confirmation is false for > 80% of
   entry-eligible signals due to missing data, relax the gate to require only one of the two.
4. **Pyramiding add-on (v3.1, active from 2026-08-08 by owner decision)**:
   - Adds to winning existing positions (+5% unrealized or more) only when the symbol
     still passes the full v3 entry gate (readiness ≥75, VWAP + options confirmed,
     above EMA, QQQ relative strength not negative) and price is above daily VWAP.
   - Add-on size is capped at 50% of the original position size and respects the existing
     12% STRONG_NOW / 8% other tier caps and 25% sector cap.
   - Max one add-on per position per 5 trading days; suspended for 10 days if the position
     drops below +2% unrealized after an add-on.
   - If pyramiding materially increases drawdown or degrades PF, disable PYRAMIDING_ENABLED
     in strategy_config.py and restart.
5. **No other changes** to stop architecture, position caps, min-hold, or regime approach during
   the window unless the bot is down or data-integrity failure occurs.

## Process
This addendum was written and committed BEFORE the code changes.  It is paper-only;
no real-money logic was touched.  Measurement continues via existing
`factor_attribution.py` cron (3x daily), `entry_factor_snapshots.json` (15-min), and
`trade_quality_report.py`.

---

# Amendment 2 — Regime crash-override VIX threshold 30 → 25 (pre-registered before code change)

Registered: 2026-12-09 09:01 HKT · Owner approval: Howie, Telegram 08:58 HKT ("Yes do both now")
Operator: Einstein (OpenClaw)

## Evidence (regime_tuning_sweep.py replay, 2018–2024, 1,761 trading days, production-parity math)
- **base (VIX 30):** CAGR 9.39, maxDD −18.5, Sharpe 0.85; COVID crash entry 2020-02-27 at −12.0% off peak.
- **fast_crash (VIX 25):** CAGR 10.01, maxDD −18.5, Sharpe **0.91**; COVID entry 2020-02-24 at −4.7% off peak; cost = +1 regime switch over 7 years.
- Recovery lag is structural (composite score rebuild to ≥70), unaffected by hysteresis knobs. Risk-On threshold cuts to 65/67 worsen maxDD (−19.6) and Sharpe (0.82) — rejected.
- Full table: `analysis/regime_tuning_sweep.md` (commit 2ed8c7c).

## Change (single line)
- `market_analyzer.py`: `REGIME_CRASH_VIX_LEVEL = 30.0 → 25.0`. Backwardation guard (VIX/VXV > 1.05) unchanged — both conditions still required for the instant Defensive override.

## Window & keep/kill
- Window: deploy → 2026-01-31 (~35 trading days).
- **Keep:** regime-switch churn stays within +20% of the ~29 switches/yr replay baseline; no cluster of ≥3 crash overrides in any 20-trading-day span that lacks a coincident ≥5% SPY drawdown.
- **Kill/rollback:** revert to 30.0, redeploy, log outcome here.

## Risks
- More Defensive overrides on moderate VIX 25–30 backwardation spikes (2024-08-05 style). Accepted: in-sample cost ~1 switch per 7 years; benefit is ~7pts less peak-to-entry damage in fast crashes.
- Deploy note: the `/opt/stonk-ai` production checkout was found mid-merge (`UU market_analyzer.py`, SyntaxError since ~06:44 HKT; last good analyzer run 05:30). Deploy resets `/opt` to `origin/master`, which also activates `fd8f3d4` and `628232f` (pushed earlier today).

## Rollback
`git revert <sha>` in workspace + push; `cd /opt/stonk-ai && git fetch origin && git reset --hard origin/master`.

## Change log (post-Amendment 2)
- 2026-12-09 09:10 HKT — validate_strategy_consistency.py: fixed false positive when REQUIRED_POSITIVE_HARD_KEYS is intentionally empty (positive-edge gate disabled since c867db4). Empty set made every And-expression match the "hardcoded gate" check; now only legacy positive-edge keys (vwap/options/volume/relvol_confirmed) count as hardcoded gates while the gate is disabled, and module-wiring checks are skipped until the gate is re-enabled. Monitoring/lint only; no trading logic touched.
- 2026-12-09 12:50 HKT — Ops/monitoring: root crontab's two market_analyzer.py jobs never sourced /opt/stonk-ai/.env, so FRED_API_KEY was missing and the credit leg silently ran on ETF proxy + VIX term unavailable (found via fresh JSON showing hyg_lqd_proxy while FRED was healthy). Added .env sourcing to both lines; backed up prior crontab to /opt/stonk-ai/backups/root-crontab-20261209.bak. Marked /etc/cron.d/stonkai (and repo stonkai.crontab) as INERT — cron.d entries lack the required user field and never executed. Added check_credit_feed() to health_check.py: flags DEGRADED when regime/FGI credit legs leave fred_hy_oas, plus VIX-term availability and OAS staleness as info. Monitoring/infra only; no trading logic touched.

# Amendment 3 — Restore true 200-day trend/breadth inputs (pre-registered before code change)

Registered: 2026-12-09 16:40 HKT · Owner approval: Howie, Telegram 16:32 HKT ("Yes")
Operator: Einstein (OpenClaw)

## Evidence (live fact-check vs Yahoo Finance / FRED, 2026-12-09 16:25 HKT)
- 11/13 quantitative analyzer readings matched external sources to the decimal (SPY/QQQ closes, SMA20/50, 20d/60d changes, VIX, VIX/VXV, HY OAS, RSP spread, realized vol).
- **Finding A:** `long_term_ma` = 751.28 is exactly SPY's adjusted **150-day** MA; fields named `sma200` / `price_vs_sma200_pct` report −3.58% while true distance to adjusted 200dma = **−1.16%**. Root cause: `fetch_daily_bars(days=260)` yields ~192 trading days; the `(200, 150, 120)` fallback chain engages the 150 window.
- **Finding B:** 200-day breadth participation computes as 0/0 (same cause) — the recovery-thrust check references a 200-SMA reclaim that cannot be evaluated.

## Change (single default)
- `market_analyzer.py`: `fetch_daily_bars(..., days=260 → 330)` (~340 calendar days ≈ 235 trading days ≥ 200-window requirement). No other logic touched; the existing 200→150→120 fallback still protects short-history symbols.

## Expected effect
- `sma200`, `price_vs_sma200_pct`, and 200-day EMA breadth populate with true 200-day values. Trend lens reads truer (SPY is −1.16% vs 200dma, not −3.58%); breadth lens gains its 0.40-weighted 200-EMA leg (may pull breadth score down in a downtrend — direction is an outcome, not a goal).

## Window & keep/kill
- Window: deploy → 2026-01-13 (~5 review checkpoints).
- **Keep:** `sma200` non-null for SPY/QQQ; breadth ema200 total = universe size; analyzer runtime < 3 min; regime score moves < ±10 points vs pre-change same-day run.
- **Kill/rollback:** restore `/opt/stonk-ai/backups/market_analyzer.py.pre-amendment3`, redeploy, log outcome here.

# Display-only change log — watchlist popup narratives (2026-12-09 17:10 HKT)

Owner request: Howie, Telegram 16:46 HKT. No ranking, signal, position-sizing, or execution logic changed.

- `website/generate_sleeve_narratives.py`: `whyOnWatchlist` now explains verified Alpaca 1/3/6-month price trends with FMP net-profit/revenue growth (ROE fallback), including explicit missing-data and mixed/negative-data wording. `whatTriggersBuy` now matches the live sleeve rules: next after-close review, top-8 new-entry threshold, top-12 holding buffer, ten roughly equal-weight slots, and the QQQ/defensive market gate. Composite scores are never substituted for the true sleeve score when calculating a gap.
- `website/generate_sleeve_narratives_llm.py`: LLM pass is restricted to catalyst/risk for watchlist names; it cannot overwrite the two deterministic numeric fields. Removed stale monthly-review wording from its fact pack.
- Validation: 16 unit tests pass; 30 live watchlist records generated with zero missing/invalid narrative checks. Production JSON and pre-change sources backed up under `/opt/stonk-ai/backups/watchlist-narratives-20261209/`.

Follow-up 2026-12-09 17:50 HKT (owner request): visible popup narratives no longer name data providers. Source labels remain internal metadata only; the LLM validator also rejects provider names in catalyst/risk prose. No strategy or data changes.

Follow-up 2026-12-09 17:55 HKT (owner request): buy-trigger narratives now lead with the same plain-English price/business dataset snapshot as the watchlist rationale, followed by the exact remaining rank/market-gate condition. Business figures are explicitly context, not a standalone buy signal. No provider names or strategy changes.

Follow-up 2026-12-09 18:05 HKT (owner request): watchlist why/buy copy tightened into a punchier analyst-to-retail voice. Shorter data-led sentences, plain chart/business interpretation, direct next steps, and less strategy jargon. No data, rules, or execution changes.

Follow-up 2026-12-09 18:20 HKT (owner request): watchlist why/buy fields are LLM-written again, using verified trend/business/rank/market-mode fact packs and a punchy analyst-to-retail brief. Strict validation rejects unverified percentages, provider names, missing after-close/top-8/top-12 conditions, and defensive-mode omissions. Deterministic copy remains fallback only; source metadata is updated per successfully validated field. Display-only.

## Display/data correction — benchmark comparison reset window (2026-12-09 18:50 HKT)
Owner report: screenshot showed Bot +0.08% beside SPY -5.21%, DIA -1.05%, QQQ -11.95%. Investigation found the benchmark feed still used Sep 29 prices while the Bot used the Dec 6 $100k reset. Corrected benchmark baselines to the last pre-reset close (Dec 4: SPY 728.08, DIA 507.56, QQQ 654.41), rebased index dollar values to $100k, rebuilt history from Dec 4, and labeled the popup window explicitly. Dec 8-close verification: SPY -0.51%, DIA -0.01%, QQQ -0.72%. Display/comparison only; no strategy change.
