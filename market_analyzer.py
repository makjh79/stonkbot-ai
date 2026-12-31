#!/usr/bin/env python3
"""
STONK.AI Market Analyzer Engine
===============================
Top-down market intelligence layer. Runs independently of the live trading Bot,
produces a daily proprietary regime view, and writes JSON consumed by the site.

Outputs (webroot / dm_paper):
  - market_regime.json      Top-level radar + breadth + macro tiles
  - sector_conviction.json  Sector heatmap + rotation data

Signal sources:
  - Alpaca SIP daily bars for SPY, QQQ, sector ETFs, and watchlist universe
  - Live Bot sleeve state (cash, holdings, positions)
  - Watchlist readiness scores (existing pipeline output)

Design principles:
  - Rule-based, explainable, no ML overfitting.
  - Transparent weights; all component scores exposed in JSON.
  - Shadow-safe: this script only writes JSON. Trading integration happens later.

Author: Einstein
Date: 2026-12-06
"""

from __future__ import annotations

import csv
import io
import json
import logging

# Shared band/scoring utilities — single source of truth for label thresholds
from narrative_bands import get_band_label, band_config
import math
import os
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone, date
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)


def _load_dotenv(path: Path = Path("/opt/stonk-ai/.env")) -> None:
    """Backstop: read env file if key variables are not already exported."""
    try:
        if not path.exists():
            return
        needed = {"FRED_API_KEY", "ALPACA_API_KEY", "ALPACA_SECRET_KEY"}
        missing = {k for k in needed if not os.getenv(k)}
        if not missing:
            return
        content = path.read_text(encoding="utf-8")
        for line in content.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            if key in missing and val:
                os.environ[key] = val.strip()
                logger.info("Loaded %s from %s", key, path)
    except Exception as exc:
        logger.warning("Could not load %s: %s", path, exc)


_load_dotenv()

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SECTOR_ETFS = {
    "Technology": "XLK",
    "Financials": "XLF",
    "Healthcare": "XLV",
    "Consumer Discretionary": "XLY",
    "Communication Services": "XLC",
    "Industrials": "XLI",
    "Energy": "XLE",
    "Utilities": "XLU",
    "Real Estate": "XLRE",
    "Materials": "XLB",
    "Consumer Staples": "XLP",
}

# Market-wide breadth tickers (liquid S&P 500 names + RSP equal-weight proxy)
# Using a curated list avoids fragile web scraping. Coverage is reported in output.
SP500_BREADTH_SYMBOLS = [
    "AAPL", "MSFT", "AMZN", "NVDA", "GOOGL", "META", "TSLA", "BRK.B", "UNH", "JPM",
    "V", "JNJ", "XOM", "WMT", "MA", "PG", "CVX", "HD", "LLY", "ABBV",
    "MRK", "PEP", "KO", "BAC", "AVGO", "PFE", "CSCO", "TMO", "ABT", "DHR",
    "ACN", "NFLX", "ADBE", "WFC", "CRM", "TXN", "QCOM", "NEE", "PM", "RTX",
    "HON", "AMGN", "LOW", "UNP", "IBM", "LMT", "UPS", "SBUX", "MDT", "CAT",
    "GS", "BLK", "MS", "GE", "SPGI", "ISRG", "BKNG", "VRTX", "GILD", "ADP",
    "TJX", "C", "SYK", "ELV", "CB", "AXP", "INTC", "MU", "AMAT", "LRCX",
    "KLAC", "MRVL", "SNPS", "CDNS", "FTNT", "PANW", "CRWD", "ZS", "OKTA", "DDOG",
    "PLTR", "COF", "SCHW", "USB", "PNC", "TFC", "MET", "PRU", "AIG", "CI",
]

# Full S&P 500 constituent universe for breadth, loaded from a weekly-cached
# community CSV with the curated 90-name list above as the final fallback.
SP500_CONSTITUENTS_URL = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"
SP500_CACHE_PATH = Path("/opt/stonk-ai/.cache/sp500_constituents.json")
SP500_CACHE_MAX_AGE_DAYS = 7


def load_sp500_universe() -> List[str]:
    """
    Load the real S&P 500 constituent list (~503 tickers).
    Order of preference: fresh cache -> GitHub CSV (cached) -> stale cache -> curated 90-name list.
    Alpaca accepts the dot-format class tickers (BRK.B) used by the dataset.
    """
    # 1) Fresh cache
    try:
        if SP500_CACHE_PATH.exists():
            age_days = (time.time() - SP500_CACHE_PATH.stat().st_mtime) / 86400
            symbols = json.loads(SP500_CACHE_PATH.read_text(encoding="utf-8")).get("symbols", [])
            if symbols and age_days <= SP500_CACHE_MAX_AGE_DAYS:
                return symbols
    except Exception:
        pass

    # 2) Fetch fresh list from GitHub
    try:
        resp = requests.get(SP500_CONSTITUENTS_URL, timeout=20)
        if resp.status_code == 200:
            reader = csv.DictReader(io.StringIO(resp.text))
            symbols = sorted({row["Symbol"].strip() for row in reader if row.get("Symbol")})
            if len(symbols) >= 400:
                try:
                    SP500_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
                    SP500_CACHE_PATH.write_text(json.dumps({
                        "fetched_at": datetime.now(timezone.utc).isoformat(),
                        "symbols": symbols,
                    }), encoding="utf-8")
                except Exception as e:
                    logger.warning("Failed to cache S&P 500 constituents: %s", e)
                return symbols
            logger.warning("S&P 500 constituents CSV looked wrong (%d symbols); ignoring", len(symbols))
    except Exception as e:
        logger.warning("Failed to fetch S&P 500 constituents: %s", e)

    # 3) Stale cache
    try:
        if SP500_CACHE_PATH.exists():
            symbols = json.loads(SP500_CACHE_PATH.read_text(encoding="utf-8")).get("symbols", [])
            if symbols:
                logger.warning("Using stale S&P 500 cache (%d symbols)", len(symbols))
                return symbols
    except Exception:
        pass

    # 4) Static fallback
    logger.warning("Falling back to curated %d-name breadth universe", len(SP500_BREADTH_SYMBOLS))
    return list(SP500_BREADTH_SYMBOLS)

# Risk appetite weights (must sum to 1.0)
# Calibrated to align with professional sentiment gauges (CNN Fear & Greed, etc.)
# Components:
#   breadth          - price structure across market-wide S&P 500 universe
#   market_stress    - drawdown + short-term VIX futures
#   volatility       - real FRED VIX
#   credit           - real FRED HY OAS
#   options_fear     - Alpaca broad-equity options put/call ratio
#   safe_haven       - bond/SPY relative strength + yield curve slope
#   sector_trend     - leading sector relative strength
#   bot_universe     - watchlist readiness (capped at neutral below 50 SMA)
# VIX term structure is kept as a diagnostic tile only (0% weight) because contango
# is the normal state and would otherwise artificially inflate greed readings.
WEIGHT_BREADTH = 0.20
WEIGHT_SECTOR_TREND = 0.10
WEIGHT_VOLATILITY = 0.13
WEIGHT_CREDIT = 0.10
WEIGHT_MARKET_STRESS = 0.24
WEIGHT_OPTIONS_FEAR = 0.10
WEIGHT_SAFE_HAVEN = 0.08
WEIGHT_VIX_TERM = 0.00
WEIGHT_BOT_UNIVERSE = 0.05
WEIGHT_BOT_POSITIONING = 0.00

# Combined lens weights (must sum to 1.0 and match the 4-lens UI)
W_TREND_STRESS = WEIGHT_VOLATILITY + WEIGHT_MARKET_STRESS
W_BREADTH_LENS = WEIGHT_BREADTH + WEIGHT_SECTOR_TREND
W_CREDIT_RATES = WEIGHT_CREDIT + WEIGHT_SAFE_HAVEN
W_OPTIONS_SENTIMENT = WEIGHT_OPTIONS_FEAR + WEIGHT_BOT_UNIVERSE

SAFE_HAVEN_SYMBOLS = ["TLT", "SPY"]
BROAD_OPTIONS_SYMBOLS = ["SPY", "QQQ", "IWM"]  # macro equity ETFs, avoid sector-hedge skew



# Regime thresholds on 0-100 Fear & Greed Index (contrarian mapping)
# Low FGI = extreme fear -> Accumulate; high FGI = extreme greed -> Defend
# Regime thresholds aligned to the gauge zones shown on the site.
# 0-25 Extreme Fear / 25-40 Fear / 40-60 Neutral/Caution / 60-80 Greed / 80-100 Extreme Greed.
REGIME_ACCUMULATE_MAX = 25
REGIME_HOLD_MAX = 40
REGIME_REDUCE_MAX = 60
REGIME_DEFEND_MAX = 80

# VIX proxy: VIXY ETF (VIX index not available on Alpaca)
VIX_PROXY_SYMBOL = "VIXY"
VIX3M_PROXY_SYMBOL = "VIXM"  # mid-term VIX futures proxy
CREDIT_PAIR = ("HYG", "LQD")
ROTATION_PAIRS = (
    ("QQQ", "RSP"),      # growth vs equal-weight
    ("XLY", "XLP"),      # cyclicals vs defensives
    ("HYG", "LQD"),      # high-yield vs investment-grade credit
    ("GLD", "TLT"),      # gold vs long-duration Treasuries
)

# ---------------------------------------------------------------------------
# New regime-engine configuration (2026-12-09)
# Trend/volatility/breadth regime machine — replaces FGI as primary macro filter.
# ---------------------------------------------------------------------------
# Unified FGI + Bot Regime weights (2026-12-16).
# FGI is the single 0-100 market sentiment score. Bot Regime derives from it.
REGIME_WEIGHT_TREND = 0.25
REGIME_WEIGHT_BREADTH = 0.25
REGIME_WEIGHT_VOL_CREDIT = 0.20
REGIME_WEIGHT_SENTIMENT = 0.15
REGIME_WEIGHT_FUNDAMENTALS = 0.15

# Standard Fear & Greed zones (matches the site gauge and methodology).
FGI_EXTREME_FEAR_MAX = 20
FGI_FEAR_MAX = 40
FGI_NEUTRAL_MAX = 60
FGI_GREED_MAX = 80

# Bot Regime confirmation settings.
REGIME_PERSISTENCE_DAYS = 2          # consecutive days in zone before Bot stance confirms
REGIME_CRASH_VIX_LEVEL = 30.0        # VIX spike -> immediate Defensive override
REGIME_CRASH_VIX_TERM_MAX = 1.05     # VIX / VIX3M

REGIME_EXPOSURE_TARGETS = {
    "Aggressive Accumulate": 0.90,
    "Accumulate": 0.70,
    "Caution / Hold": 0.50,
    "Trim": 0.50,
    "Defensive": 0.20,
}

# Legacy thresholds kept for reference; not used by the unified model.
# (Old engine: Risk-On >=70, Caution >=50, Recovery >=30, Defensive <30.)
REGIME_THRESHOLD_RISK_ON = 70
REGIME_THRESHOLD_CAUTION = 50
REGIME_THRESHOLD_RECOVERY = 30

# Paths
WORKSPACE = Path(__file__).parent.resolve()
OPT_STONK_AI = Path("/opt/stonk-ai")


def find_config() -> Dict:
    """Load Alpaca config from known locations or env."""
    paths = [
        OPT_STONK_AI / "alpaca_config.json",
        WORKSPACE / "alpaca_config.json",
        Path("/var/www/hedge-fund-website/alpaca_config.json"),
    ]
    for p in paths:
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception as e:
                logger.warning("Could not load %s: %s", p, e)
    return {
        "api_key": os.getenv("ALPACA_API_KEY"),
        "api_secret": os.getenv("ALPACA_SECRET_KEY"),
        "base_url": os.getenv("ALPACA_BASE_URL", "https://paper-api.alpaca.markets"),
        "data_url": os.getenv("ALPACA_DATA_URL", "https://data.alpaca.markets"),
    }


def alpaca_headers(cfg: Dict) -> Dict:
    return {
        "APCA-API-KEY-ID": cfg["api_key"],
        "APCA-API-SECRET-KEY": cfg["api_secret"],
        "Accept": "application/json",
    }


