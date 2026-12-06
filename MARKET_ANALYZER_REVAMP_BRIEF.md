# StonkBOT Market Analyzer — Site Revamp Brief

**Date:** 2026-12-06  
**Author:** Einstein  
**Status:** Proposal / pre-design  
**Rollback tag:** `pre-market-analyzer-pivot-2026-12-06`  
**Git commit:** `ecbbf72`  

---

## 1. Executive Summary

StonkBOT will pivot from a "live AI trading experiment" website into a **proprietary market intelligence platform**, with the live Bot becoming proof of conviction rather than the primary product.

The core premise:

> StonkBOT reads the market. Then it trades it. This is what it sees right now.

The site front door becomes a **Market Analyzer** that produces an independent, explainable regime view. The Bot remains a secondary but highly visible layer that shows how the AI is positioned for that view.

---

## 2. Why This Pivot Now

- Bot performance has been disappointing (PF 0.323 over 447-trade window).
- A generic Bot-vs-market race card is no longer compelling enough to anchor the brand.
- A proprietary top-down analyzer is a defensible, broader product that can attract traders, analysts, and AI-curious investors.
- The domain `stonkbot.ai` can still work: the Bot becomes the *intelligent actor*, the analyzer becomes its *intelligence product*.

---

## 3. Product Positioning

**New tagline options (choose one):**
- StonkBOT — AI Market Intelligence, Live-Tested.
- Read the Market. Trade the Market. See the Market.
- The Bot Sees Markets. We Show You What It Sees.

**Brand promise:**
> A real-time, AI-driven market view you can't get on TradingView, Bloomberg, or CNN.

**The asymmetry:**
- TradingView has the best charts.
- Koyfin has the best fundamentals screener.
- CNN has Fear & Greed.
- **StonkBOT has a live AI that bets real money (paper) based on this view.**

The Bot is the moat. The analyzer is the product.

---

## 4. New Information Architecture

### 4.1 Primary Navigation

| Section | Purpose | Priority |
|---|---|---|
| **Radar** | Market regime + top-level signals | Primary — new home page |
| **Sectors** | Sector conviction heatmap + rotation | Primary |
| **Bot** | Live Bot positions, experiment status, performance | Secondary |
| **Screener** | Bottom-up watchlist/ranked opportunities | Secondary |
| **About** | Methodology, experiment rules, team | Tertiary |

### 4.2 Radar Page (new home page)

Hero layout, single-screen on desktop:

1. **StonkBOT Regime Radar** (center stage)
   - Regime state: Accumulate / Hold / Reduce / Defend
   - Risk Appetite Index: 0–100
   - Confidence: Low / Medium / High
   - Last updated timestamp
2. **Breadth & Macro Tiles**
   - % universe above 50/200 SMA
   - VIX / realized vol snapshot
   - Leading/lagging sector badges
   - Credit stress (HYG/LQD ratio)
3. **Bot Positioning Card**
   - Cash %
   - Number of positions
   - Average position size
   - One-line summary: "Bot is positioned for a defensive regime."
4. **TradingView chart embed**
   - Default: SPY or QQQ
   - User can switch symbol

### 4.3 Sectors Page

- **Sector Conviction Heatmap** — color by proprietary Sector Readiness Score
- **Sector Rotation Strip** — 20/60/120-day relative strength leaders
- **Sector Detail Cards** — top 3 stocks by Bot readiness in each sector
- **TradingView sector ETF chart** — e.g. XLK, XLF, XLE

### 4.4 Bot Page

Reframe from "Bot Performance" to **"The Live Experiment"**:

- Portfolio value, cash %, positions
- Median hold time, win rate, turnover
- Recent trades + rationale
- Performance vs. QQQ
- Link to full rules / EXPERIMENT.md

This page proves the analyzer is not theoretical.

### 4.5 Screener Page

- Watchlist ranked by readiness_score
- Filters: sector, tier, regime alignment
- Click into stock popup with TradingView chart
- Minimal, no 10-factor chip overload

---

## 5. The Analyzer: Proprietary Signal Design

### 5.1 Inputs (all from existing sources)

| Signal | Source | Update Frequency |
|---|---|---|
| Universe breadth (% above 20/50/200 SMA) | Alpaca SIP daily bars | Daily close |
| Sector relative strength | Alpaca SIP sector ETFs + universe | Daily close |
| Volatility regime | VIX, realized vol of SPY | Daily close |
| Credit stress | HYG/LQD (free Yahoo/Alpaca) | Daily close |
| Bot universe health | Average readiness_score of watchlist | Daily close |
| Bot positioning | Live Alpaca paper account | Every 5 min |
| Narrative/sentiment | X-search layer (existing) | Weekdays |

### 5.2 Output: StonkBOT Regime Radar

**Risk Appetite Index (0–100)**
Composite score from:
- Breadth (25%)
- Sector trend stability (20%)
- Volatility environment (20%)
- Credit stress (10%)
- Bot universe health (15%)
- Bot positioning (10%) — cash rising is a soft downweight

Weights are initial and should be tuned during shadow period.

**Regime states:**

| Regime | Risk Appetite Range | Bot Interpretation |
|---|---|---|
| Accumulate | 70–100 | Raise risk, deploy cash, favor leading sectors |
| Hold | 45–69 | Maintain positions, selective entries |
| Reduce | 25–44 | Trim weak positions, raise cash floor |
| Defend | 0–24 | Full defensive posture, stop new entries |

**Confidence level:**
- High: all component signals agree
- Medium: mixed but majority clear
- Low: conflicting signals, defer to Bot baseline rules

### 5.3 Output: Sector Conviction Score

For each sector:

