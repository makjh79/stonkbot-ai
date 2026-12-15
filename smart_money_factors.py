"""
STONK.AI Smart Money Factor Engine
==================================
A professional-investor style scoring layer that sits on top of raw price data.

Pillars (what hedge funds / smart money actually weight):
  1. Earnings momentum       25%  EPS/revenue growth, estimate revisions
  2. Quality / FCF           20%  ROIC, FCF yield, margin expansion, balance-sheet health
  3. Relative trend strength 20%  sector-relative 20d/50d/126d trend + SPY relative strength
  4. Volume / flow signature 15%  volume accumulation signature + options bullish skew
  5. Risk / execution        20%  vol, ATR, spread, correlation

Outputs:
  - smart_money_score      : 0-100 composite
  - factor_breakdown       : per-pillar scores + raw inputs
  - smart_money_tags       : human-readable tags

Data sources (in order of preference):
  1. FMP (Financial Modeling Prep) via fmp_data.py — fundamentals, growth, estimates
  2. yfinance as fallback — kept for price-only fallback if FMP cache is cold

Design notes:
  - FMP data is cached locally in data/fmp_cache.json with TTLs so the hot signal
    engine never blocks on the network.
  - Missing data causes a factor to fall back to neutral (50/100) instead of failing.
  - The module is separate from signal_engine.py so it can be enabled/disabled or
    replaced without touching the core pipeline.
"""

import json
import logging
import math
import os
import threading
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import fmp_data

logger = logging.getLogger(__name__)

# yfinance cache kept only as a fallback path
CACHE_PATH = Path(os.environ.get("STONK_SMART_CACHE", str(Path(__file__).resolve().parent / "data" / "yf_smart_cache.json")))
CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)

_lock = threading.Lock()

# --- Weights (must sum to 1.0) ---
WEIGHT_EARNINGS = 0.25
WEIGHT_QUALITY = 0.20
WEIGHT_TREND = 0.20
WEIGHT_FLOW = 0.15
WEIGHT_RISK = 0.20

USE_FMP = True


def _load_cache() -> Dict:
    if not CACHE_PATH.exists():
        return {}
    with _lock:
        try:
            return json.load(open(CACHE_PATH))
        except Exception:
            return {}


def _save_cache(cache: Dict) -> None:
    with _lock:
        try:
            json.dump(cache, open(CACHE_PATH, "w"), indent=2, default=str)
        except Exception as e:
            logger.warning("Failed to save smart-money cache: %s", e)


def _fetch_yf_info(symbol: str) -> Optional[Dict]:
    """Fetch yfinance .info dict with one-day local cache.

    Skips live fetch if the global yfinance session has recently returned an
    auth/crumb failure, to avoid stalling the hot pipeline when Yahoo blocks
    bulk requests.  In that case we serve cached data if available, otherwise
    fall back to neutral.
    """
    from datetime import date
    cache = _load_cache()
    today = str(date.today())
    cached = cache.get(symbol, {})
    if cached.get("_date") == today and "info" in cached:
        return cached["info"]
    if getattr(_fetch_yf_info, "_session_blocked", False):
        return None
    import yfinance as yf
    try:
        t = yf.Ticker(symbol)
        info = t.info or {}
        if not info:
            return None
        if symbol not in cache:
            cache[symbol] = {}
        cache[symbol]["_date"] = today
        cache[symbol]["info"] = info
        _save_cache(cache)
        return info
    except Exception as e:
        msg = str(e)
        if "crumb" in msg.lower() or "unauthorized" in msg.lower() or "401" in msg or "403" in msg:
            logger.warning("yfinance session appears blocked (%s); disabling live fundamental fetches.", symbol)
            _fetch_yf_info._session_blocked = True
        logger.debug("yfinance info fetch failed for %s: %s", symbol, e)
        return None