def atomic_write_json(path: Path, data: Dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    tmp.replace(path)

# ---------------------------------------------------------------------------
# FMP integration helpers
# ---------------------------------------------------------------------------

def load_fmp_cache() -> Dict:
    """Load local FMP cache if available."""
    cache_path = OPT_STONK_AI / "data" / "fmp_cache.json"
    if not cache_path.exists():
        return {}
    try:
        return json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("Failed to read FMP cache: %s", e)
        return {}


def _fmp_list(cache: Dict, symbol: str, endpoint: str) -> List[Dict]:
    key = f"{symbol}:{endpoint}"
    entry = cache.get(key)
    if not entry:
        return []
    data = entry.get("data") or []
    return data if isinstance(data, list) else [data]


def _safe_float(value, default=None):
    try:
        if value is None or value == "":
            return default
        v = float(value)
        if math.isnan(v) or math.isinf(v):
            return default
        return v
    except (TypeError, ValueError):
        return default


def compute_fmp_fundamental_breadth(cache: Dict, symbols: List[str]) -> Dict:
    """Aggregate fundamental health from FMP cache for the breadth list.

    Scores:
      - YoY revenue growth > 0
      - YoY EPS growth > 0
      - TTM FCF > 0
      - Debt/equity < 1.0 (solvency)
      - Current ratio > 1.0 (liquidity)
    Higher breadth = stronger corporate health = greed tilt.
    """
    counts = {"revenue_growth": 0, "eps_growth": 0, "fcf_positive": 0, "low_debt": 0, "current_ratio": 0}
    totals = {"revenue_growth": 0, "eps_growth": 0, "fcf_positive": 0, "low_debt": 0, "current_ratio": 0}
    symbol_scores = []

    for sym in symbols:
        income = _fmp_list(cache, sym, "income-statement-quarter-4")
        growth = _fmp_list(cache, sym, "financial-growth-quarter-4")
        metrics = cache.get(f"{sym}:key-metrics-ttm", {}).get("data") or {}
        balance = _fmp_list(cache, sym, "balance-sheet-quarter-1")
        cashflow = _fmp_list(cache, sym, "cash-flow-quarter-1")

        rev_growth = None
        if growth and len(growth) >= 1:
            rev_growth = _safe_float(growth[0].get("revenueGrowth"))
        if rev_growth is None and len(income) >= 2:
            rev_growth = _safe_float(income[0].get("revenue", 0)) / _safe_float(income[1].get("revenue", 1)) - 1

        eps_growth = None
        if growth and len(growth) >= 1:
            eps_growth = _safe_float(growth[0].get("epsGrowth"))
        if eps_growth is None and len(income) >= 2:
            eps_growth = _safe_float(income[0].get("eps", 0)) / _safe_float(income[1].get("eps", 1)) - 1

        fcf = None
        fcf_ps = _safe_float(metrics.get("freeCashFlowPerShare"))
        shares = _safe_float(metrics.get("weightedAverageShsOut"))
        if fcf_ps is not None and shares is not None:
            fcf = fcf_ps * shares
        if fcf is None and cashflow:
            fcf = _safe_float(cashflow[0].get("freeCashFlow"))

        debt_equity = None
        current_ratio = None
        if balance:
            total_debt = _safe_float(balance[0].get("totalDebt"))
            equity = _safe_float(balance[0].get("totalStockholdersEquity"))
            if total_debt is not None and equity:
                debt_equity = total_debt / equity
            current_assets = _safe_float(balance[0].get("totalCurrentAssets"))
            current_liab = _safe_float(balance[0].get("totalCurrentLiabilities"))
            if current_assets is not None and current_liab:
                current_ratio = current_assets / current_liab

        field_map = {"revenue_growth": rev_growth, "eps_growth": eps_growth, "fcf_positive": fcf, "low_debt": debt_equity, "current_ratio": current_ratio}
        checks = {
            "revenue_growth": rev_growth is not None and rev_growth > 0,
            "eps_growth": eps_growth is not None and eps_growth > 0,
            "fcf_positive": fcf is not None and fcf > 0,
            "low_debt": debt_equity is not None and debt_equity < 1.0,
            "current_ratio": current_ratio is not None and current_ratio > 1.0,
        }
        for k, ok in checks.items():
            if field_map[k] is not None:
                totals[k] += 1
                counts[k] += int(ok)

        available = [v for v in field_map.values() if v is not None]
        if available:
            mini = sum(int(checks[k]) for k in field_map if field_map[k] is not None)
            symbol_scores.append(mini / len(available) * 100)

    aggregate = {}
    for k in counts:
        aggregate[k] = round(counts[k] / totals[k] * 100, 2) if totals[k] else None

    overall = round(sum(symbol_scores) / len(symbol_scores), 2) if symbol_scores else 50.0

    return {
        "overall_score": overall,
        "coverage": {"symbols": len(symbols), "with_data": len(symbol_scores)},
        "aggregate": aggregate,
        "totals": totals,
        "counts": counts,
    }


def compute_fmp_earnings_momentum(cache: Dict, symbols: List[str]) -> Dict:
    """Aggregate analyst estimate revisions and earnings surprise trend.

    Uses FMP analyst-estimates (annual) and earnings-surprises if present.
    Improving forward estimates = greed; cuts / misses = fear.
    """
    eps_width_scores = []
    revenue_coverage_scores = []
    surprise_scores = []
    analyst_counts = []

    for sym in symbols:
        est = cache.get(f"{sym}:analyst-estimates", {}).get("data")
        if est:
            eps_low = _safe_float(est.get("epsLow"), 0)
            eps_high = _safe_float(est.get("epsHigh"), 0)
            eps_avg = _safe_float(est.get("epsAvg"), 0)
            num_eps = int(_safe_float(est.get("numAnalystsEps"), 0) or 0)
            num_rev = int(_safe_float(est.get("numAnalystsRevenue"), 0) or 0)
            if eps_avg and eps_avg != 0:
                width = abs((eps_high - eps_low) / eps_avg)
                eps_width_scores.append(max(0, min(100, 100 - width * 50)))
            if num_eps:
                analyst_counts.append(min(num_eps, 30) / 30 * 100)
            if num_rev:
                analyst_counts.append(min(num_rev, 30) / 30 * 100)
            rev_avg = _safe_float(est.get("revenueAvg"))
            if rev_avg is not None and rev_avg > 0:
                revenue_coverage_scores.append(100.0)

        surprises = _fmp_list(cache, sym, "earnings-surprises")
        if surprises:
            beats = 0
            total = 0
            for sur in surprises[:4]:
                actual = _safe_float(sur.get("actualEarningResult"))
                estimate = _safe_float(sur.get("estimatedEarning"))
                if actual is None or estimate is None:
                    continue
                total += 1
                if estimate != 0 and actual > estimate:
                    beats += 1
            if total:
                surprise_scores.append(beats / total * 100)

    def avg_or_50(vals):
        return round(sum(vals) / len(vals), 2) if vals else 50.0

    eps_score = avg_or_50(eps_width_scores)
    rev_score = avg_or_50(revenue_coverage_scores)
    surprise_score = avg_or_50(surprise_scores)
    analyst_breadth = avg_or_50(analyst_counts)

    overall = round(
        eps_score * 0.40 + rev_score * 0.30 + surprise_score * 0.20 + analyst_breadth * 0.10, 2
    )

    return {
        "overall_score": overall,
        "eps_revision_score": eps_score,
        "revenue_revision_score": rev_score,
        "earnings_surprise_score": surprise_score,
        "analyst_breadth_score": analyst_breadth,
        "coverage": {
            "estimates": len(eps_width_scores),
            "surprises": len(surprise_scores),
        },
    }


def compute_fmp_credit_quality(cache: Dict, symbols: List[str]) -> Dict:
    """Aggregate balance-sheet stress from FMP cache as a credit overlay.

    Combines debt/equity, current ratio, and interest coverage (EBIT / interest expense).
    Higher score = healthier balance sheets = greed tilt (less macro credit fear).
    """
    scores = []
    leverage_list = []
    coverage_list = []
    liquidity_list = []

    for sym in symbols:
        balance = _fmp_list(cache, sym, "balance-sheet-quarter-1")
        income = _fmp_list(cache, sym, "income-statement-quarter-4")

        if not balance:
            continue

        total_debt = _safe_float(balance[0].get("totalDebt"), 0)
        equity = _safe_float(balance[0].get("totalStockholdersEquity"), 0)
        current_assets = _safe_float(balance[0].get("totalCurrentAssets"))
        current_liab = _safe_float(balance[0].get("totalCurrentLiabilities"))

        leverage = None
        if total_debt is not None and equity and equity > 0:
            leverage = total_debt / equity

        liquidity = None
        if current_assets is not None and current_liab is not None and current_liab > 0:
            liquidity = current_assets / current_liab

        interest_coverage = None
        if income:
            ebit = _safe_float(income[0].get("operatingIncome"))
            interest = _safe_float(income[0].get("interestExpense"), 0)
            if ebit is not None and interest is not None and interest < 0:
                interest_coverage = abs(ebit / interest)

        mini_scores = []
        if leverage is not None:
            leverage_list.append(leverage)
            if leverage < 0.5:
                mini_scores.append(100)
            elif leverage < 1.0:
                mini_scores.append(75)
            elif leverage < 2.0:
                mini_scores.append(50)
            else:
                mini_scores.append(25)
        if liquidity is not None:
            liquidity_list.append(liquidity)
            if liquidity > 2.0:
                mini_scores.append(100)
            elif liquidity > 1.5:
                mini_scores.append(75)
            elif liquidity > 1.0:
                mini_scores.append(50)
            else:
                mini_scores.append(25)
        if interest_coverage is not None:
            coverage_list.append(interest_coverage)
            if interest_coverage > 8:
                mini_scores.append(100)
            elif interest_coverage > 4:
                mini_scores.append(75)
            elif interest_coverage > 2:
                mini_scores.append(50)
            else:
                mini_scores.append(25)

        if mini_scores:
            scores.append(sum(mini_scores) / len(mini_scores))

    overall = round(sum(scores) / len(scores), 2) if scores else 50.0
    return {
        "overall_score": overall,
        "coverage": {"symbols": len(symbols), "with_data": len(scores)},
        "medians": {
            "debt_equity": round(sorted(leverage_list)[len(leverage_list)//2], 2) if leverage_list else None,
            "current_ratio": round(sorted(liquidity_list)[len(liquidity_list)//2], 2) if liquidity_list else None,
            "interest_coverage": round(sorted(coverage_list)[len(coverage_list)//2], 2) if coverage_list else None,
        },
    }


def fetch_daily_bars(
    symbols: List[str],
    cfg: Dict,
    days: int = 330,
    max_retries: int = 2,
) -> Dict[str, List[Dict]]:
    """
    Fetch historical daily bars for a list of symbols.
    Always fetches SPY, QQQ, VIXY and credit pair regardless of input list.
    Returns {symbol: [bar, ...]} sorted ascending by timestamp.
    Retries missing core symbols individually to handle Alpaca batch flakiness.

    The analyzer is designed to run on finalized daily closes. We drop any bar
    whose timestamp matches the current incomplete trading day so live
    pre-market or intraday reruns cannot contaminate the regime calculation.
    """
    if not symbols:
        return {}
    headers = alpaca_headers(cfg)
    data_url = cfg.get("data_url", "https://data.alpaca.markets").rstrip("/")
    url = f"{data_url}/v2/stocks/bars"

    end = datetime.now(timezone.utc) - timedelta(hours=1)
    start = end - timedelta(days=days + 10)

    # Anchor symbols must always be present
    anchor_symbols = {"SPY", "QQQ", VIX_PROXY_SYMBOL, CREDIT_PAIR[0], CREDIT_PAIR[1]}
    symbols = list(set(symbols) | anchor_symbols)

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def fetch_batch(batch: List[str]) -> Dict[str, List[Dict]]:
        base_params = {
            "symbols": ",".join(batch),
            "timeframe": "1Day",
            "start": start.strftime("%Y-%m-%d"),
            "end": end.strftime("%Y-%m-%d"),
            "limit": 1000,
            "feed": "sip",
            "adjustment": "all",
        }
        out: Dict[str, List[Dict]] = {}
        page_token = None
        # Follow pagination: multi-symbol responses cap at `limit` total bars per
        # page, so a 100-symbol batch spans many pages. Skipping pages silently
        # dropped most symbols (the historical "batch flakiness").
        for _ in range(200):
            params = dict(base_params)
            if page_token:
                params["page_token"] = page_token
            try:
                resp = requests.get(url, params=params, headers=headers, timeout=30)
                if resp.status_code != 200:
                    logger.warning("Bars HTTP %s: %s", resp.status_code, resp.text[:200])
                    break
                data = resp.json()
                for sym, series in (data.get("bars", {}) or {}).items():
                    if isinstance(series, list) and series:
                        out.setdefault(sym, []).extend(series)
                page_token = data.get("next_page_token")
                if not page_token:
                    break
            except Exception as e:
                logger.warning("Daily bars batch error: %s", e)
                break
        finalized_out: Dict[str, List[Dict]] = {}
        for sym, series in out.items():
            # Drop today's incomplete bar if market is still open.
            finalized = [b for b in series if not b.get("t", "").startswith(today_str)]
            if finalized:
                finalized_out[sym] = sorted(finalized, key=lambda b: b.get("t", ""))
        return finalized_out

    result: Dict[str, List[Dict]] = {}
    BATCH = 100

    # Initial batch fetch
    for i in range(0, len(symbols), BATCH):
        batch = symbols[i : i + BATCH]
        fetched = fetch_batch(batch)
        result.update(fetched)

    # Retry missing core symbols individually. NOTE: the breadth universe is
    # deliberately excluded — a missing breadth name simply shrinks the reported
    # universe instead of triggering hundreds of single-symbol retries.
    core_symbols = ["SPY", "QQQ", VIX_PROXY_SYMBOL, CREDIT_PAIR[0], CREDIT_PAIR[1], "RSP"] + list(SECTOR_ETFS.values()) + SAFE_HAVEN_SYMBOLS + BROAD_OPTIONS_SYMBOLS
    for _ in range(max_retries):
        missing = [s for s in core_symbols if s in symbols and s not in result]
        if not missing:
            break
        logger.info("Retrying %d missing core symbols individually", len(missing))
        for sym in missing:
            fetched = fetch_batch([sym])
            result.update(fetched)

    # Retry any symbol with insufficient history (Alpaca sometimes truncates batch responses).
    # Capped: recent IPOs legitimately have <100 bars, so don't burn hundreds of
    # single-symbol requests on a 500-name universe.
    for _ in range(max_retries):
        short = [s for s in symbols if s in result and len(result[s]) < 100][:40]
        if not short:
            break
        logger.info("Retrying %d symbols with short bar history individually", len(short))
        for sym in short:
            fetched = fetch_batch([sym])
            if sym in fetched and len(fetched[sym]) >= len(result.get(sym, [])):
                result[sym] = fetched[sym]

    # Validate critical inputs
    critical = {"SPY", "QQQ", CREDIT_PAIR[0], CREDIT_PAIR[1]}
    missing_critical = critical - set(result.keys())
    if missing_critical:
        logger.error("Critical market data missing after retries: %s", missing_critical)
        raise RuntimeError(f"Missing critical market data: {missing_critical}")

    return result


def sma(values: List[float], window: int) -> Optional[float]:
    if len(values) < window:
        return None
    return sum(values[-window:]) / window


def compute_breadth(bars: Dict[str, List[Dict]], watchlist_symbols: List[str]) -> Dict:
    """
    Compute market breadth metrics for the Bot's watchlist universe.
    """
    ma_windows = {"sma20": 20, "sma50": 50, "sma200": 200}
    counts = {k: {"above": 0, "total": 0} for k in ma_windows}

    universe = list(set(watchlist_symbols) & set(bars.keys()))
    for sym in universe:
        closes = [b["c"] for b in bars[sym] if b.get("c")]
        if len(closes) < 20:
            continue
        for name, window in ma_windows.items():
            if name == "sma200" and len(closes) < 120:
                continue
            if len(closes) >= window:
                counts[name]["total"] += 1
                if closes[-1] > sma(closes, window):
                    counts[name]["above"] += 1

    breadth = {}
    for name, c in counts.items():
        pct = (c["above"] / c["total"] * 100) if c["total"] else 0.0
        # Linear scoring: 0% = 0, 50% = 50, 100% = 100
        breadth[name] = {
            "above": c["above"],
            "total": c["total"],
            "pct": round(pct, 2),
            "score": round(pct, 2),
        }

    # Overall breadth score: intermediate trend dominates
    # 50-day and 200-day together = 70%, 20-day = 30%
    scores = []
    weights_map = {"sma20": 0.30, "sma50": 0.40, "sma200": 0.30}
    overall = 0.0
    total_w = 0.0
    for k, w in weights_map.items():
        if breadth[k]["total"] > 0:
            overall += breadth[k]["score"] * w
            total_w += w
    breadth["overall_score"] = round(overall / total_w, 2) if total_w else 50.0
    return breadth


def compute_market_breadth(bars: Dict[str, List[Dict]], watchlist_symbols: List[str], universe_symbols: Optional[List[str]] = None) -> Dict:
    """
    Compute market-wide breadth from the S&P 500 constituent universe plus RSP equal-weight proxy.
    Combines:
      - % of available S&P 500 names above 20/50/200-day SMAs
      - Equal-weight vs cap-weight S&P 500 proxy (RSP vs SPY 20-day return spread)
    Higher score = broader participation = greed; lower = narrowing breadth = fear.
    """
    ma_windows = {"sma20": 20, "sma50": 50, "sma200": 200}
    counts = {k: {"above": 0, "total": 0} for k in ma_windows}

    universe = list(set(universe_symbols or SP500_BREADTH_SYMBOLS) & set(bars.keys()))
    for sym in universe:
        closes = [b["c"] for b in bars[sym] if b.get("c")]
        if len(closes) < 20:
            continue
        for name, window in ma_windows.items():
            if name == "sma200" and len(closes) < 120:
                continue
            if len(closes) >= window:
                counts[name]["total"] += 1
                if closes[-1] > sma(closes, window):
                    counts[name]["above"] += 1

    breadth = {}
    for name, c in counts.items():
        pct = (c["above"] / c["total"] * 100) if c["total"] else 0.0
        breadth[name] = {
            "above": c["above"],
            "total": c["total"],
            "pct": round(pct, 2),
            "score": round(pct, 2),
        }

    rsp_return = None
    spy_return = None
    if "RSP" in bars and len(bars["RSP"]) >= 21 and "SPY" in bars and len(bars["SPY"]) >= 21:
        rsp_return = (bars["RSP"][-1]["c"] / bars["RSP"][-21]["c"] - 1) * 100
        spy_return = (bars["SPY"][-1]["c"] / bars["SPY"][-21]["c"] - 1) * 100

    if rsp_return is not None and spy_return is not None:
        spread = rsp_return - spy_return
        if spread >= 2:
            equal_weight_score = 80.0
        elif spread >= 0.5:
            equal_weight_score = 65.0
        elif spread >= -0.5:
            equal_weight_score = 50.0
        elif spread >= -2:
            equal_weight_score = 35.0
        else:
            equal_weight_score = 20.0
    else:
        spread = None
        equal_weight_score = 50.0

    total_w = 0.0
    overall = 0.0
    weights_map = {"sma20": 0.25, "sma50": 0.45, "sma200": 0.30}
    for k, w in weights_map.items():
        if breadth[k]["total"] > 0:
            overall += breadth[k]["score"] * w
            total_w += w
    sma_part = overall / total_w if total_w else 50.0
    overall_score = (sma_part * 0.70) + (equal_weight_score * 0.30)

    breadth["overall_score"] = round(max(0, min(100, overall_score)), 2)
    breadth["equal_weight_spread_pct"] = round(spread, 2) if spread is not None else None
    breadth["equal_weight_score"] = equal_weight_score
    breadth["universe_size"] = len(universe)
    breadth["universe_source"] = "sp500_constituents_plus_rsp" if universe_symbols else "sp500_curated_plus_rsp"
    breadth["watchlist"] = compute_watchlist_breadth(bars, watchlist_symbols)
    return breadth


def compute_internal_breadth(bars: Dict[str, List[Dict]], output_dir: Optional[Path] = None, universe_symbols: Optional[List[str]] = None) -> Dict:
    """
    Internal breadth for the new regime engine: % of the S&P 500 constituent
    universe trading above its 50-day and 200-day EMA. Tactical participation
    (50 EMA) and structural health (200 EMA) with no RSP equal-weight overlay.

    If output_dir is provided, we read a persisted breadth history to compute
    the 5-day change in 50-EMA participation for Recovery Thrust detection.
    """
    windows = {"ema50": 50, "ema200": 200}
    counts = {k: {"above": 0, "total": 0} for k in windows}

    universe = list(set(universe_symbols or SP500_BREADTH_SYMBOLS) & set(bars.keys()))
    for sym in universe:
        closes = [b["c"] for b in bars[sym] if b.get("c")]
        if len(closes) < 20:
            continue
        for name, window in windows.items():
            if name == "ema200" and len(closes) < 120:
                continue
            if len(closes) >= window:
                ema = _ema(closes, window)
                if ema is None:
                    continue
                counts[name]["total"] += 1
                if closes[-1] > ema:
                    counts[name]["above"] += 1

    breadth = {}
    for name, c in counts.items():
        pct = (c["above"] / c["total"] * 100) if c["total"] else 0.0
        breadth[name] = {
            "above": c["above"],
            "total": c["total"],
            "pct": round(pct, 2),
            "score": round(pct, 2),
        }

    # Add 5-day change in 50-EMA participation to power Recovery Thrust detection
    current_ema50_pct = breadth.get("ema50", {}).get("pct", 0.0)
    ema50_change_5d: Optional[float] = None
    if output_dir is not None:
        hist_path = output_dir / "internal_breadth_history.json"
        try:
            history = json.loads(hist_path.read_text(encoding="utf-8")) if hist_path.exists() else []
            if not isinstance(history, list):
                history = []
        except Exception:
            history = []
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        # Upsert by trading date so multiple runs per day don't inflate the 5-day lookback.
        history = [h for h in history if h.get("date") != today]
        history.append({
            "date": today,
            "ema50_pct": current_ema50_pct,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        history = history[-365:]
        try:
            tmp_path = hist_path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(history, indent=2), encoding="utf-8")
            tmp_path.replace(hist_path)
        except Exception as e:
            logger.warning("Failed to write internal breadth history: %s", e)
        ema50_series = [h.get("ema50_pct") for h in history if h.get("ema50_pct") is not None]
        if len(ema50_series) >= 5:
            ema50_change_5d = ema50_series[-1] - ema50_series[-5]
    breadth["ema50"]["change_5d"] = round(ema50_change_5d, 2) if ema50_change_5d is not None else None

    extras = _compute_advance_decline_and_highs_lows(bars, universe_symbols=universe)
    breadth["advances"] = extras["advances"]
    breadth["declines"] = extras["declines"]
    breadth["mcClellan_oscillator"] = extras["mcClellan_oscillator"]
    breadth["new_highs"] = extras["new_highs"]
    breadth["new_lows"] = extras["new_lows"]
    breadth["new_highs_pct"] = extras["new_highs_pct"]
    breadth["new_lows_pct"] = extras["new_lows_pct"]

    # 50 EMA = tactical participation 60%, 200 EMA = structural health 40%
    total_w = 0.0
    overall = 0.0
    weights_map = {"ema50": 0.60, "ema200": 0.40}
    for k, w in weights_map.items():
        if breadth[k]["total"] > 0:
            overall += breadth[k]["score"] * w
            total_w += w
    ema_score = overall / total_w if total_w else 50.0

    # Blend in McClellan oscillator (25%) and 52-week highs/lows breadth (25%).
    mc = extras["mcClellan_oscillator"] or 0.0
    mc_clamped = max(-200, min(200, mc))
    mc_score = 50.0 + (mc_clamped / 200.0) * 25.0

    nh = extras["new_highs"]
    nl = extras["new_lows"]
    total_nh_nl = max((nh or 0) + (nl or 0), 1)
    nh_nl_score = 50.0 + 50.0 * (((nh or 0) - (nl or 0)) / total_nh_nl)

    overall_score = (0.50 * ema_score) + (0.25 * mc_score) + (0.25 * nh_nl_score)

    breadth["overall_score"] = round(max(0, min(100, overall_score)), 2)
    breadth["sub_scores"] = {
        "ema": round(ema_score, 2),
        "mcClellan": round(mc_score, 2),
        "new_highs_lows": round(nh_nl_score, 2),
    }
    breadth["universe_size"] = len(universe)
    return breadth


def _ema(values: List[float], span: int) -> float:
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1)
    ema = values[0]
    for v in values[1:]:
        ema = alpha * v + (1 - alpha) * ema
    return ema


def _daily_returns(prices: List[float]) -> List[float]:
    return [prices[i] / prices[i - 1] - 1 for i in range(1, len(prices))]


def _compute_advance_decline_and_highs_lows(
    bars: Dict[str, List[Dict]],
    universe_symbols: Optional[List[str]],
    min_bars: int = 252,
) -> Dict:
    """
    Compute next-day advance/decline counts and 52-week highs/lows for a universe.
    Uses 252 trading days as a proxy for a 52-week lookback.
    """
    universe = [s for s in (universe_symbols or []) if s in bars]
    advances = declines = 0
    new_highs = new_lows = 0
    total = 0
    for sym in universe:
        closes = [b["c"] for b in bars[sym] if b.get("c")]
        if len(closes) < 2:
            continue
        total += 1
        prev = closes[-2]
        last = closes[-1]
        if last > prev:
            advances += 1
        elif last < prev:
            declines += 1
        window = closes[-min_bars:] if len(closes) >= min_bars else closes
        high_52w = max(window)
        low_52w = min(window)
        if last >= high_52w:
            new_highs += 1
        elif last <= low_52w:
            new_lows += 1
    return {
        "advances": advances,
        "declines": declines,
        "new_highs": new_highs,
        "new_lows": new_lows,
        "total": total,
        "advance_decline_line": advances - declines,
        "mcClellan_oscillator": round((advances - declines), 2),
        "new_highs_pct": round((new_highs / total) * 100, 2) if total else 0.0,
        "new_lows_pct": round((new_lows / total) * 100, 2) if total else 0.0,
    }


def compute_macro_snapshot(
    bars: Dict[str, List[Dict]],
    fmp_cache: Dict,
    fmp_earnings_momentum: Dict,
    fred_key: Optional[str] = None,
    universe_symbols: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Macro snapshot indicators for the Market Radar page.
    Computes a mix of breadth, cross-asset, sentiment, and earnings momentum
    using only data already loaded for the main analysis. Returns a compact dict
    that the UI can render as a strip of headline tiles.
    """
    if universe_symbols is None:
        universe_symbols = list(bars.keys())

    # Build per-date closes for advance/decline analysis.
    date_closes: Dict[str, Dict[str, float]] = {}
    for sym in universe_symbols:
        for bar in bars.get(sym, []):
            c = bar.get("c")
            date = bar.get("t", "")[:10]
            if c is not None and date:
                date_closes.setdefault(date, {})[sym] = c
    sorted_dates = sorted(date_closes.keys())

    # Advance/Decline line + McClellan Oscillator (19 EMA - 39 EMA of net advances).
    net_advances: List[float] = []
    ad_line = 0.0
    ad_series = []
    for i, d in enumerate(sorted_dates):
        if i == 0:
            continue
        prev_closes = date_closes[sorted_dates[i - 1]]
        curr_closes = date_closes[d]
        advances = declines = 0
        for sym, curr_close in curr_closes.items():
            prev_close = prev_closes.get(sym)
            if prev_close is None:
                continue
            if curr_close > prev_close:
                advances += 1
            elif curr_close < prev_close:
                declines += 1
        net = advances - declines
        net_advances.append(float(net))
        ad_line += net
        ad_series.append(
            {
                "date": d,
                "net": net,
                "advances": advances,
                "declines": declines,
                "advance_decline_line": round(ad_line, 2),
            }
        )

    mc_oscillator: Optional[float] = None
    if len(net_advances) >= 39:
        mc_oscillator = round(_ema(net_advances[-39:], 19) - _ema(net_advances[-39:], 39), 2)

    # 52-week highs / lows using the shared helper (consistent with Internal Breadth lens).
    extras = _compute_advance_decline_and_highs_lows(bars, universe_symbols=universe_symbols)
    new_highs = extras["new_highs"]
    new_lows = extras["new_lows"]
    with_data = extras["total"]

    # SPY vs TLT 60-day correlation.
    spy_tlt_corr: Optional[float] = None
    spy_bars = bars.get("SPY", [])
    tlt_bars = bars.get("TLT", [])
    if len(spy_bars) >= 61 and len(tlt_bars) >= 61:
        spy_prices = [b["c"] for b in spy_bars[-61:]]
        tlt_prices = [b["c"] for b in tlt_bars[-61:]]
        spy_rets = _daily_returns(spy_prices)
        tlt_rets = _daily_returns(tlt_prices)
        n = len(spy_rets)
        if n >= 20:
            mx = sum(spy_rets) / n
            my = sum(tlt_rets) / n
            sx = (sum((x - mx) ** 2 for x in spy_rets) / n) ** 0.5
            sy = (sum((y - my) ** 2 for y in tlt_rets) / n) ** 0.5
            if sx and sy:
                cov = sum((spy_rets[i] - mx) * (tlt_rets[i] - my) for i in range(n)) / n
                spy_tlt_corr = round(cov / (sx * sy), 2)

    # Credit stress: HYG/LQD ratio 20-day change.
    hyg_lqd_change: Optional[float] = None
    hyg_bars = bars.get("HYG", [])
    lqd_bars = bars.get("LQD", [])
    if len(hyg_bars) >= 21 and len(lqd_bars) >= 21:
        curr_ratio = hyg_bars[-1]["c"] / lqd_bars[-1]["c"]
        prev_ratio = hyg_bars[-21]["c"] / lqd_bars[-21]["c"]
        if prev_ratio:
            hyg_lqd_change = round((curr_ratio / prev_ratio - 1) * 100, 2)

    # Consumer sentiment (UMCSENT) from FRED.
    umcsent: Optional[Dict] = None
    if fred_key:
        obs = fetch_fred_series("UMCSENT", fred_key)
        if obs:
            umcsent = {"value": obs["value"], "date": obs["date"]}

    # Earnings momentum already computed; pass it through to avoid duplication.
    earnings_momentum_summary = {
        "overall_score": fmp_earnings_momentum.get("overall_score"),
        "earnings_surprise_score": fmp_earnings_momentum.get("earnings_surprise_score"),
        "eps_revision_score": fmp_earnings_momentum.get("eps_revision_score"),
        "revenue_revision_score": fmp_earnings_momentum.get("revenue_revision_score"),
        "coverage": fmp_earnings_momentum.get("coverage"),
    }

    return {
        "advance_decline_line": ad_series[-1]["advance_decline_line"] if ad_series else None,
        "mcClellan_oscillator": mc_oscillator,
        "new_highs": new_highs,
        "new_lows": new_lows,
        "new_highs_pct": round(new_highs / with_data * 100, 2) if with_data else None,
        "new_lows_pct": round(new_lows / with_data * 100, 2) if with_data else None,
        "spy_tlt_correlation_60d": spy_tlt_corr,
        "hyg_lqd_ratio_change_20d": hyg_lqd_change,
        "umcsent": umcsent,
        "earnings_momentum": earnings_momentum_summary,
    }


def compute_watchlist_breadth(bars: Dict[str, List[Dict]], watchlist_symbols: List[str]) -> Dict:
    """Legacy Bot-watchlist-only breadth (kept for diagnostics and Bot positioning context)."""
    ma_windows = {"sma20": 20, "sma50": 50, "sma200": 200}
    counts = {k: {"above": 0, "total": 0} for k in ma_windows}

    universe = list(set(watchlist_symbols) & set(bars.keys()))
    for sym in universe:
        closes = [b["c"] for b in bars[sym] if b.get("c")]
        if len(closes) < 20:
            continue
        for name, window in ma_windows.items():
            if name == "sma200" and len(closes) < 120:
                continue
            if len(closes) >= window:
                counts[name]["total"] += 1
                if closes[-1] > sma(closes, window):
                    counts[name]["above"] += 1

    breadth = {}
    for name, c in counts.items():
        pct = (c["above"] / c["total"] * 100) if c["total"] else 0.0
        breadth[name] = {
            "above": c["above"],
            "total": c["total"],
            "pct": round(pct, 2),
            "score": round(pct, 2),
        }

    total_w = 0.0
    overall = 0.0
    weights_map = {"sma20": 0.30, "sma50": 0.40, "sma200": 0.30}
    for k, w in weights_map.items():
        if breadth[k]["total"] > 0:
            overall += breadth[k]["score"] * w
            total_w += w
    breadth["overall_score"] = round(overall / total_w, 2) if total_w else 50.0
    breadth["universe_size"] = len(universe)
    breadth["universe_source"] = "bot_watchlist"
    return breadth


def _ema(values: List[float], window: int) -> Optional[float]:
    if len(values) < window:
        return None
    multiplier = 2 / (window + 1)
    ema = values[0]
    for v in values[1:]:
        ema = (v - ema) * multiplier + ema
    return ema


def _slope(values: List[float], window: int) -> Optional[float]:
    """Return the simple linear slope over the last `window` points."""
    if len(values) < window:
        return None
    ys = values[-window:]
    xs = list(range(window))
    n = window
    x_mean = sum(xs) / n
    y_mean = sum(ys) / n
    num = sum((xs[i] - x_mean) * (ys[i] - y_mean) for i in range(n))
    den = sum((xs[i] - x_mean) ** 2 for i in range(n))
    if den == 0:
        return 0.0
    return num / den


def _parse_market_cap(value: Optional[str]) -> Optional[float]:
    """Convert a Nasdaq marketCap string like '$23,963,770,900' to billions."""
    if not value or value == "N/A":
        return None
    s = value.replace("$", "").replace(",", "").strip()
    try:
        return float(s) / 1e9
    except ValueError:
        return None


def _earnings_cache_path(output_dir: Path, date_str: str) -> Path:
    return output_dir / f"earnings_calendar_cache_{date_str}.json"


def _fetch_nasdaq_earnings_for_date(date_str: str, headers: Dict[str, str], timeout: int = 12) -> List[Dict]:
    """Fetch earnings calendar rows from Nasdaq for a single YYYY-MM-DD date.
    Uses urllib because requests has shown intermittent long hangs to the Nasdaq API.
    """
    url = f"https://api.nasdaq.com/api/calendar/earnings?date={date_str}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
            return data.get("data", {}).get("rows", []) or []
    except Exception as e:
        logger.warning("Nasdaq earnings %s failed: %s", date_str, e)
        return []


def compute_earnings_calendar(sp500_universe: List[str], watchlist_symbols: List[str], output_dir: Path, days: int = 7) -> Dict:
    """
    Build a 'what to watch' earnings calendar from the free Nasdaq API.
    Results are cached per-date in output_dir for 4 hours so repeated runs stay fast.
    Returns totals, per-date breakdown, watchlist hits, and top S&P 500 reporters by market cap.
    """
    headers = {"User-Agent": "StonkBOT Market Radar/1.0", "Accept": "application/json"}
    ny_now = datetime.now(ZoneInfo("America/New_York"))
    # Roll the "story ahead" window past events that have already reported:
    # at/after 19:00 ET the close has passed and after-hours reporters are done,
    # so the forward-looking window starts tomorrow; at/after 13:00 ET this
    # morning's pre-market reporters are done, so those drop out of today.
    start_date = ny_now.date()
    include_today_premarket = ny_now.hour < 13
    if ny_now.hour >= 19:
        start_date = start_date + timedelta(days=1)
        include_today_premarket = False
    today_str = ny_now.date().isoformat()
    start_str = start_date.isoformat()
    cache_ttl_sec = 4 * 3600
    all_rows: List[Dict] = []
    dates_to_fetch: List[str] = []

    for offset in range(days):
        date_str = (start_date + timedelta(days=offset)).isoformat()
        cache_file = _earnings_cache_path(output_dir, date_str)
        if cache_file.exists():
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                cached_at = cached.get("cached_at")
                if cached_at and (time.time() - cached_at) < cache_ttl_sec:
                    all_rows.extend(cached.get("rows", []))
                    continue
            except Exception:
                pass
        dates_to_fetch.append(date_str)

    if dates_to_fetch:
        # Nasdaq rate-limits concurrent calls, so fetch sequentially.
        for date_str in dates_to_fetch:
            rows = _fetch_nasdaq_earnings_for_date(date_str, headers)
            for r in rows:
                r["date"] = date_str
            all_rows.extend(rows)
            try:
                _earnings_cache_path(output_dir, date_str).write_text(
                    json.dumps({"cached_at": time.time(), "rows": rows}), encoding="utf-8"
                )
            except Exception:
                pass

    sp500_set = {s.upper() for s in (sp500_universe or [])}
    watch_set = {s.upper() for s in (watchlist_symbols or [])}

    parsed = []
    for row in all_rows:
        symbol = (row.get("symbol") or "").upper()
        if not symbol:
            continue
        cap_b = _parse_market_cap(row.get("marketCap"))
        parsed.append({
            "symbol": symbol,
            "name": row.get("name", ""),
            "date": row.get("date") or row.get("reportDate") or today_str,
            "time": row.get("time", ""),
            "epsForecast": row.get("epsForecast", ""),
            "fiscalQuarterEnding": row.get("fiscalQuarterEnding", ""),
            "marketCapBillions": round(cap_b, 1) if cap_b else None,
            "is_sp500": symbol in sp500_set,
            "in_watchlist": symbol in watch_set,
        })

    # Fallback: if the live Nasdaq feed returned too little data, blend in a manually-curated weekly seed.
    MIN_LIVE_ROWS = 5
    if len(parsed) < MIN_LIVE_ROWS:
        seed_path = output_dir / "earnings_calendar_seed.json"
        try:
            if seed_path.exists():
                seed_data = json.loads(seed_path.read_text(encoding="utf-8"))
                seed_entries = seed_data.get("entries", [])
                live_keys = {(p["symbol"], p.get("date")) for p in parsed}
                for se in seed_entries:
                    key = (se.get("symbol"), se.get("date"))
                    if key not in live_keys:
                        se.setdefault("is_sp500", True)
                        if key[0]:
                            se["symbol"] = key[0].upper()
                            se["in_watchlist"] = se["symbol"] in watch_set
                        parsed.append(se)
                        live_keys.add(key)
        except Exception as e:
            logger.warning("Failed to load earnings seed: %s", e)

    # Drop anything already reported so the page never advertises past events
    # as 'ahead': dates before the effective window start, plus this morning's
    # pre-market names once the cash session is underway.
    parsed = [
        p for p in parsed
        if p["date"] >= start_str
        and (p["date"] != today_str or include_today_premarket or p.get("time") != "time-pre-market")
    ]

    # Per-date buckets
    by_date: Dict[str, Dict] = {}
    for p in parsed:
        d = p["date"]
        if not d:
            d = today_str
        bucket = by_date.setdefault(d, {"date": d, "total": 0, "sp500": 0})
        bucket["total"] += 1
        if p["is_sp500"]:
            bucket["sp500"] += 1

    sp500_rows = [p for p in parsed if p["is_sp500"]]
    watchlist_rows = [p for p in parsed if p["in_watchlist"]]
    sp500_rows.sort(key=lambda x: (x["marketCapBillions"] or 0), reverse=True)

    end_str = (start_date + timedelta(days=days - 1)).isoformat()

    return {
        "week_range": {"start": start_str, "end": end_str, "days": days},
        "total_count": len(parsed),
        "sp500_count": len(sp500_rows),
        "sp500_marketcap_billions": round(sum(r["marketCapBillions"] or 0 for r in sp500_rows), 1),
        "watchlist": watchlist_rows,
        "by_date": sorted(by_date.values(), key=lambda x: x["date"]),
        "top_sp500": [r for r in sp500_rows[:12] if r["marketCapBillions"]],
    }


def compute_risk_rotation(bars: Dict[str, List[Dict]], days: int = 20) -> Dict:
    """
    Compare normalized 20-day performance between risk-on / risk-off pairs.
    Series starts at 0 and ends at the current spread (in percentage points).
    """
    pairs = []
    labels = {
        "QQQ_RSP": ("Growth", "Equal-Weight"),
        "XLY_XLP": ("Cyclicals", "Defensives"),
        "HYG_LQD": ("High Yield", "Inv Grade"),
        "GLD_TLT": ("Gold", "Long Treasuries"),
    }
    for a, b in ROTATION_PAIRS:
        key = f"{a}_{b}"
        if a not in bars or b not in bars or len(bars[a]) < days + 1 or len(bars[b]) < days + 1:
            logger.warning("Risk rotation pair %s/%s missing bars, skipping", a, b)
            continue
        pa = [float(d["c"]) for d in bars[a]]
        pb = [float(d["c"]) for d in bars[b]]

        diffs = []
        for i in range(1, days + 1):
            idx = -i
            prev = idx - 1
            ra = (pa[idx] - pa[prev]) / pa[prev] if pa[prev] else 0.0
            rb = (pb[idx] - pb[prev]) / pb[prev] if pb[prev] else 0.0
            diffs.append(ra - rb)
        diffs.reverse()

        cum = [0.0]
        for d in diffs:
            cum.append(cum[-1] + d)

        leader, laggard = labels.get(key, (a, b))
        spread_pct = cum[-1] * 100
        risk_on = spread_pct > 0
        # If the second asset is leading, flip the series so the chart always ends
        # positive from the leader's perspective.
        if spread_pct < 0:
            leader, laggard = laggard, leader
            cum = [-v for v in cum]

        pairs.append({
            "pair": key,
            "leader": leader,
            "laggard": laggard,
            "spread_20d_pct": round(abs(spread_pct), 2),
            "direction": "risk-on" if risk_on else "risk-off" if spread_pct < 0 else "flat",
            "series": [round(v * 100, 2) for v in cum],
            "dates": days,
        })

    return {"pairs": pairs, "days": days}


# ---------------------------------------------------------------------------
# Macro calendar: manually curated because reliable free future-release APIs are poor.
# Dates must be verified against official schedules (BLS CPI, BEA PCE/GDP, BLS payrolls, Fed).
# ---------------------------------------------------------------------------
MACRO_CALENDAR: List[Dict] = [
    # 2026 remaining events
    {"date": "2026-12-15", "label": "FOMC decision", "type": "fomc", "span": "Dec 15-16"},
    {"date": "2026-12-16", "label": "FOMC press conference", "type": "fomc"},
    {"date": "2026-12-17", "label": "Retail sales", "type": "data"},
    {"date": "2026-12-23", "label": "PCE inflation", "type": "data"},

    # 2027 events (official release schedules as of Dec 2026)
    # NOTE: 2026-12-30 FOMC minutes (Dec 15-16 meeting) already released; do NOT re-add.
    {"date": "2027-01-08", "label": "Nonfarm payrolls", "type": "data"},      # BLS: Dec 2026 jobs, first Friday
    {"date": "2027-01-13", "label": "CPI inflation", "type": "data"},      # BLS: Dec 2026 CPI
    {"date": "2027-01-15", "label": "Retail sales", "type": "data"},
    {"date": "2027-01-27", "label": "FOMC decision", "type": "fomc", "span": "Jan 26-27"},
    {"date": "2027-01-28", "label": "FOMC press conference", "type": "fomc"},
    {"date": "2027-01-29", "label": "PCE inflation", "type": "data"},      # BEA: Dec 2026 PCE
    {"date": "2027-01-28", "label": "Q4 2026 GDP advance", "type": "data"},  # BEA: advance GDP (last Thu)
    {"date": "2027-02-05", "label": "Nonfarm payrolls", "type": "data"},  # BLS: Jan 2027 jobs, first Friday
    {"date": "2027-02-11", "label": "CPI inflation", "type": "data"},      # BLS: Jan 2027 CPI
]

# Deprecated alias kept for backwards compatibility with any old imports/tests.
MACRO_CALENDAR_2026 = MACRO_CALENDAR


def compute_macro_dates(lookahead_days: int = 14) -> Dict:
    """Return known macro dates within the lookahead window, plus the next FOMC event."""
    ny_now = datetime.now(ZoneInfo("America/New_York"))
    end = ny_now + timedelta(days=lookahead_days)
    events = []
    next_fomc = None
    for evt in MACRO_CALENDAR:
        try:
            ed = datetime.strptime(evt["date"], "%Y-%m-%d").replace(tzinfo=ZoneInfo("America/New_York"))
            if ny_now <= ed <= end:
                events.append(evt)
            if next_fomc is None and evt.get("type") == "fomc" and ed > ny_now:
                next_fomc = evt
        except ValueError:
            continue
    next_after = [e for e in MACRO_CALENDAR if e["date"] > ny_now.strftime("%Y-%m-%d")][:3]
    # Ensure the next FOMC event always surfaces, either in events or next_after
    if next_fomc and not any(e["date"] == next_fomc["date"] for e in next_after):
        next_after.append(next_fomc)
    return {
        "lookahead_days": lookahead_days,
        "events": events,
        "next_after": next_after,
        "next_fomc": next_fomc,
    }


def compute_macro_contradictions(
    fgi: float,
    macro_snapshot: Dict,
    vol_credit: Dict,
    internal_breadth: Dict,
) -> List[Dict]:
    """
    Flag when the headline Fear & Greed reading is at odds with underlying
    cross-checks. Returns a list of warning messages shown on the dashboard.
    """
    flags = []
    ms = macro_snapshot or {}
    vc = vol_credit or {}

    mc = ms.get("mcClellan_oscillator")
    hyg_lqd_change = ms.get("hyg_lqd_ratio_change_20d")
    vix = vc.get("vix_value")
    new_lows = ms.get("new_lows")
    new_lows_pct = ms.get("new_lows_pct")

    # Complacency trap: FGI neutral/optimistic but credit, VIX, breadth all soft.
    if fgi >= 55 and (
        (hyg_lqd_change is not None and hyg_lqd_change < -2.5)
        or (vix is not None and vix > 25)
        or (mc is not None and mc < -100)
    ):
        flags.append({
            "severity": "warning",
            "title": "Headline looks calm, internals don’t",
            "text": "FGI reads neutral/optimistic, but credit stress, VIX, or breadth are flashing risk-off. Distrust the calm until internals confirm it.",
        })

    # False fear: FGI fearful but credit and breadth holding.
    if fgi <= 45 and (
        (hyg_lqd_change is not None and hyg_lqd_change > 2.5)
        and (mc is not None and mc > 50)
        and (new_lows is not None and new_lows <= 10)
    ):
        flags.append({
            "severity": "info",
            "title": "Fearful headline, stable internals",
            "text": "FGI is in fear territory, but credit and breadth look stable. The selloff may be narrow rather than systemic.",
        })

    # Capitulation check: lots of new lows while FGI is still above extreme fear.
    if fgi > 30 and new_lows_pct is not None and new_lows_pct >= 10:
        flags.append({
            "severity": "warning",
            "title": "Broad washout beneath the index",
            "text": f"Over {new_lows_pct:.1f}% of the S&P 500 is at 52-week lows while the headline FGI is only {fgi:.0f}. The index is hiding real pain.",
        })

    return flags


def compute_primary_trend(bars: Dict[str, List[Dict]]) -> Dict:
    """
    Primary trend score for the new regime engine.

    Inputs:
      - SPY vs 200-day and 50-day simple moving averages
      - 20-day slope of the 50-day SMA
      - QQQ trend confirmation

    Scoring:
      - Price > 200 SMA (with +1.5% buffer) and > 50 SMA and 50 SMA rising:
        strong uptrend -> 80-100
      - Price > 50 SMA, 50-200 neutral: 50-70
      - Price between 50/200 or weak slope: 30-50
      - Price below 200 SMA (with -1.5% buffer): 0-30
    """
    out: Dict[str, Dict] = {}
    for sym in ("SPY", "QQQ"):
        series = bars.get(sym, [])
        if len(series) < 50:
            out[sym] = {
                "price": None,
                "sma50": None,
                "sma200": None,
                "slope_sma50_20d": None,
                "price_vs_sma200_pct": None,
                "score": 50.0,
                "window": None,
            }
            continue
        closes = [b["c"] for b in series]
        price = closes[-1]

        # Longest available long-term MA; prefer 200, fall back gracefully.
        long_ma = None
        long_window = None
        for window in (200, 150, 120):
            if len(closes) >= window:
                long_ma = sma(closes, window)
                long_window = window
                break

        sma50 = sma(closes, 50)
        slope_sma50 = None
        if sma50 is not None:
            sma50_series = [sma(closes[: i + 1], 50) for i in range(49, len(closes))]
            slope_sma50 = _slope(sma50_series, 20)

        vs_200 = ((price / long_ma - 1) * 100) if long_ma else None
        vs_50 = ((price / sma50 - 1) * 100) if sma50 else None

        # Score around 200-day with ±1.5% hysteresis band
        score = 50.0
        if vs_200 is not None and vs_50 is not None:
            if vs_200 > 1.5 and vs_50 > 0:
                score = 80.0 if (slope_sma50 and slope_sma50 > 0) else 70.0
            elif vs_200 > -1.5 and vs_50 > 0:
                score = 65.0 if (slope_sma50 and slope_sma50 > 0) else 55.0
            elif vs_200 > -1.5:
                score = 45.0
            elif vs_200 > -5.0:
                score = 30.0
            else:
                score = 15.0
        elif vs_50 is not None:
            score = 70.0 if vs_50 > 0 else 30.0

        # Add small slope modifier
        if slope_sma50 is not None:
            score += max(-10, min(10, slope_sma50 * 2.0))

        score = max(0, min(100, score))

        out[sym] = {
            "price": round(price, 2),
            "sma50": round(sma50, 2) if sma50 else None,
            "sma200": round(long_ma, 2) if long_window == 200 else None,
            "long_term_ma": round(long_ma, 2) if long_ma else None,
            "long_term_ma_window": long_window,
            "slope_sma50_20d": round(slope_sma50, 4) if slope_sma50 else None,
            "price_vs_sma200_pct": round(vs_200, 2) if vs_200 is not None else None,
            "price_vs_sma50_pct": round(vs_50, 2) if vs_50 is not None else None,
            "score": round(score, 2),
        }

    # Composite: SPY is 70%, QQQ confirmation 30%
    spy_score = out.get("SPY", {}).get("score", 50.0)
    qqq_score = out.get("QQQ", {}).get("score", 50.0)
    out["composite_score"] = round(0.70 * spy_score + 0.30 * qqq_score, 2)
    return out


def compute_market_trend(bars: Dict[str, List[Dict]]) -> Dict:
    """
    Compute SPY/QQQ trend scores for market direction input.
    """
    out = {}
    for sym in ("SPY", "QQQ"):
        if sym not in bars or len(bars[sym]) < 50:
            out[sym] = {"score": 50.0, "price_change_20d_pct": None, "price_change_60d_pct": None}
            continue
        closes = [b["c"] for b in bars[sym]]
        price = closes[-1]
        sma20 = sma(closes, 20)
        sma50 = sma(closes, 50)
        # Use longest available long-term MA (200 > 150 > 120) for trend regime
        long_ma = None
        long_window = None
        for window in (200, 150, 120):
            if len(closes) >= window:
                long_ma = sma(closes, window)
                long_window = window
                break
        change20 = (price / closes[-21] - 1) * 100 if len(closes) >= 21 else None
        change60 = (price / closes[-61] - 1) * 100 if len(closes) >= 61 else None

        # Trend score 0-100: price vs 20/50 SMA plus 20d return
        score = 50.0
        if sma20 and sma50:
            if price > sma20 and price > sma50 and sma20 > sma50:
                score = 80.0
            elif price > sma20 and price > sma50:
                score = 65.0
            elif price < sma20 and price < sma50 and sma20 < sma50:
                score = 20.0
            elif price < sma20 and price < sma50:
                score = 35.0
            elif price > sma20:
                score = 55.0
            else:
                score = 45.0
        if change20 is not None:
            score += max(-15, min(15, change20 * 1.5))
        score = max(0, min(100, score))

        out[sym] = {
            "price": price,
            "sma20": sma20,
            "sma50": sma50,
            "sma200": long_ma if long_window == 200 else None,
            "long_term_ma": long_ma,
            "long_term_ma_window": long_window,
            "price_change_20d_pct": round(change20, 2) if change20 else None,
            "price_change_60d_pct": round(change60, 2) if change60 else None,
            "score": round(score, 2),
        }
    return out


def fetch_fred_series(series_id: str, api_key: Optional[str] = None) -> Optional[Dict]:
    """
    Fetch most recent non-null observation for a FRED series.
    """
    key = api_key or os.getenv("FRED_API_KEY")
    if not key:
        return None
    url = (
        "https://api.stlouisfed.org/fred/series/observations"
        f"?series_id={series_id}"
        f"&api_key={key}"
        "&file_type=json"
        "&sort_order=desc"
        "&limit=10"
    )
    try:
        resp = requests.get(url, timeout=15)
        if resp.status_code != 200:
            logger.warning("FRED %s HTTP %s: %s", series_id, resp.status_code, resp.text[:200])
            return None
        data = resp.json()
        observations = data.get("observations", [])
        for obs in observations:
            val = obs.get("value")
            if val and val != ".":
                return {"value": float(val), "date": obs.get("date"), "series_id": series_id}
        return None
    except Exception as e:
        logger.warning("FRED %s fetch failed: %s", series_id, e)
        return None


def fetch_fred_vix(api_key: Optional[str] = None) -> Optional[Dict]:
    """
    Fetch daily CBOE VIX from FRED (series VIXCLS).
    """
    obs = fetch_fred_series("VIXCLS", api_key)

def fetch_cboe_vix() -> Optional[Dict]:
    """
    Scrape live CBOE VIX spot price from the CBOE VIX page.
    Returns the latest spot price if available, otherwise None.
    """
    url = "https://www.cboe.com/tradable-products/vix/"
    try:
        resp = requests.get(url, timeout=15, headers={"User-Agent": "StonkBOT Market Radar"})
        if resp.status_code != 200:
            logger.warning("CBOE VIX page HTTP %s", resp.status_code)
            return None
        text = resp.text
        # Price is rendered as e.g. $<!-- -->21.67 near "VIX Spot Price"
        spot_match = re.search(
            r'\$(?:<!--\s*-->)?\s*([0-9]+\.[0-9]{2})\s*</h\w>\s*<p[^>]*>\s*VIX\s*Spot\s*Price',
            text,
            re.IGNORECASE,
        )
        if not spot_match:
            # Fallback: find "$21.67" within 300 chars of the label
            idx = text.lower().find("vix spot price")
            if idx != -1:
                window = text[max(0, idx - 300): idx + 300]
                spot_match = re.search(r'\$(?:<!--\s*-->)?\s*([0-9]+\.[0-9]{2})', window)
        if spot_match:
            vix = float(spot_match.group(1))
            return {"vix": round(vix, 2), "source": "cboe_live"}
        logger.warning("CBOE VIX spot price not found in page")
        return None
    except Exception as e:
        logger.warning("CBOE VIX fetch failed: %s", e)
        return None


def fetch_live_vix(api_key: Optional[str] = None) -> Optional[Dict]:
    """
    Fetch the freshest available VIX reading.
    Prefer CBOE live spot (current market), fall back to FRED daily close.
    """
    cboe = fetch_cboe_vix()
    if cboe:
        vix = cboe["vix"]
        score = _vix_to_score(vix)
        return {
            "vix": vix,
            "score": score,
            "source": "cboe_live",
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        }
    fred = fetch_fred_vix(api_key)
    if fred:
        return {
            "vix": fred["vix"],
            "score": fred["score"],
            "source": "fred_vixcls",
            "date": fred["date"],
        }
    return None


def _vix_to_score(vix: float) -> float:
    """Convert VIX value to 0-100 fear/greed score.
    VIX ~21-22 is a warning zone, not complacency, so score stays near neutral/fear.
    """
    if vix >= 32:
        return 20.0
    elif vix >= 26:
        return 35.0
    elif vix >= 21:
        return 50.0
    elif vix >= 16:
        return 65.0
    elif vix >= 12:
        return 80.0
    else:
        return 90.0

    if not obs:
        return None
    vix = obs["value"]
    if vix >= 40:
        score = 15.0
    elif vix >= 32:
        score = 30.0
    elif vix >= 25:
        score = 45.0
    elif vix >= 18:
        score = 60.0
    elif vix >= 13:
        score = 75.0
    else:
        score = 90.0
    return {
        "vix": round(vix, 2),
        "date": obs["date"],
        "score": round(score, 2),
        "source": "fred_vixcls",
    }


def fetch_fred_vix_term(api_key: Optional[str] = None) -> Optional[Dict]:
    """
    Fetch VIX 3M from FRED (series VXVCLS) and compute term structure vs spot VIX.
    Backwardation (VIX > VXV) = fear; contango = complacency.
    """
    vix = fetch_fred_series("VIXCLS", api_key)
    vxv = fetch_fred_series("VXVCLS", api_key)
    if not vix or not vxv:
        return None
    spread = (vix["value"] / vxv["value"] - 1) * 100
    # Backwardation >5% = fear ~25; contango <-5% = greed ~75
    score = max(20, min(80, 50 - spread * 5))
    return {
        "vix": round(vix["value"], 2),
        "vxv": round(vxv["value"], 2),
        "spread_pct": round(spread, 2),
        "score": round(score, 2),
        "source": "fred_vix_vxv",
    }


def fetch_fred_credit_spread(api_key: Optional[str] = None) -> Optional[Dict]:
    """
    Fetch ICE BofA US High Yield OAS from FRED (BAMLH0A0HYM2).
    FRED returns this as a percent value (e.g. 3.48 = 348bp).
    Widening spreads = fear; tightening = greed.
    """
    obs = fetch_fred_series("BAMLH0A0HYM2", api_key)
    if not obs:
        return None
    spread_pct = obs["value"]      # e.g. 3.48 percent
    spread_bp = spread_pct * 100.0  # convert to basis points
    # Historical rough ranges: <300bp = greed, 300-500 neutral, >700 fear
    if spread_bp >= 700:
        score = 20.0
    elif spread_bp >= 500:
        score = 35.0
    elif spread_bp >= 380:
        score = 50.0
    elif spread_bp >= 300:
        score = 65.0
    else:
        score = 80.0
    return {
        "spread_bp": round(spread_bp, 2),
        "spread_pct": round(spread_pct, 2),
        "date": obs["date"],
        "score": round(score, 2),
        "source": "fred_hy_oas",
    }


def fetch_fred_yield_curve(api_key: Optional[str] = None) -> Optional[float]:
    """Fetch latest 10Y-2Y Treasury spread from FRED (T10Y2Y)."""
    obs = fetch_fred_series("T10Y2Y", api_key)
    if not obs:
        return None
    return round(obs["value"], 2)


def compute_volatility(bars: Dict[str, List[Dict]], market_trend: Dict, fred_vix: Optional[Dict] = None) -> Dict:
    """
    Compute volatility regime. Prefer real FRED VIX when available.
    Fall back to realized SPY vol + VIXY secondary check.
    """
    score = 50.0
    vixy_price = None
    spy_realized_20d = None
    vix_value = None
    vix_source = "fallback"

    if "SPY" in bars and len(bars["SPY"]) >= 21:
        scloses = [b["c"] for b in bars["SPY"]]
        returns = [scloses[i] / scloses[i - 1] - 1 for i in range(1, len(scloses))]
        last20 = returns[-20:]
        spy_realized_20d = (sum(r * r for r in last20) / len(last20)) ** 0.5 * math.sqrt(252) * 100

    if fred_vix:
        score = fred_vix["score"]
        vix_value = fred_vix["vix"]
        vix_source = fred_vix.get("source", "fred_vixcls")
    elif spy_realized_20d is not None:
        # 16% realized vol = neutral 55; 24% = 40; 32% = 22
        score = max(0, min(100, 91 - spy_realized_20d * 2.1))
        vix_source = "realized_vol"

    # VIXY secondary: only use if it suggests MORE fear than primary
    if VIX_PROXY_SYMBOL in bars and len(bars[VIX_PROXY_SYMBOL]) >= 1:
        vcloses = [b["c"] for b in bars[VIX_PROXY_SYMBOL]]
        vixy_price = vcloses[-1]
        if vixy_price >= 45:
            score = min(score, 25.0)
        elif vixy_price >= 30:
            score = min(score, 40.0)

    # Trend override: if SPY below 50-day and realized vol > 22%, force at least moderate fear
    spy_sma50 = market_trend.get("SPY", {}).get("sma50")
    spy_price = market_trend.get("SPY", {}).get("price")
    spy_below_50 = spy_sma50 and spy_price and spy_price < spy_sma50
    if spy_below_50 and spy_realized_20d and spy_realized_20d > 22:
        score = min(score, 42.0)

    freshness = "intraday" if vix_source == "cboe_live" else "EOD T+1"
    return {
        "vix_value": vix_value,
        "vix_source": vix_source,
        "vixy_price": vixy_price,
        "spy_realized_annual_pct": round(spy_realized_20d, 2) if spy_realized_20d else None,
        "score": round(score, 2),
        "freshness": freshness,
    }


def compute_vol_credit_regime(
    bars: Dict[str, List[Dict]],
    fred_vix: Optional[Dict] = None,
    fred_vix_term: Optional[Dict] = None,
    fred_credit: Optional[Dict] = None,
) -> Dict:
    """
    Volatility + credit stress score for the new regime engine.

    Inputs:
      - VIX level (prefer CBOE live/FRED; fall back to realized vol)
      - VIX term structure: VIX / VIX3M (or VIXY/VIXM proxy). Backwardation >1.05 = stress.
      - HY OAS from FRED, or HYG/IEF high-yield credit ratio trend.

    Scoring 0-100 where higher = safer (risk-on), lower = stress.
    """
    # Start from existing volatility function to avoid duplication
    temp_trend = {"SPY": {"price": None, "sma50": None}, "QQQ": {"price": None, "sma50": None}}
    vol = compute_volatility(bars, temp_trend, fred_vix)
    score = vol.get("score", 50.0)
    vix_value = vol.get("vix_value")
    vix_source = vol.get("vix_source", "fallback")

    # VIX term structure. Prefer FRED VIX/VIX3M, else VIXY/VIXM proxy.
    # When the primary VIX is intraday/CBOE live, we avoid mixing stale or
    # thin pre-market VIX3M ETF proxies; only use FRED VXVCLS if available.
    vix_term_ratio = None
    term_source = "unavailable"
    if fred_vix_term and fred_vix_term.get("vix") and fred_vix_term.get("vxv"):
        vix_term_ratio = fred_vix_term["vix"] / fred_vix_term["vxv"]
        term_source = "fred_vix_vxv"
    elif vix_source != "cboe_live" and VIX_PROXY_SYMBOL in bars and VIX3M_PROXY_SYMBOL in bars:
        vixy = [b["c"] for b in bars[VIX_PROXY_SYMBOL]][-1]
        vixm = [b["c"] for b in bars[VIX3M_PROXY_SYMBOL]][-1]
        if vixm > 0:
            vix_term_ratio = vixy / vixm
            term_source = "vixy_vixm_proxy"

    if vix_term_ratio is not None:
        # Risk-on when VIX/VIX3M < 1.0; stress when > 1.05; panic > 1.15
        if vix_term_ratio <= 1.00:
            term_score = 75.0
        elif vix_term_ratio <= 1.05:
            term_score = 55.0
        elif vix_term_ratio <= 1.15:
            term_score = 30.0
        else:
            term_score = 10.0
        # Blend VIX level score (60%) and term structure score (40%)
        score = 0.60 * score + 0.40 * term_score
    else:
        term_score = None

    # Credit. Prefer FRED HY OAS; fall back to HYG / IEF ratio.
    credit_score = 50.0
    credit_detail: Dict = {"source": "unavailable", "score": 50.0}
    if fred_credit:
        credit_score = fred_credit["score"]
        credit_detail = {
            "spread_bp": fred_credit.get("spread_bp"),
            "date": fred_credit.get("date"),
            "source": fred_credit.get("source", "fred_hy_oas"),
            "score": round(fred_credit["score"], 2),
        }
    else:
        # HYG/IEF proxy. IEF is 7-10y Treasuries; HYG is high-yield corporates.
        # HYG underperforming IEF = widening credit spreads = lower score.
        if "HYG" in bars and "IEF" in bars and len(bars["HYG"]) >= 21 and len(bars["IEF"]) >= 21:
            hyg_closes = [b["c"] for b in bars["HYG"]]
            ief_closes = [b["c"] for b in bars["IEF"]]
            hyg_ret = (hyg_closes[-1] / hyg_closes[-21] - 1) * 100
            ief_ret = (ief_closes[-1] / ief_closes[-21] - 1) * 100
            ratio = hyg_closes[-1] / ief_closes[-1]
            spread = hyg_ret - ief_ret
            # Spread > 2% (HYG beating IEF) = risk-on; spread < -2% = stress
            credit_score = max(10, min(90, 50.0 + spread * 10.0))
            credit_detail = {
                "hyg_20d_return_pct": round(hyg_ret, 2),
                "ief_20d_return_pct": round(ief_ret, 2),
                "spread_pct": round(spread, 2),
                "ratio": round(ratio, 4),
                "source": "hyg_ief_proxy",
                "score": round(credit_score, 2),
            }

    # Vol-credit composite: volatility 60%, credit 40%
    composite_score = 0.60 * score + 0.40 * credit_score
    composite_score = max(0, min(100, composite_score))

    return {
        "vix_value": vix_value,
        "vix_source": vix_source,
        "spy_realized_annual_pct": vol.get("spy_realized_annual_pct"),
        "vix_term_ratio": round(vix_term_ratio, 4) if vix_term_ratio is not None else None,
        "vix_term_source": term_source,
        "vix_term_score": round(term_score, 2) if term_score is not None else None,
        "volatility_score": round(score, 2),
        "credit": credit_detail,
        "score": round(composite_score, 2),
    }


def compute_fgi_score(
    primary_trend: Dict,
    internal_breadth: Dict,
    vol_credit: Dict,
    options_sentiment_score: float,
    fundamentals_score: float,
) -> Tuple[float, Dict[str, float]]:
    """
    Combine five macro lenses into the unified Fear & Greed Index (0-100).
    Higher score = more favorable / greedier market sentiment.
    """
    trend_score = primary_trend.get("composite_score", 50.0)
    breadth_score = internal_breadth.get("overall_score", 50.0)
    vol_credit_score = vol_credit.get("score", 50.0)
    sentiment_score = options_sentiment_score

    score = (
        REGIME_WEIGHT_TREND * trend_score
        + REGIME_WEIGHT_BREADTH * breadth_score
        + REGIME_WEIGHT_VOL_CREDIT * vol_credit_score
        + REGIME_WEIGHT_SENTIMENT * sentiment_score
        + REGIME_WEIGHT_FUNDAMENTALS * fundamentals_score
    )
    score = max(0, min(100, score))

    return round(score, 2), {
        "primary_trend": round(trend_score, 2),
        "internal_breadth": round(breadth_score, 2),
        "volatility_credit": round(vol_credit_score, 2),
        "options_sentiment": round(sentiment_score, 2),
        "fundamentals": round(fundamentals_score, 2),
    }


def _raw_regime_label(score: float) -> str:
    if score >= REGIME_THRESHOLD_RISK_ON:
        return "Risk-On"
    if score >= REGIME_THRESHOLD_CAUTION:
        return "Caution / Chop"
    if score >= REGIME_THRESHOLD_RECOVERY:
        return "Recovery Thrust"
    return "Defensive"


def _load_regime_history(output_dir: Path) -> List[Dict]:
    path = output_dir / "regime_history.json"
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data[-60:]
    except Exception:
        pass
    return []


def _save_regime_history(output_dir: Path, history: List[Dict]) -> None:
    path = output_dir / "regime_history.json"
    try:
        tmp_path = path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(history[-365:], indent=2), encoding="utf-8")
        tmp_path.replace(path)
    except Exception as e:
        logger.warning("Failed to write regime history: %s", e)


def apply_regime_hysteresis(
    output_dir: Path,
    new_raw_score: float,
    new_raw_label: str,
    vol_credit: Dict,
    internal_breadth: Dict,
) -> Tuple[str, float, Dict]:
    """
    Apply 3-day persistence + Friday-only upgrade + VIX crash override.

    Returns (final_regime_label, final_regime_score, details_dict).
    """
    history = _load_regime_history(output_dir)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    is_friday = datetime.now(timezone.utc).weekday() == 4

    # Crash override: instant Defensive if VIX > 30 and VIX/VIX3M > 1.05
    vix_value = vol_credit.get("vix_value")
    vix_term_ratio = vol_credit.get("vix_term_ratio")
    crash_override = (
        vix_value is not None
        and vix_term_ratio is not None
        and vix_value > REGIME_CRASH_VIX_LEVEL
        and vix_term_ratio > REGIME_CRASH_VIX_TERM_MAX
    )

    if crash_override:
        return "Defensive", 15.0, {
            "raw_regime": new_raw_label,
            "raw_score": new_raw_score,
            "persistence_days": 0,
            "crash_override": True,
            "reason": f"VIX {vix_value:.2f} > {REGIME_CRASH_VIX_LEVEL} and term ratio {vix_term_ratio:.3f} > {REGIME_CRASH_VIX_TERM_MAX}",
        }

    # If we already recorded today, replace it; otherwise append.
    history = [h for h in history if h.get("date") != today]
    history.append({
        "date": today,
        "raw_score": new_raw_score,
        "raw_regime": new_raw_label,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "ema50_pct": internal_breadth.get("ema50", {}).get("pct"),
    })
    _save_regime_history(output_dir, history)

    # Compute 5-day change in 50-EMA participation from persisted history
    ema50_series = [h.get("ema50_pct") for h in history if h.get("ema50_pct") is not None]
    ema50_change_5d = None
    if len(ema50_series) >= 5:
        ema50_change_5d = ema50_series[-1] - ema50_series[-5]

    # Count consecutive days in each regime band (looking backward from today)
    band_counts: Dict[str, int] = {}
    for h in reversed(history):
        band = _raw_regime_label(h.get("raw_score", 50.0))
        if band in band_counts:
            band_counts[band] += 1
        else:
            band_counts[band] = 1

    current_band = _raw_regime_label(new_raw_score)
    days_in_band = band_counts.get(current_band, 1)

    # Default: stay in current band until persistence is satisfied
    final_label = current_band
    final_score = new_raw_score
    persistence_met = days_in_band >= REGIME_PERSISTENCE_DAYS
    reason = f"Score {new_raw_score} in {current_band} for {days_in_band} day(s)"

    # Downgrades (toward Defensive) happen immediately — risk-off first
    if current_band in ("Caution / Chop", "Recovery Thrust", "Defensive"):
        if persistence_met or days_in_band >= 1:
            final_label = current_band
        else:
            # If not persisted, hold previous day's regime if known
            if history and len(history) >= 2:
                prev = history[-2]
                final_label = prev.get("regime") or _raw_regime_label(prev.get("raw_score", 50.0))
                final_score = prev.get("score", new_raw_score)
                reason = f"Awaiting persistence; holding previous {final_label}"

    # Upgrades to Risk-On require persistence and Friday-only rule (if enabled)
    if current_band == "Risk-On":
        if persistence_met and (not REGIME_UPGRADE_ONLY_FRIDAY or is_friday):
            final_label = "Risk-On"
        else:
            if history and len(history) >= 2:
                prev = history[-2]
                final_label = prev.get("regime") or _raw_regime_label(prev.get("raw_score", 50.0))
                final_score = prev.get("score", new_raw_score)
            else:
                final_label = "Caution / Chop"
                final_score = max(new_raw_score, 60.0)
            wait = "Friday close" if (REGIME_UPGRADE_ONLY_FRIDAY and not is_friday) else f"{REGIME_PERSISTENCE_DAYS}-day persistence"
            reason = f"Upgrade to Risk-On pending {wait}"

    exposure = REGIME_EXPOSURE_TARGETS.get(final_label, 0.50)

    details = {
        "raw_regime": new_raw_label,
        "raw_score": new_raw_score,
        "persistence_days": days_in_band,
        "persistence_required": REGIME_PERSISTENCE_DAYS,
        "persistence_met": persistence_met,
        "is_friday": is_friday,
        "crash_override": False,
        "reason": reason,
        "exposure_target": exposure,
    }
    if ema50_change_5d is not None:
        details["ema50_change_5d"] = round(ema50_change_5d, 2)

    return final_label, round(final_score, 2), details


def refine_recovery_thrust(
    final_label: str,
    internal_breadth: Dict,
    primary_trend: Dict,
    details: Dict,
) -> Tuple[str, Dict]:
    """
    A true Recovery Thrust needs BOTH:
      - 50-day EMA participation >= 50% (rising breadth), and
      - SPY within -3% of its 200-day SMA (attempting to reclaim) OR a
        5-day breadth thrust (50-EMA participation up >= 8 points).
    Otherwise fall back to Caution / Chop. This screens out dead-cat bounces
    in structural bear markets where price rallies to a declining 200 SMA but
    internals remain weak.
    """
    if final_label != "Recovery Thrust":
        return final_label, details

    ema50_pct = internal_breadth.get("ema50", {}).get("pct", 0.0)
    vs_200 = primary_trend.get("SPY", {}).get("price_vs_sma200_pct")

    has_breadth_floor = ema50_pct >= 50.0
    reclaiming_200 = vs_200 is not None and vs_200 >= -3.0
    breadth_thrust_5d = (details.get("ema50_change_5d") or 0.0) >= 8.0

    if has_breadth_floor and (reclaiming_200 or breadth_thrust_5d):
        details["recovery_thrust_confirmed"] = True
        details["recovery_thrust_reason"] = (
            f"50-EMA participation {ema50_pct:.1f}% "
            + (f"& SPY vs 200 SMA {vs_200:.1f}% " if vs_200 is not None else "")
            + ("+ 5d breadth thrust" if breadth_thrust_5d else "")
        )
        return final_label, details

    details["recovery_thrust_confirmed"] = False
    details["recovery_thrust_reason"] = (
        f"Score in recovery band but 50-EMA participation only {ema50_pct:.1f}% "
        f"and no 200 SMA reclaim / breadth thrust"
    )
    return "Caution / Chop", details


def _regime_description(label: str) -> str:
    return {
        "Risk-On": "Primary trend intact, volatility calm, breadth healthy — full momentum exposure.",
        "Caution / Chop": "Trend uncertain or volatility elevated — reduce size, tighten stops, only highest conviction.",
        "Recovery Thrust": "Breadth and volatility improving while SPY is below 200-day — selective accumulation.",
        "Defensive": "High volatility, credit stress, or broken trend — preserve capital, pause new buys.",
    }.get(label, "")


def compute_trend_regime(market_trend: Dict) -> str:
    """
    Classify the longer-term trend using SPY vs its longest available moving average
    (200-day preferred, falls back to 150/120-day).
    Used as a guard rail for contrarian signals so we don't buy into a structural bear.
    """
    spy = market_trend.get("SPY", {})
    price = spy.get("price")
    # Prefer official 200-DMA, fall back to longest available MA
    long_ma = spy.get("sma200") or spy.get("long_term_ma")
    if price is None or long_ma is None:
        return "unknown"
    if price >= long_ma * 1.03:
        return "bull"
    if price <= long_ma * 0.97:
        return "bear"
    return "neutral"


def compute_credit(
    bars: Dict[str, List[Dict]],
    fred_credit: Optional[Dict] = None,
    output_dir: Optional[Path] = None,
) -> Dict:
    """
    Compute credit stress. Prefer FRED ICE BofA HY OAS when available.
    Fall back to HYG/LQD ETF ratio only when OAS is unavailable.

    Scoring is normalized so both feeds map to the same 0-100 band, preventing
    a temporary FRED API lag from causing a phantom regime shift.

    OAS to score mapping (calibrated to long-term HY market history):
        > 700 bp  -> score 20 (severe stress)
        500-700   -> score 35 (caution)
        380-500   -> score 50 (neutral)
        300-380   -> score 70 (calm)
        < 300     -> score 85 (greed)
    Higher score = risk-on (greed); lower = risk-off (fear).

    HYG/LQD proxy mapping targets the same score range using observed
    20-day relative performance. During credit stress HYG underperforms LQD
    by ~-2% to -5%; during calm it outperforms slightly. We scale so a -2%
    spread maps to score ~35 and a +1% spread maps to score ~70.
    """
    freshness = "EOD T+1"

    def _oas_to_score(spread_bp: float) -> float:
        if spread_bp >= 700:
            return 20.0
        if spread_bp >= 500:
            return 35.0 + (500 - spread_bp) / 200 * 15.0
        if spread_bp >= 380:
            return 50.0 + (500 - spread_bp) / 120 * 20.0
        if spread_bp >= 300:
            return 70.0 + (380 - spread_bp) / 80 * 15.0
        return 85.0

    def _hyg_lqd_to_score(spread_pct: float) -> float:
        # spread_pct = HYG 20d return - LQD 20d return
        # -5% -> 15, -2% -> 35, +0% -> 50, +1% -> 70, +2% -> 85
        if spread_pct <= -5.0:
            return 15.0
        if spread_pct <= -2.0:
            return 15.0 + (spread_pct + 5.0) / 3.0 * 20.0
        if spread_pct <= 0.0:
            return 35.0 + (spread_pct + 2.0) / 2.0 * 15.0
        if spread_pct <= 1.0:
            return 50.0 + spread_pct * 20.0
        if spread_pct <= 2.0:
            return 70.0 + (spread_pct - 1.0) * 15.0
        return 85.0

    if fred_credit:
        spread_bp = fred_credit.get("spread_bp")
        score = _oas_to_score(spread_bp) if spread_bp is not None else 50.0
        if output_dir:
            hist_path = output_dir / "hy_oas_history.json"
            try:
                history = json.loads(hist_path.read_text(encoding="utf-8")) if hist_path.exists() else []
                if not isinstance(history, list):
                    history = []
            except Exception:
                history = []
            entry = {"date": fred_credit.get("date"), "spread_bp": spread_bp, "score": score}
            history = [h for h in history if h.get("date") != entry["date"]]
            history.append(entry)
            history = history[-365:]
            try:
                tmp_path = hist_path.with_suffix(".tmp")
                tmp_path.write_text(json.dumps(history, indent=2), encoding="utf-8")
                tmp_path.replace(hist_path)
            except Exception as e:
                logger.warning("Failed to write HY OAS history: %s", e)
        else:
            history = []

        return {
            "score": round(score, 2),
            "spread_bp": spread_bp,
            "date": fred_credit.get("date"),
            "source": fred_credit.get("source", "fred"),
            "freshness": freshness,
            "history_days": len(history),
            "score_method": "oas_normalized",
        }

    hyg_sym, lqd_sym = CREDIT_PAIR
    if hyg_sym not in bars or lqd_sym not in bars:
        return {
            "score": 50.0,
            "ratio": None,
            "hyg_change_20d_pct": None,
            "lqd_change_20d_pct": None,
            "source": "unavailable",
            "freshness": "daily close",
            "note": "HY OAS unavailable; using HYG/LQD proxy",
            "score_method": "none",
        }

    hyg = [b["c"] for b in bars[hyg_sym]]
    lqd = [b["c"] for b in bars[lqd_sym]]
    if len(hyg) < 21 or len(lqd) < 21:
        return {
            "score": 50.0,
            "ratio": None,
            "hyg_change_20d_pct": None,
            "lqd_change_20d_pct": None,
            "source": "unavailable",
            "freshness": "daily close",
            "note": "HY OAS unavailable; using HYG/LQD proxy",
            "score_method": "none",
        }

    ratio = hyg[-1] / lqd[-1]
    hyg_20 = (hyg[-1] / hyg[-21] - 1) * 100
    lqd_20 = (lqd[-1] / lqd[-21] - 1) * 100
    spread = hyg_20 - lqd_20
    score = _hyg_lqd_to_score(spread)

    return {
        "ratio": round(ratio, 4),
        "hyg_change_20d_pct": round(hyg_20, 2),
        "lqd_change_20d_pct": round(lqd_20, 2),
        "spread_pct": round(spread, 2),
        "score": round(score, 2),
        "source": "hyg_lqd_proxy",
        "freshness": "daily close",
        "note": "HY OAS unavailable; HYG/LQD ratio used as proxy",
        "score_method": "hyg_lqd_normalized",
    }


def compute_market_stress(
    bars: Dict[str, List[Dict]], market_trend: Dict, vix_value: Optional[float] = None
) -> Dict:
    """
    Market stress from price drawdown. Optionally uses the real VIX value
    (already captured in the volatility component) instead of the VIXY proxy
    to avoid double-counting or contradictory signals.
    Returns LOW score when market is in drawdown / VIX is spiking (fear).
    """
    if "SPY" not in bars or len(bars["SPY"]) < 21:
        return {"score": 50.0, "spy_drawdown_20d_pct": None, "vixy_price": None, "vix_stress_score": None}

    spy_closes = [b["c"] for b in bars["SPY"]]
    high20 = max(spy_closes[-20:])
    price = spy_closes[-1]
    drawdown = (price / high20 - 1) * 100

    # Drawdown score: 0% drawdown = 80; -8% drawdown = 20
    drawdown_score = max(0, min(100, 80 + drawdown * 7.5))

    vixy_price = None
    vix_stress_score = None
    if vix_value is not None:
        # Mirror the VIX score curve for stress (lower score = more fear)
        vix_stress_score = _vix_to_score(vix_value)
        score = (drawdown_score + vix_stress_score) / 2
    elif VIX_PROXY_SYMBOL in bars and len(bars[VIX_PROXY_SYMBOL]) >= 1:
        vixy_price = [b["c"] for b in bars[VIX_PROXY_SYMBOL]][-1]
        if vixy_price < 22:
            vixy_score = 70.0
        elif vixy_price < 30:
            vixy_score = 55.0
        elif vixy_price < 45:
            vixy_score = 35.0
        elif vixy_price < 70:
            vixy_score = 18.0
        else:
            vixy_score = 5.0
        score = (drawdown_score + vixy_score) / 2
    else:
        score = drawdown_score

    return {
        "score": round(score, 2),
        "spy_drawdown_20d_pct": round(drawdown, 2),
        "vixy_price": vixy_price,
        "vix_stress_score": round(vix_stress_score, 2) if vix_stress_score is not None else None,
    }


def fetch_alpaca_options_put_call_ratio(symbols: Optional[List[str]] = None, cfg: Optional[Dict] = None) -> Optional[Dict]:
    """
    Build a broad equity options put/call ratio from Alpaca options snapshots.
    Defaults to macro equity ETFs (SPY, QQQ, IWM) to avoid structural put skew
    in defensive/sector ETFs used for hedging. Uses daily bar volume across all
    active option expirations for each underlying.
    High aggregate ratio = fear (low score); low ratio = complacency (high score).
    """
    cfg = cfg or find_config()
    symbols = symbols or BROAD_OPTIONS_SYMBOLS
    headers = {
        "APCA-API-KEY-ID": cfg["api_key"],
        "APCA-API-SECRET-KEY": cfg["api_secret"],
        "Accept": "application/json",
    }

    def classify_option_kind(sym: str) -> Optional[str]:
        # SPY261207C00704000 -> C; SPY261207P00704000 -> P
        m = re.search(r"[CP]\d{5,8}$", sym)
        return m.group(0)[0] if m else None

    total_put_vol = 0
    total_call_vol = 0
    by_symbol = {}

    for symbol in symbols:
        put_vol = 0
        call_vol = 0
        token = None
        pages = 0
        max_pages = 6
        base_url = f"https://data.alpaca.markets/v1beta1/options/snapshots/{symbol}"

        while pages < max_pages:
            url = base_url + (f"?feed=indicative&page_token={token}" if token else "?feed=indicative")
            try:
                resp = requests.get(url, headers=headers, timeout=20)
                if resp.status_code != 200:
                    logger.warning("Alpaca options snapshot HTTP %s for %s: %s", resp.status_code, symbol, resp.text[:120])
                    break
                data = resp.json()
                snaps = data.get("snapshots", {})
                for sym, snap in snaps.items():
                    kind = classify_option_kind(sym)
                    if not kind:
                        continue
                    vol = snap.get("dailyBar", {}).get("v", 0) or 0
                    if kind == "P":
                        put_vol += vol
                    elif kind == "C":
                        call_vol += vol
                token = data.get("next_page_token")
                pages += 1
                if not token:
                    break
            except Exception as e:
                logger.warning("Alpaca options put/call fetch failed for %s: %s", symbol, e)
                break

        if call_vol > 0:
            by_symbol[symbol] = {
                "put_volume": put_vol,
                "call_volume": call_vol,
                "ratio": round(put_vol / call_vol, 4),
            }
        total_put_vol += put_vol
        total_call_vol += call_vol

    if total_call_vol == 0:
        return None

    ratio = total_put_vol / total_call_vol
    # Macro equity ETF options baseline ~0.75–0.95. SPY+QQQ+IWM typically
    # leans slightly call-heavy in rallies and put-heavy in selloffs.
    if ratio >= 1.30:
        score = 15.0
    elif ratio >= 1.10:
        score = 30.0
    elif ratio >= 0.90:
        score = 50.0
    elif ratio >= 0.75:
        score = 70.0
    else:
        score = 85.0

    return {
        "ratio": round(ratio, 4),
        "put_volume": total_put_vol,
        "call_volume": total_call_vol,
        "symbols": by_symbol,
        "score": round(score, 2),
        "source": "alpaca_broad_equity_options",
    }


# Legacy CBOE fetch kept for reference. Their public S3 endpoints currently return 403.
def fetch_cboe_put_call_ratio() -> Optional[Dict]:
    """
    Fetch CBOE equity put/call ratio (delayed, market-wide).
    High put/call ratio = fear (low score), low ratio = complacency (high score).
    """
    urls = [
        "https://cdn.cboe.com/api/global/us_indices/daily/CBOE_PUT_CALL_RATIO.json",
        "https://cdn.cboe.com/api/global/us_indices/daily/CBOE_EQUITY_PUT_CALL_RATIO.json",
    ]
    for url in urls:
        try:
            resp = requests.get(url, timeout=15)
            if resp.status_code != 200:
                continue
            data = resp.json()
            if not data or "data" not in data or not data["data"]:
                continue
            latest = data["data"][-1]
            ratio = float(latest.get("ratio", 0))
            if ratio >= 1.10:
                score = 15.0
            elif ratio >= 0.95:
                score = 30.0
            elif ratio >= 0.85:
                score = 50.0
            elif ratio >= 0.75:
                score = 70.0
            else:
                score = 85.0
            return {"ratio": ratio, "date": latest.get("date"), "score": round(score, 2)}
        except Exception as e:
            logger.warning("CBOE put/call fetch failed for %s: %s", url, e)
    return None


def smooth_options_put_call_ratio(raw: Dict, output_dir: Path) -> Dict:
    """
    Maintain a rolling 5-day SMA of the broad equity options put/call ratio
    to dampen single-session 0DTE / expiration noise.
    """
    hist_path = output_dir / "options_pc_history.json"
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    ratio = raw.get("ratio")
    history = []
    if hist_path.exists():
        try:
            history = json.loads(hist_path.read_text(encoding="utf-8"))
            if not isinstance(history, list):
                history = []
        except Exception:
            history = []

    # Append today if available and not already recorded
    if ratio is not None:
        history = [h for h in history if h.get("date") != today]
        history.append({"date": today, "ratio": round(ratio, 4)})

    # Keep last 30 days but use last 5 for SMA
    history = history[-30:]
    try:
        hist_path.write_text(json.dumps(history, indent=2), encoding="utf-8")
    except Exception as e:
        logger.warning("Failed to write options P/C history: %s", e)

    recent = history[-5:]
    if len(recent) >= 3:
        avg_ratio = sum(h["ratio"] for h in recent) / len(recent)
    elif recent:
        avg_ratio = recent[-1]["ratio"]
    else:
        avg_ratio = ratio if ratio is not None else 1.0

    avg_ratio = round(avg_ratio, 4)
    # Same scoring logic as raw but applied to smoothed ratio
    if avg_ratio >= 1.30:
        score = 15.0
    elif avg_ratio >= 1.10:
        score = 30.0
    elif avg_ratio >= 0.90:
        score = 50.0
    elif avg_ratio >= 0.75:
        score = 70.0
    else:
        score = 85.0

    smoothed = dict(raw)
    smoothed["ratio"] = avg_ratio
    smoothed["raw_ratio"] = ratio
    smoothed["score"] = round(score, 2)
    smoothed["smoothed_days"] = len(recent)
    smoothed["source"] = "alpaca_broad_equity_options_5d_sma"
    return smoothed


def update_market_radar_history(
    output_dir: Path,
    fgi: float,
    regime: str,
    signal: str,
    signal_label: str,
    trend_regime: str,
    components: Dict,
) -> None:
    """
    Append the latest radar reading to a rolling history file for charting.
    Stores daily snapshots up to 365 days.
    """
    hist_path = output_dir / "market_radar_history.json"
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        history = json.loads(hist_path.read_text(encoding="utf-8")) if hist_path.exists() else []
        if not isinstance(history, list):
            history = []
    except Exception:
        history = []

    record = {
        "date": today,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "fgi": round(fgi, 2),
        "regime": regime,
        "signal": signal,
        "signal_label": signal_label,
        "trend_regime": trend_regime,
        "lenses": {
            k: round(v.get("score", v), 2) if isinstance(v, dict) else round(v, 2)
            for k, v in components.get("lenses", {}).items()
        },
    }
    history = [h for h in history if h.get("date") != today]
    history.append(record)
    history = history[-365:]
    try:
        hist_path.write_text(json.dumps(history, indent=2), encoding="utf-8")
    except Exception as e:
        logger.warning("Failed to write radar history: %s", e)


def compute_safe_haven(bars: Dict[str, List[Dict]], fred_t10y2y: Optional[float] = None) -> Dict:
    """
    Safe-haven demand proxy.
    - TLT 20-day return vs SPY 20-day return: bonds outperforming stocks = fear.
    - 10Y-2Y yield curve slope from FRED: flatter/inverted = fear.
    """
    tlt = bars.get("TLT", [])
    spy = bars.get("SPY", [])
    tlt_ret = None
    spy_ret = None
    if len(tlt) >= 20 and len(spy) >= 20:
        tlt_ret = (tlt[-1]["c"] / tlt[-20]["c"] - 1) * 100
        spy_ret = (spy[-1]["c"] / spy[-20]["c"] - 1) * 100

    if tlt_ret is not None and spy_ret is not None:
        # TLT outperforming SPY by 2%+ = high fear; SPY outperforming TLT by 4%+ = greed
        rel = tlt_ret - spy_ret
        if rel >= 3:
            rel_score = 20.0
        elif rel >= 1.5:
            rel_score = 35.0
        elif rel >= -1:
            rel_score = 50.0
        elif rel >= -3:
            rel_score = 70.0
        else:
            rel_score = 85.0
    else:
        rel = None
        rel_score = 50.0

    # Yield curve: steep (>1.0%) = greed; flat/inverted (<0%) = fear
    if fred_t10y2y is not None:
        if fred_t10y2y <= 0.0:
            curve_score = 20.0
        elif fred_t10y2y <= 0.4:
            curve_score = 35.0
        elif fred_t10y2y <= 0.9:
            curve_score = 50.0
        elif fred_t10y2y <= 1.5:
            curve_score = 70.0
        else:
            curve_score = 85.0
    else:
        fred_t10y2y = None
        curve_score = 50.0

    score = round((rel_score + curve_score) / 2, 2)
    freshness = "EOD T+1" if fred_t10y2y is not None else "daily close"
    return {
        "score": score,
        "tlt_20d_return_pct": round(tlt_ret, 2) if tlt_ret is not None else None,
        "spy_20d_return_pct": round(spy_ret, 2) if spy_ret is not None else None,
        "tlt_spy_spread_pct": round(rel, 2) if rel is not None else None,
        "t10y2y_pct": round(fred_t10y2y, 2) if fred_t10y2y is not None else None,
        "source": "tlt_spy_spread_fred_curve",
        "freshness": freshness,
    }


def compute_vix_term_structure(bars: Dict[str, List[Dict]]) -> Dict:
    """
    Proxy for VIX term structure using VIXY (short-term VIX futures) and VIXM (mid-term).
    Backwardation (short > mid) = fear; contango (short < mid) = complacency.
    """
    if "VIXY" not in bars or "VIXM" not in bars or len(bars["VIXY"]) < 5 or len(bars["VIXM"]) < 5:
        return {"score": 50.0, "vixy_price": None, "vixm_price": None, "spread_pct": None}
    vixy = [b["c"] for b in bars["VIXY"]][-1]
    vixm = [b["c"] for b in bars["VIXM"]][-1]
    spread = (vixy / vixm - 1) * 100
    # Backwardation >5% = fear ~25; contango <-5% = greed ~75
    score = max(0, min(100, 50 - spread * 5))
    return {
        "vixy_price": vixy,
        "vixm_price": vixm,
        "spread_pct": round(spread, 2),
        "score": round(score, 2),
    }


def compute_sector_conviction(bars: Dict[str, List[Dict]]) -> List[Dict]:
    """
    Compute sector relative strength vs SPY over 20/60/120 days.
    Returns sorted list by composite conviction score descending.
    """
    if "SPY" not in bars or len(bars["SPY"]) < 21:
        return []

    spy_closes = [b["c"] for b in bars["SPY"]]

    sectors = []
    for name, sym in SECTOR_ETFS.items():
        if sym not in bars or len(bars[sym]) < 21:
            continue
        closes = [b["c"] for b in bars[sym]]
        price = closes[-1]

        rs20 = (price / spy_closes[-1]) / (closes[-21] / spy_closes[-21]) - 1 if len(closes) >= 21 and len(spy_closes) >= 21 else 0
        rs60 = (price / spy_closes[-1]) / (closes[-61] / spy_closes[-61]) - 1 if len(closes) >= 61 and len(spy_closes) >= 61 else 0
        rs120 = (price / spy_closes[-1]) / (closes[-121] / spy_closes[-121]) - 1 if len(closes) >= 121 and len(spy_closes) >= 121 else 0

        # Momentum of the sector itself
        mom20 = (price / closes[-21] - 1) * 100 if len(closes) >= 21 else 0

        # Composite: stronger weight to intermediate RS
        conviction = rs60 * 40 + rs20 * 30 + rs120 * 15 + mom20 * 1.5
        conviction = max(-100, min(100, conviction))

        sectors.append({
            "sector": name,
            "symbol": sym,
            "price": price,
            "rs_20d_pct": round(rs20 * 100, 2),
            "rs_60d_pct": round(rs60 * 100, 2),
            "rs_120d_pct": round(rs120 * 100, 2),
            "momentum_20d_pct": round(mom20, 2),
            "conviction": round(conviction, 2),
        })

    sectors.sort(key=lambda x: x["conviction"], reverse=True)
    return sectors


def load_bot_universe_health(market_trend: Dict) -> Dict:
    """
    Read watchlist readiness scores from existing pipeline output.
    Cap the contribution when SPY/QQQ are below 50-day SMA so it does not override macro fear.
    """
    score = 50.0
    strong = 0
    avg = None
    total = 0

    watchlist_paths = [
        OPT_STONK_AI / "dm_paper" / "sleeve_watchlist.json",
        WORKSPACE / "dm_paper" / "sleeve_watchlist.json",
        OPT_STONK_AI / "live" / "ai_watchlist_live.json",
        WORKSPACE / "live" / "ai_watchlist_live.json",
    ]
    for p in watchlist_paths:
        if not p.exists():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            entries = []
            if isinstance(data, dict):
                entries = data.get("watchlist", [])
                if not entries and isinstance(data.get("prices"), dict):
                    entries = list(data["prices"].values())
                if not isinstance(entries, list):
                    entries = list(entries) if hasattr(entries, "__iter__") else []
            elif isinstance(data, list):
                entries = data

            readiness_scores = []
            for e in entries:
                if isinstance(e, dict) and e.get("readiness_score") is not None:
                    readiness_scores.append(float(e["readiness_score"]))

            if readiness_scores:
                avg = sum(readiness_scores) / len(readiness_scores)
                strong = sum(1 for r in readiness_scores if r >= 72)
                total = len(readiness_scores)
                score = round(min(100, avg * 1.1), 2)
                break
        except Exception as e:
            logger.warning("Could not parse %s: %s", p, e)

    # Cap: if SPY or QQQ below 50-day SMA, do not let Bot universe read above neutral 50.
    spy_below_50 = market_trend.get("SPY", {}).get("sma50") and market_trend["SPY"]["price"] < market_trend["SPY"]["sma50"]
    qqq_below_50 = market_trend.get("QQQ", {}).get("sma50") and market_trend["QQQ"]["price"] < market_trend["QQQ"]["sma50"]
    if spy_below_50 or qqq_below_50:
        score = min(score, 50.0)

    return {
        "avg_readiness": round(avg, 2) if avg is not None else None,
        "strong_now_count": strong,
        "total": total,
        "score": round(score, 2),
    }


def load_bot_positioning() -> Dict:
    """
    Read live Bot sleeve state.
    """
    state_paths = [
        OPT_STONK_AI / "dm_paper" / "sleeve_state.json",
        WORKSPACE / "dm_paper" / "sleeve_state.json",
    ]
    for p in state_paths:
        if not p.exists():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            equity = float(data.get("equity", 0))
            cash = float(data.get("cash", 0))
            holdings = data.get("holdings", {})
            cash_pct = (cash / equity * 100) if equity else 0.0
            position_count = max(0, len([h for h in holdings if h != "CASH"]))

            # Bot positioning score: lower cash + more positions = higher risk appetite
            # Cash 0% = 100, cash 100% = 0
            positioning_score = max(0, min(100, 100 - cash_pct))

            return {
                "equity": equity,
                "cash": cash,
                "cash_pct": round(cash_pct, 2),
                "position_count": position_count,
                "score": round(positioning_score, 2),
                "mode": data.get("mode", "paper"),
                "source": data.get("source", "alpaca"),
                "last_rebalance_at": data.get("last_rebalance_at"),
            }
        except Exception as e:
            logger.warning("Could not parse %s: %s", p, e)

    return {"equity": None, "cash": None, "cash_pct": None, "position_count": 0, "score": 50.0}


def determine_regime(fgi: float, confidence: float) -> Tuple[str, str]:
    """
    Map Fear & Greed index to contrarian regime label.
    Extreme fear = Accumulate (buy the panic); extreme greed = Defend (protect capital).
    """
    if fgi <= REGIME_ACCUMULATE_MAX:
        label = "Accumulate"
    elif fgi <= REGIME_HOLD_MAX:
        label = "Hold"
    elif fgi <= REGIME_REDUCE_MAX:
        label = "Reduce"
    else:
        label = "Defend"

    if confidence >= 80:
        conf_label = "High"
    elif confidence >= 55:
        conf_label = "Medium"
    else:
        conf_label = "Low"

    return label, conf_label


def fear_greed_label(fgi: float) -> str:
    """Human-readable Fear & Greed intensity label.

    Aligned to the Market Radar gauge zones / methodology:
      0-20 Extreme Fear, 21-40 Fear, 41-60 Neutral/Caution,
      61-80 Greed, 81-100 Extreme Greed.
    """
    if fgi > 80:
        return "Extreme Greed"
    if fgi > 60:
        return "Greed"
    if fgi > 40:
        return "Neutral / Caution"
    if fgi > 20:
        return "Fear"
    return "Extreme Fear"


def _load_fgi_history(output_dir: Path) -> List[Dict]:
    """Load persisted FGI observations for persistence-based confirmation."""
    path = output_dir / "fgi_history.json"
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data[-90:]
    except Exception:
        pass
    return []


def _save_fgi_history(output_dir: Path, history: List[Dict]) -> None:
    path = output_dir / "fgi_history.json"
    try:
        tmp_path = path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(history[-365:], indent=2), encoding="utf-8")
        tmp_path.replace(path)
    except Exception as e:
        logger.warning("Failed to write FGI history: %s", e)


def _ema50_change_5d(history: List[Dict]) -> Optional[float]:
    """Compute 5-day change in 50-EMA participation from persisted history."""
    series = [h.get("ema50_pct") for h in history if h.get("ema50_pct") is not None]
    if len(series) >= 5:
        return series[-1] - series[-5]
    return None


def _fgi_zone(fgi: float) -> str:
    if fgi >= 80:
        return "extreme_greed"
    if fgi >= 60:
        return "greed"
    if fgi >= 40:
        return "neutral"
    if fgi > 20:
        return "fear"
    return "extreme_fear"


def _fgi_zone_exposure(fgi: float) -> Tuple[str, float]:
    """Contrarian zone → Bot Regime → exposure target.

    Boundaries are strict greater-than so exact FGI = 80 maps to Greed (not Defensive),
    matching the on-page gauge zones (0-20, 21-40, 41-60, 61-80, 81-100).
    """
    if fgi > 80:
        return "Defensive", REGIME_EXPOSURE_TARGETS["Defensive"]
    if fgi > 60:
        return "Trim", REGIME_EXPOSURE_TARGETS["Trim"]
    if fgi > 40:
        return "Caution / Hold", REGIME_EXPOSURE_TARGETS["Caution / Hold"]
    if fgi > 20:
        return "Accumulate", REGIME_EXPOSURE_TARGETS["Accumulate"]
    return "Aggressive Accumulate", REGIME_EXPOSURE_TARGETS["Aggressive Accumulate"]


def derive_bot_regime(
    fgi: float,
    primary_trend: Dict,
    internal_breadth: Dict,
    vol_credit: Dict,
    output_dir: Path,
) -> Tuple[str, Dict]:
    """
    Derive the Bot Regime from the Fear & Greed Index using a contrarian stance.

    The Bot fades the crowd:
      - Aggressive Accumulate: FGI <= 20 (Extreme Fear) after confirmation
      - Accumulate:            FGI 21-40 (Fear) after confirmation
      - Caution / Hold:        FGI 41-60 (Neutral / Caution)
      - Trim:                  FGI 61-80 (Greed)
      - Defensive:             FGI >= 81 (Extreme Greed)

    Regime changes require REGIME_PERSISTENCE_DAYS in the new zone to avoid
    whipsaws. A VIX + term-structure crash override forces Defensive immediately.
    """
    history = _load_fgi_history(output_dir)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # Crash override: immediate Defensive regardless of FGI.
    vix_value = vol_credit.get("vix_value")
    vix_term_ratio = vol_credit.get("vix_term_ratio")
    crash_override = (
        vix_value is not None
        and vix_term_ratio is not None
        and vix_value > REGIME_CRASH_VIX_LEVEL
        and vix_term_ratio > REGIME_CRASH_VIX_TERM_MAX
    )
    if crash_override:
        return "Defensive", {
            "confirmed": True,
            "reason": f"Crash override: VIX {vix_value:.2f} / term {vix_term_ratio:.3f}",
            "persistence_days": 0,
            "crash_override": True,
        }

    # Persist today's FGI zone and breadth participation.
    ema50_pct = internal_breadth.get("ema50", {}).get("pct")
    history = [h for h in history if h.get("date") != today]
    history.append({
        "date": today,
        "fgi": fgi,
        "zone": _fgi_zone(fgi),
        "ema50_pct": ema50_pct,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })
    _save_fgi_history(output_dir, history)

    zone = _fgi_zone(fgi)

    # Count consecutive days in the current FGI zone.
    days_in_zone = 0
    for h in reversed(history):
        if h.get("zone") == zone:
            days_in_zone += 1
        else:
            break

    confirmed = days_in_zone >= REGIME_PERSISTENCE_DAYS

    # Persistence confirmation: require N consecutive days in the zone before
    # moving to an Accumulate or Defensive stance. Unconfirmed fear/greed stays
    # in Caution / Hold to avoid catching falling knives / false euphoria.
    target_regime, target_exposure = _fgi_zone_exposure(fgi)
    if confirmed:
        regime = target_regime
        reason = f"FGI {fgi:.1f} in {zone}; confirmed {days_in_zone} day(s) → {regime}"
    else:
        regime = "Caution / Hold"
        reason = (
            f"FGI {fgi:.1f} in {zone} → target {target_regime}, "
            f"awaiting {REGIME_PERSISTENCE_DAYS}-day confirmation (currently {days_in_zone})"
        )

    details = {
        "confirmed": confirmed,
        "persistence_days": days_in_zone,
        "persistence_required": REGIME_PERSISTENCE_DAYS,
        "zone": zone,
        "reason": reason,
        "target_regime": target_regime,
        "target_exposure": target_exposure,
        "crash_override": False,
    }
    return regime, details


def derive_signal(fgi: float, confidence: float, trend_regime: str = "unknown") -> Tuple[str, str, str]:
    """
    Translate Fear & Greed index into an actionable market signal.
    Contrarian: low FGI -> buy, high FGI -> sell. Three simple signals only.
    Trend guard: extreme fear in a bear trend is labeled Accumulate / wait for trend repair,
    not an immediate Buy, to avoid catching falling knives.
    """
    if fgi <= 40:
        if trend_regime == "bear":
            return "hold", "Hold (wait for trend repair)", "high" if fgi <= 20 else "medium"
        return "buy", "Buy", "high" if fgi <= 20 else "medium"
    if fgi <= 60:
        return "hold", "Hold", "medium"
    return "sell", "Sell", "high"


def compose_market_brief(
    fgi: float,
    fg_label: str,
    regime: str,
    signal: str,
    signal_label: str,
    lenses: Dict,
    components: Dict,
    sector_conviction: List[Dict],
    trend_regime: str = "unknown",
) -> str:
    """
    Compose a refined, two-paragraph market brief.
    This fallback mirrors the structured, measured voice of the LLM brief so that
    a guard rejection does not make the page appear to revert to a dated style.
    """
    br = components.get("breadth", {})
    vol = components.get("volatility", {})
    opt = components.get("options_fear", {})
    cr = components.get("credit", {})

    breadth_pct = br.get("sma50", {}).get("pct")
    vix_val = vol.get("vix_value")
    pcr = opt.get("ratio")
    hy_oas = cr.get("spread_bp") or cr.get("ratio")

    # Paragraph one: open with the exact FGI value and label, set the mood.
    if fgi <= 25:
        if trend_regime == "bear":
            para1 = (
                f"The Fear & Greed Index is {fgi}, deep in Extreme Fear territory, and the "
                "trend is still damaged. Fear is running hot, but this is not yet a green light; "
                "wait for the trend to stabilize before treating the washout as a buy."
            )
        else:
            para1 = (
                f"The Fear & Greed Index is {fgi}, deep in Extreme Fear territory, and the market "
                "is washing out weak hands. That's usually when the best entry prices appear, even "
                "before the crowd feels safe again."
            )
    elif fgi <= 40:
        para1 = (
            f"The Fear & Greed Index is {fgi} in Fear territory, so the tape is shaky without being "
            "broken. This is the wait-and-see zone: keep cash ready and resist the urge to force trades."
        )
    elif fgi <= 60:
        if trend_regime == "bear":
            para1 = (
                f"The Fear & Greed Index is {fgi} in Neutral territory, but the bigger trend is "
                "under pressure. Don't confuse a quiet tape with safety — rallies here remain suspect."
            )
        else:
            para1 = (
                f"The Fear & Greed Index is {fgi} in Neutral territory, and the market is calm enough "
                "to breed complacency. Rallies in this mood tend to be fragile, so hold positions but don't chase."
            )
    else:
        para1 = (
            f"The Fear & Greed Index is {fgi} in Greed territory, and euphoria rarely ends cleanly. "
            "This is the time to raise cash and protect gains, not swing for more."
        )

    # Paragraph two: conflicting signals, rotation, dispersion.
    conflict = None
    if vix_val is not None:
        if vix_val >= 25 and fgi > 55:
            conflict = "Volatility is warning of real fear beneath the surface."
        elif vix_val < 18 and fgi <= 40:
            conflict = "Yet volatility is asleep, so panic isn't pricing in."
    if not conflict and breadth_pct is not None:
        if breadth_pct < 45 and fgi > 55:
            conflict = "Beneath the calm, breadth is thinning fast."
        elif breadth_pct >= 65 and fgi <= 40:
            conflict = "Under the surface, participation is actually broadening."
    if not conflict and pcr is not None:
        if pcr >= 1.1 and fgi > 55:
            conflict = "Options traders are hedging aggressively despite the calm."
        elif pcr <= 0.7 and fgi <= 40:
            conflict = "Yet options flow is oddly bullish, a contrarian hint."
    if not conflict and hy_oas is not None and isinstance(hy_oas, (int, float)):
        if hy_oas >= 400 and fgi > 55:
            conflict = "Credit markets are pricing stress that equities ignore."
        elif hy_oas < 330 and fgi <= 40:
            conflict = "Credit spreads are tight, so the bond market isn't panicking."

    leading = [s["sector"] for s in sector_conviction[:2]] if sector_conviction else []
    rotation = ""
    if leading:
        rotation = f" Rotation favors {', '.join(leading)}."

    ew_spread = br.get("equal_weight_spread_pct")
    disp_note = ""
    if ew_spread is not None:
        direction = "broadening" if ew_spread >= 0 else "narrowing"
        disp_note = f" Equal-weight breadth is {direction} ({ew_spread:+.1f}% vs SPY)."

    para2 = (conflict or "").strip()
    if not para2:
        if fgi <= 25:
            para2 = "Until breadth expands and the trend turns, patience is the only position worth adding."
        elif fgi <= 40:
            para2 = "Let the market prove it can hold support before committing new capital."
        elif fgi <= 60:
            para2 = "Watch whether leadership broadens or narrows from here; that will reveal the next leg."
        else:
            para2 = "Tighten stops and watch for the first cracks in high-beta leadership."

    if rotation:
        para2 = f"{para2}{rotation}"
    if disp_note:
        para2 = f"{para2}{disp_note}"

    return f"{para1}\n\n{para2}"


# Provider for LLM market briefs: DeepInfra DeepSeek-V4-Flash.
# Override with OPENCLAW_LLM_URL/OPENCLAW_LLM_KEY/OPENCLAW_LLM_MODEL.
_LLM_DEEPINFRA_BASE = "https://api.deepinfra.com/v1/openai"
_LLM_DEEPINFRA_MODEL = "deepseek-ai/DeepSeek-V4-Flash"
_LLM_DEEPINFRA_KEY_FILE = "/opt/stonk-ai/.secrets/deepinfra_narrative.key"


def _llm_provider_chain() -> list[tuple[str, str, str]]:
    api_url = os.getenv("OPENCLAW_LLM_URL") or os.getenv("STONKBOT_LLM_BASE")
    api_key = os.getenv("OPENCLAW_LLM_KEY") or os.getenv("STONKBOT_LLM_KEY")
    model = os.getenv("OPENCLAW_LLM_MODEL") or os.getenv("STONKBOT_LLM_MODEL") or ""
    key_file = os.getenv("STONKBOT_LLM_KEY_FILE") or _LLM_DEEPINFRA_KEY_FILE
    if api_url:
        return [(api_url, model or _LLM_DEEPINFRA_MODEL, api_key or key_file)]
    return [(_LLM_DEEPINFRA_BASE, _LLM_DEEPINFRA_MODEL, key_file)]


def _extract_fgi_mentions(text: str) -> list[tuple[float, str]]:
    """Find explicit Fear & Greed Index / FGI numeric mentions and their labels."""
    import re
    mentions = []
    label_alts = r"Extreme\s+(?:Fear|Greed)|Euphoria|Greed|Neutral|Fear"
    # Match the FGI keyword (with optional suffix) followed tightly by a value
    # verb and the number, so unrelated numbers later in the same sentence don't match.
    pattern = re.compile(
        r"(?:fear\s*(?:&|and)\s*greed(?:\s+(?:index|indicator|gauge|reading|level))?|fgi\b)"
        r"(?:\s+(?:at|is|sits|reads|stands|registers|shows|measures|of|=))?"
        r"\s*(?:exactly|approximately|about|roughly|around|near)?\s*"
        r"([0-9]+(?:\.[0-9]+)?)"
        r"(?:[^.,;!?]{0,20})?"
        f"(?:\\b({label_alts})\\b)?",
        re.IGNORECASE,
    )
    for m in pattern.finditer(text):
        try:
            val = float(m.group(1))
        except (TypeError, ValueError):
            continue
        label = (m.group(2) or "").strip()
        mentions.append((val, label))
    return mentions


def _fgi_label_from_index(fgi: float) -> str:
    """Canonical FGI label matching the on-page gauge zones."""
    if fgi > 80:
        return "Extreme Greed"
    if fgi > 60:
        return "Greed"
    if fgi > 40:
        return "Neutral / Caution"
    if fgi > 20:
        return "Fear"
    return "Extreme Fear"


def _extract_component_score_mentions(text: str) -> list[tuple[float, str]]:
    """Find explicit component score mentions and their band labels in either order.

    Only count label/score pairs when the label is one of the canonical band labels
    AND the word 'score' (or 'composite') appears within 8 words of the number.
    This avoids false positives like 'the Greed band' (where 68.55 is the FGI, not a component).
    """
    import re
    mentions = []
    band_labels = r"Stress|Caution|Neutral|Favorable"
    score_ctx = r"(?:\b(?:score|composite)\b(?:\s+(?:of\s+)?)?)"
    # Pattern 1: score/composite [of] X ... label (within 8 words)
    p1 = re.compile(
        score_ctx
        + r"([0-9]+(?:\.[0-9]+)?)"
        + r"(?:\s+\w+){0,8}?"
        + r"(?:\b(" + band_labels + r")\b)",
        re.IGNORECASE,
    )
    # Pattern 2: label ... score/composite [of] X (within 8 words)
    p2 = re.compile(
        r"(?:\b(" + band_labels + r")\b)"
        + r"(?:\s+\w+){0,8}?"
        + score_ctx
        + r"([0-9]+(?:\.[0-9]+)?)",
        re.IGNORECASE,
    )
    for p in (p1, p2):
        for m in p.finditer(text):
            try:
                val = float(m.group(1))
            except (TypeError, ValueError):
                continue
            label = (m.group(2) or "").strip()
            mentions.append((val, label))
    return mentions


def _llm_brief_is_hallucinated(text: str, fgi: float, fg_label: Optional[str] = None,
                               components: dict | None = None,
                               macro_dates: dict | None = None) -> tuple[bool, str]:
    """Return (True, reason) if the brief cites a materially different FGI value or label,
    a component score with a mismatched band label, uses banned legacy vocabulary,
    or mentions macro dates not in the calendar or already past."""
    if not text:
        return False, "empty"
    # Ban legacy lens names. "Greed"/"Extreme Greed" are valid FGI labels and
    # are validated separately against the actual FGI value; only the legacy
    # component names "Trend & Stress" / "Market Breadth" should be rejected here.
    banned_legacy = ["trend & stress", "market breadth"]
    lowered = text.lower()
    for term in banned_legacy:
        if term in lowered:
            return True, f"legacy term: {term}"
    if fgi is not None:
        expected_label = (fg_label or _fgi_label_from_index(fgi)).lower().replace(" ", "")
        mentions = _extract_fgi_mentions(text)
        for val, label in mentions:
            if abs(val - fgi) > 3:
                return True, f"fgi value mismatch: {val} vs {fgi}"
            if label:
                norm = label.lower().replace(" ", "")
                if expected_label not in norm and norm not in expected_label:
                    return True, f"fgi label mismatch: {label} vs {expected_label}"
    # Validate component score/band label pairs
    comp_mentions = _extract_component_score_mentions(text)
    for val, label in comp_mentions:
        expected = get_band_label(val)
        if expected.lower() != label.lower():
            return True, f"component label mismatch: {val} labelled {label}, expected {expected}"
    # Validate macro dates mentioned in the brief
    if macro_dates:
        ny_now = datetime.now(ZoneInfo("America/New_York"))
        et_today = ny_now.date().isoformat()
        cal_dates = {e["date"] for e in MACRO_CALENDAR}
        # Extract date-like strings from the text (YYYY-MM-DD, Month DD, Month DDth, Jan 7th, etc.)
        # This is heuristic - we look for month names + day patterns
        month_map = {
            "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
            "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
            "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8,
            "sep": 9, "oct": 10, "nov": 11, "dec": 12
        }
        # Find patterns like "January 7th", "Jan 7", "January 7", "Jan. 7"
        date_pattern = r'\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b'
        for match in re.finditer(date_pattern, lowered):
            day = int(match.group(1))
            month_start = match.start()
            # Determine month from the matched text
            month_str = lowered[month_start:month_start+3].strip()
            month = month_map.get(month_str.rstrip('.'))
            if month:
                year = ny_now.year
                # If the date would be in the past by more than a month, assume next year
                try:
                    cand = date(year, month, day)
                    if cand < ny_now.date() - timedelta(days=30):
                        cand = date(year + 1, month, day)
                    iso = cand.isoformat()
                    # Check if this date exists in our macro calendar
                    if iso not in cal_dates:
                        # Also check if it's just a generic reference to a year (e.g., "January 2027")
                        # Only reject if it's specifically tied to an event name
                        event_context = lowered[max(0, month_start-40):month_start+40]
                        event_keywords = ["fomc", "minutes", "fed", "payrolls", "cpi", "inflation", "retail sales", "pce", "gdp"]
                        if any(kw in event_context for kw in event_keywords):
                            return True, f"macro date not in calendar: {iso}"
                    else:
                        # Check if the date is already past
                        if iso < et_today:
                            return True, f"macro date already passed: {iso}"
                except ValueError:
                    pass
    return False, "ok"


def generate_llm_brief(metrics_summary: str, fgi: Optional[float] = None, fg_label: Optional[str] = None, timeout: int = 45, macro_dates: dict | None = None) -> Optional[str]:
    """
    Try to generate a concise market brief via the configured LLM chain.
    Falls back to None if no LLM endpoint/key is configured or every call fails,
    or if the generated brief hallucinates the Fear & Greed level or macro dates.
    """
    system_prompt = (
        "You are the lead market strategist for a disciplined quantitative investment firm, "
        "writing an elegant morning market note for sophisticated retail investors. "
        "Compose 2–3 concise, flowing paragraphs in a polished investment-analyst voice. "
        "The prose should be measured, articulate, and structurally integrated — not a recitation of figures, "
        "but a narrative that explains what the market is doing, why it matters, and what a disciplined investor "
        "should watch next. Use a total of 8–14 sentences across the paragraphs (roughly 180–260 words). "
        "Vary sentence length and rhythm; employ precise, elevated vocabulary without needless jargon. "
        "Avoid hype, platitudes, bullet points, lists, and exclamation marks. "
        "Close with a clear, forward-looking observation rather than a generic summary. "
        "Separate paragraphs with a blank line. "
        "IMPORTANT: Use ONLY the Fear & Greed index value and label provided in the data. "
        "Do not round, re-label, or invent a different value. Do not call it CNN. "
        f"SCORING REFERENCE: every component score maps to a band label as follows: "
        f"{band_config()['prompt_reference']}. "
        "You must cite the exact score AND the exact band label from this mapping — never invent a different name. "
        "When citing scores, USE ONLY the modern engine components in the provided data: "
        "components.primary_trend.composite_score (Primary Trend), "
        "components.internal_breadth.overall_score (Internal Breadth), "
        "components.vol_credit.score (Volatility & Credit), "
        "lenses.options_sentiment.score (Options Sentiment), and "
        "components.fundamentals_score (Fundamentals). "
        "DO NOT refer to old legacy lenses such as 'Trend & Stress' or 'Market Breadth'."
    )
    et_today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    user_prompt = (
        f"Write a refined market radar brief. The Fear & Greed index is exactly {fgi} with label '{fg_label}'. "
        f"Begin the brief by citing that exact value and label once, then weave the data below into a cohesive, "
        f"eloquent narrative. Explain the most important market story, highlight any contradictions or tension between "
        f"the Primary Trend, Internal Breadth, Volatility & Credit, Options Sentiment, and Fundamentals scores, "
        f"and close with what to watch.\n\n{metrics_summary}\n\n"
        "Rules: write 2–3 concise, flowing paragraphs separated by blank lines, 8–14 sentences in total and roughly 180–260 words. "
        "Use a sophisticated but accessible tone. Mention the Fear & Greed index only at the opening; do not restate, round, re-label, or imply a different reading later. "
        "Cite ONLY the component scores and their band labels (Stress/Caution/Neutral/Favorable per the scoring reference). "
        "Do NOT use legacy lens names such as 'Trend & Stress' or 'Market Breadth'. "
        "If component scores conflict (e.g. Primary Trend Caution while Internal Breadth Favorable), name that tension explicitly. "
        f"Today is {et_today} US Eastern; the earnings_calendar and macro_dates in the data list ONLY upcoming events — "
        "refer to them strictly in future tense and never frame an already-reported event (e.g. earnings dated before today) as upcoming. "
        "Internal-breadth metrics (advance-decline, McClellan oscillator, 52-week highs/lows, percent of names above moving averages) are "
        "computed on the site's custom 503-name universe; they may differ from public trackers such as WSJ or StockCharts. "
        "When citing them, do not present them as the canonical market-wide figure. "
        "Do not use the abbreviation CNN."
    )

    headers_base = {"Content-Type": "application/json"}
    payload_base = {
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.45,
        "max_tokens": 650,
    }

    template_opening = (
        f"The Fear & Greed Index is {fgi}, firmly in '{fg_label}' territory, "
        if fg_label else
        f"The Fear & Greed Index is {fgi}. "
    )

    def _make_payload(retry: int) -> dict:
        """Build the payload; retry 1 forces the exact opening template."""
        sp, up = system_prompt, user_prompt
        if retry > 0:
            sp = (
                system_prompt +
                "\n\nMANDATORY OPENING: Start the first paragraph with EXACTLY this sentence: "
                f"'{template_opening.strip()}'"
            )
            up = (
                f"The Fear & Greed index is exactly {fgi} with label '{fg_label}'. "
                "Begin the brief with the MANDATORY OPENING sentence above. "
                "Then continue with 2–3 flowing paragraphs, 8–14 sentences, roughly 180–260 words, "
                "in an elegant investment-analyst voice. Do not round, re-label, or repeat the index later. "
                f"Today is {et_today} US Eastern: earnings_calendar and macro_dates list only upcoming events; "
                "never frame an already-reported event as upcoming. "
                "Internal-breadth metrics (advance-decline, McClellan oscillator, 52-week highs/lows, percent above moving averages) are "
                "site-computed on a custom 503-name universe and may differ from public trackers; cite them as such, not as canonical market-wide figures.\n\n" +
                metrics_summary
            )
        payload = {**payload_base, "messages": [{"role": "system", "content": sp}, {"role": "user", "content": up}]}
        if model:
            payload["model"] = model
        return payload

    for base_url, model, key_file_or_key in _llm_provider_chain():
        api_key = key_file_or_key
        if api_key and not api_key.startswith("sk-") and Path(api_key).is_file():
            try:
                api_key = Path(api_key).read_text(encoding="utf-8").strip()
            except Exception:
                api_key = ""
        if not api_key:
            continue
        headers = {**headers_base, "Authorization": f"Bearer {api_key}"}
        endpoint = base_url.rstrip("/") + "/chat/completions"
        for attempt in range(2):
            try:
                resp = requests.post(endpoint, json=_make_payload(attempt), headers=headers, timeout=timeout)
                if resp.status_code != 200:
                    logger.warning("LLM brief %s HTTP %s: %s", endpoint, resp.status_code, resp.text[:200])
                    break
                data = resp.json()
                text = None
                if "choices" in data and data["choices"]:
                    text = data["choices"][0].get("message", {}).get("content", "").strip()
                elif "response" in data:
                    text = data["response"].strip()
                elif "content" in data:
                    text = data["content"].strip()
                if not text:
                    break
                hallucinated, hallucination_reason = _llm_brief_is_hallucinated(text, fgi, fg_label, macro_dates=macro_dates)
                if hallucinated:
                    logger.warning("LLM brief attempt %s rejected (%s): %s", attempt + 1, hallucination_reason, text[:200])
                    continue
                return text
            except Exception as e:
                logger.warning("LLM brief %s attempt %s failed: %s", endpoint, attempt + 1, e)
                break
    return None


def run(cfg: Optional[Dict] = None, output_dir: Optional[Path] = None) -> Dict:
    cfg = cfg or find_config()
    output_dir = output_dir or (OPT_STONK_AI / "dm_paper")
    output_dir = Path(output_dir)

    # Load Bot watchlist symbols
    watchlist_symbols = []
    watchlist_path = OPT_STONK_AI / "dm_paper" / "sleeve_watchlist.json"
    if watchlist_path.exists():
        try:
            wl = json.loads(watchlist_path.read_text(encoding="utf-8"))
            watchlist_symbols = [e["symbol"] for e in wl.get("watchlist", []) if isinstance(e, dict)]
        except Exception as e:
            logger.warning("Failed to load watchlist symbols: %s", e)

    # Market data universe — full S&P 500 constituents for real breadth
    sp500_universe = load_sp500_universe()
    logger.info("S&P 500 breadth universe: %d constituents", len(sp500_universe))
    market_symbols = ["SPY", "QQQ", VIX_PROXY_SYMBOL, VIX3M_PROXY_SYMBOL, "RSP", "IEF", "GLD"] + list(CREDIT_PAIR) + list(SECTOR_ETFS.values()) + SAFE_HAVEN_SYMBOLS + BROAD_OPTIONS_SYMBOLS + sp500_universe
    all_symbols = list(set(market_symbols + watchlist_symbols))

    logger.info("Fetching daily bars for %d symbols", len(all_symbols))
    bars = fetch_daily_bars(all_symbols, cfg)

    # Load FMP cache for fundamental market breadth + earnings momentum
    fmp_cache = load_fmp_cache()
    fmp_cached_symbols = set(k.split(":")[0] for k in fmp_cache.keys() if ":" in k)
    fmp_breadth_symbols = sorted(set(sp500_universe) & fmp_cached_symbols)
    fmp_fundamental_breadth = compute_fmp_fundamental_breadth(fmp_cache, fmp_breadth_symbols)
    fmp_earnings_momentum = compute_fmp_earnings_momentum(fmp_cache, fmp_breadth_symbols)
    fmp_credit_quality = compute_fmp_credit_quality(fmp_cache, fmp_breadth_symbols)

    # Component calculations
    breadth = compute_market_breadth(bars, watchlist_symbols, universe_symbols=sp500_universe)
    market_trend = compute_market_trend(bars)
    fred_vix = fetch_live_vix()
    fred_vix_term = fetch_fred_vix_term()
    fred_credit = fetch_fred_credit_spread()
    fred_t10y2y = fetch_fred_yield_curve()
    volatility = compute_volatility(bars, market_trend, fred_vix)
    credit = compute_credit(bars, fred_credit, output_dir)
    market_stress = compute_market_stress(bars, market_trend, vix_value=volatility.get("vix_value"))
    options_fear_raw = fetch_alpaca_options_put_call_ratio(BROAD_OPTIONS_SYMBOLS, cfg)
    if options_fear_raw is None:
        options_fear_raw = {"ratio": None, "put_volume": None, "call_volume": None, "symbols": {}, "score": 50.0, "source": "fallback"}
    options_fear = smooth_options_put_call_ratio(options_fear_raw, output_dir)
    safe_haven = compute_safe_haven(bars, fred_t10y2y)
    sector_conviction = compute_sector_conviction(bars)
    bot_universe = load_bot_universe_health(market_trend)
    bot_positioning = load_bot_positioning()

    # Risk Appetite Index
    # Trend contribution: blend SPY and QQQ scores
    trend_score = (market_trend.get("SPY", {}).get("score", 50) + market_trend.get("QQQ", {}).get("score", 50)) / 2
    trend_regime = compute_trend_regime(market_trend)
    sector_trend_score = 50.0
    if sector_conviction:
        sector_trend_score = 50.0 + (sector_conviction[0]["conviction"] * 0.4)
        sector_trend_score = max(0, min(100, sector_trend_score))

    # Blend FMP fundamental breadth into market breadth lens (10% weight)
    fmp_fundamental_score = fmp_fundamental_breadth.get("overall_score", 50)
    fmp_earnings_score = fmp_earnings_momentum.get("overall_score", 50)
    fmp_credit_score = fmp_credit_quality.get("overall_score", 50)

    # Build consolidated 4-lens view
    # Include sector_trend and FMP fundamental breadth into breadth lens.
    # Include FMP earnings momentum and credit quality into credit_rates lens.
    trend_stress_score = round(
        (market_stress.get("score", 50) * 0.55) + (trend_score * 0.45), 2
    )
    breadth_score = round(
        (breadth.get("overall_score", 50) * 0.80) + (sector_trend_score * 0.10) + (fmp_fundamental_score * 0.10), 2
    )
    credit_rates_score = round(
        (credit.get("score", 50) * 0.50) + (safe_haven.get("score", 50) * 0.30) + (fmp_credit_score * 0.20), 2
    )
    options_sentiment_score = round(
        (options_fear.get("score", 50) * 0.80) + (bot_universe.get("score", 50) * 0.10) + (fmp_earnings_score * 0.10), 2
    )

    def lens_label(score: float) -> str:
        if score >= 75:
            return "Greedy"
        if score >= 55:
            return "Optimistic"
        if score >= 45:
            return "Neutral"
        if score >= 25:
            return "Fearful"
        return "Extreme Fear"

    lenses = {
        "trend_stress": {
            "score": trend_stress_score,
            "label": lens_label(trend_stress_score),
            "name": "Trend & Stress",
            "summary": "SPY drawdown, price trend, and short-term volatility pressure.",
        },
        "breadth": {
            "score": breadth_score,
            "label": lens_label(breadth_score),
            "name": "Market Breadth",
            "summary": "Price participation, equal-weight vs cap-weight spread, and corporate-health breadth.",
        },
        "credit_rates": {
            "score": credit_rates_score,
            "label": lens_label(credit_rates_score),
            "name": "Credit & Rates",
            "summary": "Corporate credit spreads, Treasury yield curve, and balance-sheet stress.",
        },
        "options_sentiment": {
            "score": options_sentiment_score,
            "label": lens_label(options_sentiment_score),
            "name": "Options Sentiment",
            "summary": "SPY+QQQ+IWM options put/call flow, Bot universe readiness, and earnings momentum.",
        },
    }

    # ------------------------------------------------------------------
    # Unified FGI + Bot Regime model (2026-12-16)
    # ------------------------------------------------------------------
    primary_trend = compute_primary_trend(bars)
    internal_breadth = compute_internal_breadth(bars, output_dir, universe_symbols=sp500_universe)
    vol_credit = compute_vol_credit_regime(bars, fred_vix, fred_vix_term, fred_credit)

    # Fundamentals lens: blend FMP breadth, earnings momentum, and credit quality.
    fundamentals_score = round(
        (fmp_fundamental_score * 0.40)
        + (fmp_earnings_score * 0.35)
        + (fmp_credit_score * 0.25),
        2,
    )

    fgi, fgi_breakdown = compute_fgi_score(
        primary_trend, internal_breadth, vol_credit, options_sentiment_score, fundamentals_score
    )
    fgi = round(max(0, min(100, fgi)), 2)

    # Confidence: how aligned are the five macro lenses?
    lens_scores_for_confidence = [
        primary_trend.get("composite_score", 50),
        internal_breadth.get("overall_score", 50),
        vol_credit.get("score", 50),
        options_sentiment_score,
        fundamentals_score,
    ]
    mean_score = sum(lens_scores_for_confidence) / len(lens_scores_for_confidence)
    variance = sum((s - mean_score) ** 2 for s in lens_scores_for_confidence) / len(lens_scores_for_confidence)
    std = variance ** 0.5
    confidence = max(0, min(100, 100 - std * 1.5))
    if None in (breadth.get("sma20", {}).get("total"), credit.get("ratio")):
        confidence *= 0.85
    confidence = round(confidence, 2)

    fg_label = fear_greed_label(fgi)
    regime, regime_details = derive_bot_regime(fgi, primary_trend, internal_breadth, vol_credit, output_dir)
    regime_confidence = "High" if confidence >= 80 else "Medium" if confidence >= 55 else "Low"

    signal, signal_label, signal_strength = derive_signal(fgi, confidence, trend_regime)

    # Narrative line
    narrative = f"Fear & Greed reads {fg_label} ({fgi:.0f}). Bot regime: {regime}. Signal: {signal_label} ({signal})."

    # Add a fifth lens for fundamentals so the methodology matches the FGI weights.
    fred_key = os.getenv("FRED_API_KEY")
    macro_snapshot = compute_macro_snapshot(
        bars,
        fmp_cache,
        fmp_earnings_momentum,
        fred_key=fred_key,
        universe_symbols=sp500_universe,
    )

    macro_contradictions = compute_macro_contradictions(
        fgi,
        macro_snapshot,
        vol_credit,
        internal_breadth,
    )

    earnings_calendar = compute_earnings_calendar(sp500_universe, watchlist_symbols, output_dir)
    risk_rotation = compute_risk_rotation(bars, days=20)
    macro_dates = compute_macro_dates(lookahead_days=14)

    lenses = {
        "trend_stress": {
            "score": trend_stress_score,
            "label": lens_label(trend_stress_score),
            "name": "Trend & Stress",
            "summary": "SPY drawdown, price trend, and short-term volatility pressure.",
        },
        "breadth": {
            "score": breadth_score,
            "label": lens_label(breadth_score),
            "name": "Market Breadth",
            "summary": "Price participation, equal-weight vs cap-weight spread, and corporate-health breadth.",
        },
        "credit_rates": {
            "score": credit_rates_score,
            "label": lens_label(credit_rates_score),
            "name": "Credit & Rates",
            "summary": "Corporate credit spreads, Treasury yield curve, and balance-sheet stress.",
        },
        "options_sentiment": {
            "score": options_sentiment_score,
            "label": lens_label(options_sentiment_score),
            "name": "Options Sentiment",
            "summary": "SPY+QQQ+IWM options put/call flow, Bot universe readiness, and earnings momentum.",
        },
        "fundamentals": {
            "score": fundamentals_score,
            "label": lens_label(fundamentals_score),
            "name": "Fundamentals",
            "summary": "Earnings momentum, credit quality, and corporate-health breadth.",
        },
    }

    components_dict = {
        "breadth": breadth,
        "market_trend": market_trend,
        "volatility": volatility,
        "credit": credit,
        "market_stress": market_stress,
        "options_fear": options_fear,
        "safe_haven": safe_haven,
        "vix_term": fred_vix_term if fred_vix_term else {"score": 50.0, "source": "unavailable"},
        "bot_universe": bot_universe,
        "bot_positioning": bot_positioning,
        "sector_trend_score": round(sector_trend_score, 2),
        "primary_trend": primary_trend,
        "internal_breadth": internal_breadth,
        "vol_credit": vol_credit,
        "fundamentals_score": fundamentals_score,
        "options_sentiment": {"score": options_sentiment_score, "label": lens_label(options_sentiment_score)},
        "macro_snapshot": macro_snapshot,
        "macro_contradictions": macro_contradictions,
        "earnings_calendar": earnings_calendar,
        "risk_rotation": risk_rotation,
        "macro_dates": macro_dates,
        "fmp_fundamental_breadth": fmp_fundamental_breadth,
        "fmp_earnings_momentum": fmp_earnings_momentum,
        "fmp_credit_quality": fmp_credit_quality,
    }

    market_brief = compose_market_brief(
        fgi=fgi,
        fg_label=fg_label,
        regime=regime,
        signal=signal,
        signal_label=signal_label,
        lenses=lenses,
        components=components_dict,
        sector_conviction=sector_conviction,
        trend_regime=trend_regime,
    )

    # Try LLM narrative if configured; fall back to rule-based brief.
    # Sanitize lens labels to the canonical band vocabulary so the LLM prompt
    # and the hallucination guard agree on Stress/Caution/Neutral/Favorable.
    def _band_label(v):
        return get_band_label(v) if isinstance(v, (int, float)) else v

    llm_lenses = {
        k: {
            **v,
            "label": _band_label(v.get("score")) if isinstance(v.get("score"), (int, float)) else v.get("label"),
        }
        for k, v in lenses.items()
    }
    llm_components = dict(components_dict)
    llm_components["options_sentiment"] = {
        "score": options_sentiment_score,
        "label": _band_label(options_sentiment_score),
    }

    metrics_summary = json.dumps(
        {
            "fear_greed_index": round(fgi, 2),
            "fear_greed_label": fg_label,
            "regime": regime,
            "signal": signal_label,
            "trend_regime": trend_regime,
            "components": llm_components,
            "lenses": llm_lenses,
            "rule_based_brief": market_brief,
        },
        default=str,
    )
    llm_brief = generate_llm_brief(metrics_summary, fgi=fgi, fg_label=fg_label, macro_dates=macro_dates)
    final_brief = llm_brief if llm_brief else market_brief

    exposure_target = REGIME_EXPOSURE_TARGETS.get(regime, 0.50)

    bot_regime = {
        "regime": regime,
        "exposure_target": exposure_target,
        "confirmed": regime_details.get("confirmed", False),
        "persistence_days": regime_details.get("persistence_days", 0),
        "persistence_required": REGIME_PERSISTENCE_DAYS,
        "reason": regime_details.get("reason", ""),
        "details": regime_details,
    }

    timestamp = datetime.now(timezone.utc).isoformat()

    market_regime = {
        "timestamp": timestamp,
        "fgi": round(fgi, 2),
        "regime": regime,
        "regime_label": regime,
        "fear_greed_label": fg_label,
        "fear_greed_index": fgi,
        "risk_appetite_index": fgi,
        "confidence": regime_confidence,
        "confidence_value": confidence,
        "signal": signal,
        "signal_label": signal_label,
        "signal_strength": signal_strength,
        "trend_regime": trend_regime,
        "narrative": narrative,
        "market_brief": final_brief,
        "market_brief_llm": bool(llm_brief),
        "brief": final_brief,
        "lenses": lenses,
        "fgi_breakdown": fgi_breakdown,
        "weights": {
            "primary_trend": REGIME_WEIGHT_TREND,
            "internal_breadth": REGIME_WEIGHT_BREADTH,
            "volatility_credit": REGIME_WEIGHT_VOL_CREDIT,
            "options_sentiment": REGIME_WEIGHT_SENTIMENT,
            "fundamentals": REGIME_WEIGHT_FUNDAMENTALS,
        },
        "macro_dates": macro_dates,
        "components": components_dict,
        "thresholds": {
            "extreme_fear_max": FGI_EXTREME_FEAR_MAX,
            "fear_max": FGI_FEAR_MAX,
            "neutral_max": FGI_NEUTRAL_MAX,
            "greed_max": FGI_GREED_MAX,
        },
        "bot_regime": bot_regime,
    }

    sector_data = {
        "timestamp": timestamp,
        "sectors": sector_conviction,
        "leading": [s["sector"] for s in sector_conviction[:3]],
        "lagging": [s["sector"] for s in sector_conviction[-3:]],
    }

    # Write outputs
    atomic_write_json(output_dir / "market_regime.json", market_regime)
    atomic_write_json(output_dir / "sector_conviction.json", sector_data)

    # ── Schema guard: fail fast if JSON drifts from frontend contract ──────
    try:
        import radar_schema_guard
        schema_path = output_dir / "market_regime.json"
        schema_errors = radar_schema_guard.validate(market_regime)
        if schema_errors:
            print(f"[RADAR SCHEMA FAIL] {'; '.join(schema_errors)}", file=sys.stderr)
            # Non-zero exit so cron alerts and doesn't sync broken data
            sys.exit(1)
        print("[RADAR SCHEMA OK] Frontend contract validated.")
    except Exception as e:
        print(f"[RADAR SCHEMA WARN] Guard error (not fatal): {e}", file=sys.stderr)

    # Export shared band config so the frontend stays in sync with the prompt
    from narrative_bands import export_band_config
    export_band_config(output_dir / "band_config.json")

    update_market_radar_history(
        output_dir,
        fgi,
        regime,
        signal,
        signal_label,
        trend_regime,
        {"lenses": lenses},
    )

    logger.info("Market analyzer complete. Regime: %s (%s, FGI=%.1f, confidence=%s)", regime, fg_label, fgi, regime_confidence)
    return {"market_regime": market_regime, "sector_conviction": sector_data}


def main() -> int:
    # Allow output dir override via CLI
    output_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    try:
        run(output_dir=output_dir)
        return 0
    except Exception as e:
        logger.exception("Market analyzer failed: %s", e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
