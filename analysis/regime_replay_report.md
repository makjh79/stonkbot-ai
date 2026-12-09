# Regime Engine Replay - 2018-2024

Generated: 2026-12-09 00:35 UTC  
Days replayed: **1761** (2018-01-02 .. 2024-12-31)  
Chart: `regime_replay.png`

## Method / parity notes
- Component math reused verbatim from `market_analyzer.py` (trend, internal breadth, vol-credit, composite score).
- Rolling 270-calendar-day Alpaca SIP window per replay day (matches `fetch_daily_bars(days=260)`); EMA200 breadth leg inactive, as in production.
- VIX/VXV same-day close (FRED); HY OAS lagged 1 trading day. **FRED now only redistributes ~3y of ICE BofA HY OAS history (observed from 2023-12-11)** — before that the replay passes `fred_credit=None`, so the engine uses its own HYG/IEF proxy fallback. This exercises exactly the normalization path commit 628232f introduced.
- Sentiment leg fixed at neutral 50.0 (10% weight; historical FGI not reconstructable).
- Variant A = production `_vix_to_score` mapping; Variant B = FRED fallback bands (sensitivity).
- Hysteresis quirks preserved: persistence = count of band occurrences within trailing 60 entries (not consecutive), crash-override days skip history append, Risk-On upgrades need 3-day persistence AND Friday.

## 1. State occupancy (% of days)
| Period | Risk-On | Caution / Chop | Recovery Thrust | Defensive | days |
|---|---|---|---|---|---|
| overall (A) | 45.0% | 44.0% | 3.5% | 7.6% |  |
| 2018 Q4 (A) | 6.3% | 58.7% | 6.3% | 28.6% | 63 |
| 2020 Mar-May (A) | 1.6% | 47.6% | 6.3% | 44.4% | 63 |
| 2022 bear (A) | 3.2% | 54.2% | 12.7% | 29.9% | 251 |
| 2023-24 (A) | 56.4% | 42.4% | 1.0% | 0.2% | 502 |

Variant B overall: Risk-On 45.0%, Caution / Chop 44.0%, Recovery Thrust 3.5%, Defensive 7.6%

## 2. Transitions (variant A)
Total regime switches: **205** over 1761 days (~1 per 8.6 days)

| from \ to | Risk-On | Caution / Chop | Recovery Thrust | Defensive |
|---|---|---|---|---|
| **Risk-On** | 0 | 52 | 0 | 1 |
| **Caution / Chop** | 50 | 0 | 28 | 22 |
| **Recovery Thrust** | 3 | 26 | 0 | 0 |
| **Defensive** | 0 | 22 | 1 | 0 |

Dwell time (trading days per continuous run):
| Regime | runs | mean | median | max |
|---|---|---|---|---|
| Risk-On | 53 | 14.9 | 8 | 85 |
| Caution / Chop | 101 | 7.7 | 4 | 59 |
| Recovery Thrust | 29 | 2.1 | 2 | 6 |
| Defensive | 23 | 5.8 | 2 | 29 |

## 3. Forward SPY returns / MDD by regime (variant A)
| Regime | n | fwd5d mean | fwd21d mean | fwd21d median | fwd21d p10 | fwd21d p90 | fwd21d hit% | mdd21 mean | mdd21 worst |
|---|---|---|---|---|---|---|---|---|---|
| Risk-On | 778 | 0.12 | 0.45 | 1.48 | -4.58 | 4.07 | 66.7 | -2.64 | -31.53 |
| Caution / Chop | 767 | 0.4 | 1.43 | 2.53 | -4.77 | 6.03 | 69.4 | -2.53 | -32.83 |
| Recovery Thrust | 62 | 0.45 | 1.6 | 4.19 | -8.08 | 7.45 | 64.5 | -3.42 | -14.49 |
| Defensive | 133 | 0.6 | 3.95 | 5.35 | -4.86 | 12.5 | 72.9 | -4.63 | -28.45 |
| ALL | 1740 | 0.29 | 1.19 | 1.99 | -4.66 | 5.89 | 68.3 | -2.77 | -32.83 |

## 4. Recovery lag after troughs (variant A)
| Episode | Trough | Regime at trough | Exit Defensive | Risk-On |
|---|---|---|---|---|
| 2018 Q4 (trough 2018-12-24) | 2018-12-24 | Defensive | 2019-01-08 (+9td/15cd, SPY +9.5%) | 2019-02-19 (+37td/57cd, SPY +18.6%) |
| 2020 COVID (trough 2020-03-23) | 2020-03-23 | Defensive | 2020-04-08 (+12td/16cd, SPY +23.0%) | 2020-05-29 (+47td/67cd, SPY +36.7%) |
| 2022 bear (trough 2022-10-12) | 2022-10-12 | Defensive | 2022-10-17 (+3td/5cd, SPY +2.9%) | 2023-01-27 (+73td/107cd, SPY +14.3%) |

Variant B 2020 comparison: exit Defensive = {'date': '2020-04-09', 'trading_days': 13, 'calendar_days': 17, 'spy_off_trough_pct': 24.9, 'regime_at_exit': 'Caution / Chop'}, Risk-On = {'date': '2020-05-29', 'trading_days': 47, 'calendar_days': 67, 'spy_off_trough_pct': 36.7, 'regime_at_exit': 'Risk-On'}

## Notable engine behaviours observed
- Crash override fired on **34** days (VIX>30 & VIX/VXV>1.05).
- HY OAS unavailable on **1496** days (85%) — those days used the engine's HYG/IEF proxy fallback, same as production on a FRED outage.
- See caveats: survivorship bias (current 100-name universe replayed back to 2018), FGI neutral, no transaction-cost/exposure simulation - this validates regime *classification*, not P&L.