def _fetch_yf_estimates(symbol: str) -> Dict:
    """Fetch EPS and revenue estimate tables from yfinance."""
    from datetime import date
    cache = _load_cache()
    today = str(date.today())
    cached = cache.get(symbol, {})
    if cached.get("_date") == today and "estimates" in cached:
        return cached["estimates"]
    if getattr(_fetch_yf_info, "_session_blocked", False):
        return {"eps": None, "revenue": None}
    import yfinance as yf
    result = {"eps": None, "revenue": None}
    try:
        t = yf.Ticker(symbol)
        result["eps"] = _df_to_records(t.earnings_estimate) if hasattr(t, "earnings_estimate") else None
        result["revenue"] = _df_to_records(t.revenue_estimate) if hasattr(t, "revenue_estimate") else None
        if symbol not in cache:
            cache[symbol] = {}
        cache[symbol]["estimates"] = result
        cache[symbol]["_date"] = today
        _save_cache(cache)
    except Exception as e:
        msg = str(e)
        if "crumb" in msg.lower() or "unauthorized" in msg.lower() or "401" in msg or "403" in msg:
            _fetch_yf_info._session_blocked = True
        logger.debug("yfinance estimates fetch failed for %s: %s", symbol, e)
    return result


def _df_to_records(df) -> Optional[List[Dict]]:
    if df is None or df.empty:
        return None
    try:
        return df.reset_index().head(3).to_dict(orient="records")
    except Exception:
        return None


def _fetch_yf_insider(symbol: str) -> Dict:
    """yfinance fallback only."""
    if USE_FMP:
        return {"purchases_last_6m": None, "net_shares_6m": None, "pct_net": None}
    from datetime import date
    cache = _load_cache()
    today = str(date.today())
    cached = cache.get(symbol, {})
    if cached.get("_date") == today and "insider" in cached:
        return cached["insider"]
    if getattr(_fetch_yf_info, "_session_blocked", False):
        return {"purchases_last_6m": None, "net_shares_6m": None, "pct_net": None}
    import yfinance as yf
    result = {"purchases_last_6m": None, "net_shares_6m": None, "pct_net": None}
    try:
        t = yf.Ticker(symbol)
        ip = t.insider_purchases if hasattr(t, "insider_purchases") else None
        if ip is not None and not ip.empty:
            recs = ip.reset_index().to_dict(orient="records")
            for r in recs:
                label = str(r.get("Insider Purchases Last 6m", "")).lower()
                if "net shares" in label and "sold" in label:
                    result["net_shares_6m"] = _to_float(r.get("Shares"))
                    result["pct_net"] = _to_float(r.get("Trans"))
                elif "purchases" in label:
                    result["purchases_last_6m"] = _to_float(r.get("Shares"))
        if symbol not in cache:
            cache[symbol] = {}
        cache[symbol]["insider"] = result
        cache[symbol]["_date"] = today
        _save_cache(cache)
    except Exception as e:
        msg = str(e)
        if "crumb" in msg.lower() or "unauthorized" in msg.lower() or "401" in msg or "403" in msg:
            _fetch_yf_info._session_blocked = True
        logger.debug("yfinance insider fetch failed for %s: %s", symbol, e)
    return result


def _to_float(v) -> Optional[float]:
    if v is None:
        return None
    try:
        return float(v)
    except Exception:
        return None


def _gather_fmp_data(symbol: str) -> Dict:
    """Load all FMP data for a symbol from the local cache."""
    return {
        "profile": fmp_data.get_profile(symbol),
        "metrics": fmp_data.get_key_metrics_ttm(symbol),
        "income": fmp_data.get_income_statement(symbol, period="quarter", limit=4),
        "growth": fmp_data.get_financial_growth(symbol, period="quarter", limit=4),
        "cashflow": fmp_data.get_cash_flow_statement(symbol, period="quarter", limit=1),
        "balance": fmp_data.get_balance_sheet_statement(symbol, period="quarter", limit=1),
        "estimates": fmp_data.get_analyst_estimates(symbol),
    }