```
sector_readiness = mean(readiness_score of Bot watchlist names in sector)
sector_momentum = RS vs SPY over 60 days
sector_breadth = % of sector names above 50 SMA
sector_volatility = normalized ATR trend

sector_conviction = 0.4 * sector_readiness
                  + 0.3 * sector_momentum
                  + 0.2 * sector_breadth
                  + 0.1 * (1 - sector_volatility)
```

Displayed as -100 to +100, mapped to a heatmap.

### 5.4 Output: Bot Control Knobs

The analyzer will eventually feed the Bot by adjusting *knobs*, not by picking stocks:

- `cash_floor` — minimum cash %
- `cash_ceiling` — maximum deployment %
- `entry_readiness_threshold` — tighten/loosen
- `max_sector_pct` — raise in Accumulate, lower in Defend
- `new_entry_allowed` — boolean hard gate

These are **not active until Phase 2** (see Section 7).

---

## 6. Site Visual Language

### 6.1 Tone
- Clean, institutional-trader feel.
- No flashing red/green arrows.
- No generic fear/greed meter.
- No "buy/sell" signals unless they reflect Bot actions.

### 6.2 Color System
- **Cyan:** StonkBOT identity, AI-generated insight
- **Green/Red:** only for actual P&L and Bot actions
- **Amber:** caution / mixed signals
- **Gray:** neutral / no edge

### 6.3 Charting
- Primary charts: **TradingView lightweight widget** (free, embed-only)
- Internal visualizations (heatmaps, gauges): custom SVG/Canvas

---

## 7. Implementation Phases

### Phase 0 — Shadow Mode (Weeks 1–4)
- Build `market_analyzer.py` standalone
- Output `market_regime.json` daily
- No frontend, no Bot integration
- Manual review of regime calls vs. market outcomes

### Phase 1 — Public Analyzer Page (Weeks 5–8)
- Build new `/radar` page (or replace home page behind feature flag)
- Expose regime, breadth, sectors, Bot positioning card
- Keep existing site live in parallel

### Phase 2 — Soft Bot Overlay (Weeks 9–16)
- Analyzer adjusts Bot knobs (cash floor, sector caps, entry threshold)
- Rigorously shadow-test: forward returns in each regime
- A/B against baseline Bot behavior

### Phase 3 — Full Revamp + Hard Gate (Weeks 17+)
- Replace homepage with Market Analyzer
- Analyzer can block new entries in Defend regime
- Launch new nav, new copy, new analytics tracking

---

## 8. File/Directory Plan

```
website/
  index.html               <- new Market Analyzer homepage (replaces old)
  bot.html                 <- new "Live Experiment" page
  sectors.html             <- new Sector Conviction page
  screener.html            <- refactored from current watchlist
  about.html               <- revised methodology
  css/
    analyzer.css           <- new visual system
  js/
    analyzer.js            <- regime rendering, charts
    regimeData.js          <- fetches market_regime.json
scripts/
  market_analyzer.py       <- core analyzer
  market_analyzer_test.py  <- unit/back tests
  generate_market_regime.py  <- cron driver
webroot/
  market_regime.json       <- daily analyzer output
  sector_conviction.json   <- sector scores
  sector_rotation.json     <- RS leaders/laggards
```

**Backup of old site:** committed at `ecbbf72`, tag `pre-market-analyzer-pivot-2026-12-06`.

---

## 9. Validation & Success Metrics

### Analyzer quality metrics
- Hit rate of regime calls (Deploy → positive forward Bot returns, Defend → avoided drawdown)
- Correlation between sector_conviction and next-month sector returns
- Stability: fewer than X regime flips per quarter

### Product metrics
- Time on new Radar page
- Return visitor rate
- Screener usage
- Bot page engagement (still important for credibility)

### Trading metrics
- Bot Sharpe / PF by regime
- Max drawdown in Defend vs. other regimes
- Cash utilization vs. opportunity quality

---

## 10. Risks & Mitigations

| Risk | Mitigation |
|---|---|
| Analyzer overfits to recent history | Rule-based first, no ML. Weights documented and frozen during shadow period. |
| Analyzer overrides Bot into worse performance | Shadow mode first; soft knobs before hard gate; kill switch. |
| Site becomes too complex | Launch one page at a time; keep mobile-first; test clutter. |
| Data cost spikes | Use existing Alpaca SIP; add HYG/LQD only if cheap. |
| Brand confusion | Copy explicitly positions Bot as the live proof layer. |

---

## 11. Open Decisions

1. Should the new Radar page replace the home page immediately, or launch as `/radar` first?
2. Which tagline do we commit to?
3. Do we keep "$100K real-money AI trading experiment" copy, or evolve it?
4. Should the analyzer start with the existing 20-symbol watchlist, or expand the universe first?
5. Do we build internal gauges, or rely on TradingView + custom heatmaps only?

---

## 12. Recommended Next Steps

1. **Approve this brief** (or mark edits).
2. **Create `scripts/market_analyzer.py`** — shadow-mode analyzer that writes `market_regime.json`.
3. **Build a one-page prototype** `/radar.html` that reads `market_regime.json` and renders the Regime Radar + Bot card.
4. **Run shadow mode for 2 weeks** before any public link or Bot integration.
5. **Decide on tagline + homepage strategy** once prototype is live.

---

## 13. Backup & Rollback

- **Git tag:** `pre-market-analyzer-pivot-2026-12-06`
- **Git commit:** `ecbbf72`
- To revert the entire workspace to pre-pivot state:
  ```bash
  git reset --hard pre-market-analyzer-pivot-2026-12-06
  ```
- Old website files remain in `website/` until explicitly overwritten.