def _normalize_fmp_data(data: Dict) -> Dict:
    """Turn FMP cache blobs into the same keys the old yfinance info used."""
    profile = data.get("profile") or {}
    metrics = data.get("metrics") or {}
    income = data.get("income") or []
    growth = data.get("growth") or []
    cashflow = data.get("cashflow") or []
    balance = data.get("balance") or []
    estimates = data.get("estimates") or {}

    latest_income = income[0] if income else {}
    prior_income = income[1] if len(income) > 1 else {}
    latest_growth = growth[0] if growth else {}
    latest_cf = cashflow[0] if cashflow else {}
    latest_bs = balance[0] if balance else {}

    revenue = _to_float(latest_income.get("revenue"))
    prior_revenue = _to_float(prior_income.get("revenue"))
    revenue_growth = _to_float(latest_growth.get("revenueGrowth"))
    if revenue_growth is None and revenue and prior_revenue and prior_revenue > 0:
        revenue_growth = (revenue - prior_revenue) / prior_revenue

    net_income = _to_float(latest_income.get("netIncome"))
    prior_net_income = _to_float(prior_income.get("netIncome"))
    earnings_growth = _to_float(latest_growth.get("netIncomeGrowth"))
    if earnings_growth is None and net_income and prior_net_income and prior_net_income != 0:
        earnings_growth = (net_income - prior_net_income) / abs(prior_net_income)

    market_cap = _to_float(profile.get("marketCap") or metrics.get("marketCap"))
    fcf = _to_float(latest_cf.get("freeCashFlow"))
    total_debt = _to_float(latest_bs.get("totalDebt"))
    total_equity = _to_float(latest_bs.get("totalStockholdersEquity"))

    roe = _to_float(metrics.get("roeTTM") or metrics.get("returnOnEquityTTM") or latest_growth.get("roeGrowth"))
    roa = _to_float(metrics.get("returnOnAssetsTTM") or latest_growth.get("returnOnAssetsGrowth"))
    gross_margin = _to_float(
        metrics.get("grossProfitMarginTTM") or latest_growth.get("grossProfitGrowth")
    )
    operating_margin = _to_float(
        metrics.get("operatingProfitMarginTTM") or latest_growth.get("operatingIncomeGrowth")
    )
    profit_margin = _to_float(metrics.get("netProfitMarginTTM"))

    debt_to_equity = _to_float(metrics.get("debtToEquityTTM"))
    if debt_to_equity is None and total_debt and total_equity and total_equity > 0:
        debt_to_equity = (total_debt / total_equity) * 100

    current_ratio = _to_float(metrics.get("currentRatioTTM"))
    forward_revenue_avg = _to_float(estimates.get("revenueAvg"))

    return {
        "earningsGrowth": earnings_growth,
        "revenueGrowth": revenue_growth,
        "forwardEps": _to_float(estimates.get("epsAvg")),
        "trailingEps": _to_float(profile.get("eps")),
        "peg": _to_float(profile.get("pegRatio")),
        "returnOnEquity": roe,
        "returnOnAssets": roa,
        "grossMargins": gross_margin,
        "operatingMargins": operating_margin,
        "profitMargins": profit_margin,
        "freeCashflow": fcf,
        "marketCap": market_cap,
        "debtToEquity": debt_to_equity,
        "currentRatio": current_ratio,
        "forwardRevenueAvg": forward_revenue_avg,
        "totalDebt": total_debt,
        "totalEquity": total_equity,
    }


def _gather_fmp_data(symbol: str) -> Dict:
    """Load all FMP data for a symbol from the local cache."""
    return {
        "profile": fmp_data.get_profile(symbol),
        "metrics": fmp_data.get_key_metrics_ttm(symbol),
        "income": fmp_data.get_income_statement(symbol, period="quarter", limit=4),
        "growth": fmp_data.get_financial_growth(symbol, period="quarter", limit=4),
        "cashflow": fmp_data.get_cash_flow_statement(symbol, period="quarter", limit=1),
        "balance": fmp_data.get_balance_sheet_statement(symbol, period="quarter", limit=1),
        "estimates": fmp_data.get_analyst_estimates(symbol),
    }


def _normalize_fmp_data(data: Dict) -> Dict:
    """Turn FMP cache blobs into the same keys the old yfinance info used."""
    profile = data.get("profile") or {}
    metrics = data.get("metrics") or {}
    income = data.get("income") or []
    growth = data.get("growth") or []
    cashflow = data.get("cashflow") or []
    balance = data.get("balance") or []
    estimates = data.get("estimates") or {}

    latest_income = income[0] if income else {}
    prior_income = income[1] if len(income) > 1 else {}
    latest_growth = growth[0] if growth else {}
    latest_cf = cashflow[0] if cashflow else {}
    latest_bs = balance[0] if balance else {}

    # Prefer FMP TTM ratios; fall back to quarter-over-quarter calculations
    revenue = _to_float(latest_income.get("revenue"))
    prior_revenue = _to_float(prior_income.get("revenue"))
    revenue_growth = _to_float(latest_growth.get("revenueGrowth"))
    if revenue_growth is None and revenue and prior_revenue and prior_revenue > 0:
        revenue_growth = (revenue - prior_revenue) / prior_revenue

    net_income = _to_float(latest_income.get("netIncome"))
    prior_net_income = _to_float(prior_income.get("netIncome"))
    earnings_growth = _to_float(latest_growth.get("netIncomeGrowth"))
    if earnings_growth is None and net_income and prior_net_income and prior_net_income != 0:
        earnings_growth = (net_income - prior_net_income) / abs(prior_net_income)

    market_cap = _to_float(profile.get("marketCap") or metrics.get("marketCap"))
    fcf = _to_float(latest_cf.get("freeCashFlow"))
    total_debt = _to_float(latest_bs.get("totalDebt"))
    total_equity = _to_float(latest_bs.get("totalStockholdersEquity"))

    roe = _to_float(metrics.get("roeTTM") or metrics.get("returnOnEquityTTM") or latest_growth.get("roeGrowth"))
    roa = _to_float(metrics.get("returnOnAssetsTTM") or latest_growth.get("returnOnAssetsGrowth"))
    gross_margin = _to_float(
        metrics.get("grossProfitMarginTTM") or latest_growth.get("grossProfitGrowth")
    )
    operating_margin = _to_float(
        metrics.get("operatingProfitMarginTTM") or latest_growth.get("operatingIncomeGrowth")
    )
    profit_margin = _to_float(metrics.get("netProfitMarginTTM"))

    debt_to_equity = _to_float(metrics.get("debtToEquityTTM"))
    if debt_to_equity is None and total_debt and total_equity and total_equity > 0:
        debt_to_equity = (total_debt / total_equity) * 100  # FMP metric is %

    current_ratio = _to_float(metrics.get("currentRatioTTM"))

    # Analyst estimate revision: compare farthest future year to current-ish year
    forward_revenue_avg = _to_float(estimates.get("revenueAvg"))

    return {
        "earningsGrowth": earnings_growth,
        "revenueGrowth": revenue_growth,
        "forwardEps": _to_float(estimates.get("epsAvg")),
        "trailingEps": _to_float(profile.get("eps")),
        "peg": _to_float(profile.get("pegRatio")),
        "returnOnEquity": roe,
        "returnOnAssets": roa,
        "grossMargins": gross_margin,
        "operatingMargins": operating_margin,
        "profitMargins": profit_margin,
        "freeCashflow": fcf,
        "marketCap": market_cap,
        "debtToEquity": debt_to_equity,
        "currentRatio": current_ratio,
        "forwardRevenueAvg": forward_revenue_avg,
        "totalDebt": total_debt,
        "totalEquity": total_equity,
    }


def _earnings_momentum_score(symbol: str, info: Dict, estimates: Dict, fmp: Optional[Dict] = None) -> Tuple[float, Dict]:
    """Score 0-100 for earnings momentum: estimate revisions, growth, surprise direction."""
    # Cap extremely high/low net-income-derived growth before it leaks into prose.
    # Values >200% usually mean a swing from a tiny/negative base quarter and are
    # misleading when read as ordinary "profits up X%". Those cases are better
    # described as "returned to profit" by the narrative layer.
    MAX_REPORTED_GROWTH = 2.0
    MIN_REPORTED_GROWTH = -0.8
    eg_raw = fmp.get("earningsGrowth") if fmp else info.get("earningsGrowth")
    if eg_raw is not None:
        eg_raw = max(MIN_REPORTED_GROWTH, min(MAX_REPORTED_GROWTH, eg_raw))

    raw = {
        "eps_growth": eg_raw,
        "revenue_growth": fmp.get("revenueGrowth") if fmp else info.get("revenueGrowth"),
        "forward_eps": fmp.get("forwardEps") if fmp else info.get("forwardEps"),
        "trailing_eps": fmp.get("trailingEps") if fmp else info.get("trailingEps"),
        "peg": fmp.get("peg") if fmp else info.get("pegRatio"),
        "forward_revenue_avg": fmp.get("forwardRevenueAvg") if fmp else None,
    }
    score = 50.0

    # Earnings growth vs revenue growth (earnings beats are better)
    eg = raw["eps_growth"]
    rg = raw["revenue_growth"]
    if eg is not None and rg is not None:
        if eg > 0.20 and rg > 0.10:
            score += 20
        elif eg > 0.10 and rg > 0.05:
            score += 12
        elif eg > 0.05:
            score += 5
        elif eg < 0:
            score -= 15
    elif eg is not None:
        if eg > 0.15:
            score += 12
        elif eg < 0:
            score -= 12

    # Forward EPS premium over trailing EPS = analyst optimism
    feps = raw["forward_eps"]
    teps = raw["trailing_eps"]
    if feps and teps and teps > 0:
        eps_revision = (feps - teps) / teps
        if eps_revision > 0.20:
            score += 15
        elif eps_revision > 0.10:
            score += 8
        elif eps_revision > 0:
            score += 3
        elif eps_revision < -0.05:
            score -= 10

    # PEG sanity check: high growth with reasonable PEG is gold
    peg = raw["peg"]
    if peg is not None and peg > 0:
        if peg < 1.0 and (eg or 0) > 0.10:
            score += 10
        elif peg > 3.0:
            score -= 8

    # Estimate tables: check if next quarter/year avg is rising vs year-ago
    eps_recs = estimates.get("eps") or []
    if eps_recs and len(eps_recs) >= 2:
        q0 = _to_float(eps_recs[0].get("avg"))
        q1 = _to_float(eps_recs[1].get("avg"))
        if q0 and q1 and q1 > 0:
            rev_q = (q0 - q1) / q1
            if rev_q > 0.10:
                score += 10
            elif rev_q > 0:
                score += 4
            elif rev_q < -0.05:
                score -= 6

    score = max(0.0, min(100.0, score))
    return score, raw


def _quality_score(symbol: str, info: Dict, price: float, fmp: Optional[Dict] = None) -> Tuple[float, Dict]:
    """Score 0-100 for quality / capital efficiency / FCF yield."""
    raw = {
        "roe": fmp.get("returnOnEquity") if fmp else info.get("returnOnEquity"),
        "roa": fmp.get("returnOnAssets") if fmp else info.get("returnOnAssets"),
        "gross_margin": fmp.get("grossMargins") if fmp else info.get("grossMargins"),
        "operating_margin": fmp.get("operatingMargins") if fmp else info.get("operatingMargins"),
        "profit_margin": fmp.get("profitMargins") if fmp else info.get("profitMargins"),
        "fcf": fmp.get("freeCashflow") if fmp else info.get("freeCashflow"),
        "market_cap": fmp.get("marketCap") if fmp else info.get("marketCap"),
        "debt_to_equity": fmp.get("debtToEquity") if fmp else info.get("debtToEquity"),
        "current_ratio": fmp.get("currentRatio") if fmp else info.get("currentRatio"),
    }
    score = 50.0

    roe = raw["roe"]
    if roe is not None:
        if roe > 0.30:
            score += 12
        elif roe > 0.15:
            score += 7
        elif roe > 0.08:
            score += 3
        elif roe < 0:
            score -= 10

    roa = raw["roa"]
    if roa is not None:
        if roa > 0.15:
            score += 8
        elif roa > 0.05:
            score += 4
        elif roa < 0:
            score -= 8

    gm = raw["gross_margin"]
    om = raw["operating_margin"]
    if gm is not None and om is not None:
        if gm > 0.50 and om > 0.20:
            score += 10
        elif gm > 0.30 and om > 0.10:
            score += 5
        elif om < 0:
            score -= 10

    # FCF yield: free cash flow / market cap
    fcf = raw["fcf"]
    mc = raw["market_cap"]
    if fcf is not None and mc and mc > 0:
        fcf_yield = fcf / mc
        if fcf_yield > 0.05:
            score += 12
        elif fcf_yield > 0.025:
            score += 7
        elif fcf_yield > 0.01:
            score += 3
        elif fcf_yield < 0:
            score -= 8

    de = raw["debt_to_equity"]
    if de is not None:
        if de < 30:
            score += 5
        elif de > 100:
            score -= 8

    score = max(0.0, min(100.0, score))
    return score, raw


def _trend_strength_score(
    symbol: str,
    momentum_20d: float,
    momentum_50d: float,
    momentum_126d: float,
    sector_20d_roc: float,
    sector_50d_roc: float,
    sector_126d_roc: float,
    spy_corr_20d: float,
) -> Tuple[float, Dict]:
    """Score 0-100 for relative trend strength (not just raw ROC)."""
    rel20 = momentum_20d - sector_20d_roc
    rel50 = momentum_50d - sector_50d_roc
    rel126 = momentum_126d - sector_126d_roc

    raw = {
        "momentum_20d": momentum_20d,
        "momentum_50d": momentum_50d,
        "momentum_126d": momentum_126d,
        "rel20": rel20,
        "rel50": rel50,
        "rel126": rel126,
        "spy_corr": spy_corr_20d,
    }

    score = 50.0
    # Reward persistence and outperformance
    if rel126 > 0.05:
        score += 15
    elif rel126 > 0:
        score += 7
    elif rel126 < -0.10:
        score -= 15

    if rel50 > 0.03:
        score += 10
    elif rel50 < -0.05:
        score -= 10

    if rel20 > 0.03:
        score += 8
    elif rel20 < -0.03:
        score -= 8

    # All three timeframes pointing up = strong trend
    if rel20 > 0 and rel50 > 0 and rel126 > 0:
        score += 12
    if rel20 < 0 and rel50 < 0 and rel126 < 0:
        score -= 12

    # Prefer high-idiosyncratic alpha (not just SPY beta)
    if spy_corr_20d is not None:
        if spy_corr_20d > 0.85:
            score -= 5
        elif spy_corr_20d < 0.40:
            score += 5

    score = max(0.0, min(100.0, score))
    return score, raw


def _flow_signature_score(
    symbol: str,
    volumes: List[float],
    options_flow: Optional[Dict] = None,
    insider: Optional[Dict] = None,
    short_pct: Optional[float] = None,
) -> Tuple[float, Dict]:
    """Score 0-100 for volume/flow signature: accumulation, options skew, insider buying, short cover."""
    raw = {
        "volume_surge": None,
        "options_bullish": None,
        "insider_net_pct": None,
        "short_pct": short_pct,
    }
    score = 50.0

    if len(volumes) >= 20:
        avg20 = sum(volumes[-20:]) / 20
        recent5 = sum(volumes[-5:]) / 5
        if avg20 > 0:
            surge = recent5 / avg20
            raw["volume_surge"] = surge
            if surge > 1.5:
                score += 15
            elif surge > 1.2:
                score += 8
            elif surge > 1.0:
                score += 3
            elif surge < 0.7:
                score -= 8

    if options_flow:
        pcr = options_flow.get("put_call_ratio")
        if pcr is not None:
            raw["options_bullish"] = pcr
            if pcr < 0.7:
                score += 12
            elif pcr < 1.0:
                score += 5
            elif pcr > 1.3:
                score -= 10
        if options_flow.get("near_term_bullish_flow"):
            score += 8

    if insider:
        pct = insider.get("pct_net")
        if pct is not None:
            raw["insider_net_pct"] = pct
            if pct > 0.005:
                score += 10
            elif pct > 0.001:
                score += 5
            elif pct < -0.01:
                score -= 8

    if short_pct is not None:
        if short_pct > 0.05:
            score += 8  # potential short squeeze fuel
        elif short_pct > 0.20:
            score -= 5  # too much skepticism / broken story

    score = max(0.0, min(100.0, score))
    return score, raw


def _risk_execution_score(
    volatility_20d: float,
    atr14: float,
    price: float,
    spy_corr_20d: float,
    spread_ok: bool = True,
) -> Tuple[float, Dict]:
    """Score 0-100 for risk / execution. Lower vol and clean execution = higher score."""
    raw = {
        "volatility_20d": volatility_20d,
        "atr_pct": (atr14 / price * 100) if price > 0 else None,
        "spy_corr": spy_corr_20d,
        "spread_ok": spread_ok,
    }
    score = 80.0

    if volatility_20d > 0:
        if volatility_20d > 0.50:
            score -= 25
        elif volatility_20d > 0.35:
            score -= 15
        elif volatility_20d > 0.25:
            score -= 8
        elif volatility_20d < 0.15:
            score += 5

    atr_pct = raw["atr_pct"]
    if atr_pct is not None:
        if atr_pct > 5.0:
            score -= 15
        elif atr_pct > 3.0:
            score -= 7
        elif atr_pct < 1.5:
            score += 5

    if not spread_ok:
        score -= 15

    if spy_corr_20d is not None:
        score -= 5 * abs(spy_corr_20d - 0.55)

    score = max(0.0, min(100.0, score))
    return score, raw


def compute_smart_money_score(
    symbol: str,
    price: float,
    closes: List[float],
    volumes: List[float],
    momentum_20d: float,
    momentum_50d: float,
    momentum_126d: float,
    sector_20d_roc: float,
    sector_50d_roc: float,
    sector_126d_roc: float,
    volatility_20d: float,
    atr14: float,
    spy_corr_20d: float,
    options_flow: Optional[Dict] = None,
    spread_ok: bool = True,
) -> Dict:
    """Compute the full smart-money score and factor breakdown for a symbol."""
    # Fast FMP-first path
    fmp_blob = _gather_fmp_data(symbol) if USE_FMP else {}
    fmp = _normalize_fmp_data(fmp_blob) if USE_FMP else None
    if USE_FMP and fmp is None:
        # No FMP data for this symbol: return neutral so we don't block on yfinance.
        logger.debug("No FMP data for %s, returning neutral smart-money score", symbol)
        return {
            "smart_money_score": 50.0,
            "factor_breakdown": {},
            "tags": [],
        }

    info = _fetch_yf_info(symbol) if not USE_FMP else {}
    if info is None:
        info = {}

    estimates = _fetch_yf_estimates(symbol) if not USE_FMP else {}
    insider = _fetch_yf_insider(symbol) if not USE_FMP else {"purchases_last_6m": None, "net_shares_6m": None, "pct_net": None}
    short_pct = info.get("sharesPercentSharesOut")

    earnings_score, earnings_raw = _earnings_momentum_score(symbol, info, estimates, fmp)
    quality_score, quality_raw = _quality_score(symbol, info, price, fmp)
    trend_score, trend_raw = _trend_strength_score(
        symbol, momentum_20d, momentum_50d, momentum_126d,
        sector_20d_roc, sector_50d_roc, sector_126d_roc, spy_corr_20d,
    )
    flow_score, flow_raw = _flow_signature_score(symbol, volumes, options_flow, insider, short_pct)
    risk_score, risk_raw = _risk_execution_score(volatility_20d, atr14, price, spy_corr_20d, spread_ok)

    smart_money_score = (
        WEIGHT_EARNINGS * earnings_score
        + WEIGHT_QUALITY * quality_score
        + WEIGHT_TREND * trend_score
        + WEIGHT_FLOW * flow_score
        + WEIGHT_RISK * risk_score
    )

    # Tags
    tags = []
    if earnings_score >= 70:
        tags.append("earnings_momentum")
    if quality_score >= 70:
        tags.append("quality_fcf")
    if trend_score >= 70:
        tags.append("relative_strength")
    if flow_score >= 70:
        tags.append("flow_signature")
    if risk_score >= 75:
        tags.append("low_risk_execution")
    if flow_raw.get("insider_net_pct") and flow_raw["insider_net_pct"] > 0.005:
        tags.append("insider_buying")

    return {
        "smart_money_score": round(smart_money_score, 2),
        "factor_breakdown": {
            "earnings": {"score": round(earnings_score, 2), "weight": WEIGHT_EARNINGS, "raw": earnings_raw},
            "quality": {"score": round(quality_score, 2), "weight": WEIGHT_QUALITY, "raw": quality_raw},
            "trend": {"score": round(trend_score, 2), "weight": WEIGHT_TREND, "raw": trend_raw},
            "flow": {"score": round(flow_score, 2), "weight": WEIGHT_FLOW, "raw": flow_raw},
            "risk": {"score": round(risk_score, 2), "weight": WEIGHT_RISK, "raw": risk_raw},
        },
        "tags": tags,
    }
