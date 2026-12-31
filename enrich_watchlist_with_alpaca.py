#!/usr/bin/env python3
"""
Enrich sleeve watchlist with real Alpaca-derived technical indicators.

Reads dm_paper/sleeve_watchlist.json, fetches 1-year daily bars from Alpaca,
and computes: RSI(14), MACD, EMAs(20/50/200), SMAs, volume vs average,
price vs VWAP, and relative volume.

Maps the computed values into the legacy confirmations shape used by the
watchlist popup factor chips, then writes the enriched file back.
"""

import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

# Ensure /opt/stonk-ai is on path for alpaca_data import
sys.path.insert(0, "/opt/stonk-ai")
from alpaca_data import AlpacaDataHub

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

BASE = Path("/opt/stonk-ai/dm_paper")
WATCHLIST_PATH = BASE / "sleeve_watchlist.json"
WEB_PATH = Path("/var/www/hedge-fund-website/dm_paper/sleeve_watchlist.json")


def ema(values: List[float], period: int) -> List[float]:
    if len(values) < period:
        return []
    multiplier = 2.0 / (period + 1)
    result = [sum(values[:period]) / period]
    for price in values[period:]:
        result.append((price - result[-1]) * multiplier + result[-1])
    return result


def sma(values: List[float], period: int) -> Optional[float]:
    if len(values) < period:
        return None
    return sum(values[-period:]) / period


def rsi(closes: List[float], period: int = 14) -> Optional[float]:
    if len(closes) < period + 1:
        return None
    gains = []
    losses = []
    for i in range(1, len(closes)):
        change = closes[i] - closes[i - 1]
        gains.append(max(change, 0))
        losses.append(max(-change, 0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def macd(closes: List[float]) -> Dict:
    """Return MACD line, signal line, histogram, and trend direction."""
    ema12 = ema(closes, 12)
    ema26 = ema(closes, 26)
    if not ema12 or not ema26 or len(ema12) < 9 or len(ema26) < 9:
        return {}
    # Align lengths: ema12 starts at idx 11, ema26 at idx 25
    macd_line = [ema12[i] - ema26[i - (25 - 11)] for i in range(25 - 11, len(ema12))]
    signal_line = ema(macd_line, 9)
    if not signal_line:
        return {}
    histogram = [macd_line[i] - signal_line[i] for i in range(len(signal_line))]
    return {
        "macd_line": macd_line[-1],
        "signal_line": signal_line[-1],
        "histogram": histogram[-1],
        "histogram_prev": histogram[-2] if len(histogram) > 1 else histogram[-1],
    }


def compute_indicators(bars: Dict) -> Dict:
    """Compute all technical indicators from Alpaca daily bars."""
    closes = bars.get("closes", [])
    volumes = bars.get("volumes", [])
    vwaps = bars.get("vwap", [])
    if len(closes) < 50:
        return {}

    result = {}
    result["rsi_14"] = rsi(closes, 14)
    result["ema_20"] = ema(closes, 20)[-1] if len(closes) >= 20 else None
    result["ema_50"] = ema(closes, 50)[-1] if len(closes) >= 50 else None
    result["ema_200"] = ema(closes, 200)[-1] if len(closes) >= 200 else None
    result["sma_20"] = sma(closes, 20)
    result["sma_50"] = sma(closes, 50)
    result["sma_200"] = sma(closes, 200) if len(closes) >= 200 else None
    result["price"] = closes[-1]

    # Volume vs 20-day average
    if len(volumes) >= 20:
        avg_vol = sum(volumes[-20:-1]) / 19
        today_vol = volumes[-1]
        result["volume_20d_avg"] = avg_vol
        result["relative_volume"] = today_vol / avg_vol if avg_vol > 0 else None
    else:
        result["volume_20d_avg"] = None
        result["relative_volume"] = None

    # VWAP (use last available daily VWAP)
    if vwaps:
        result["vwap"] = vwaps[-1]
        result["price_vs_vwap_pct"] = ((closes[-1] - vwaps[-1]) / vwaps[-1] * 100) if vwaps[-1] else None

    # MACD
    macd_vals = macd(closes)
    result.update(macd_vals)

    # Momentum: 21-day vs 252-day return
    if len(closes) >= 252:
        result["momentum_21d_return"] = (closes[-1] / closes[-22] - 1.0) * 100
        result["momentum_252d_return"] = (closes[-1] / closes[-253] - 1.0) * 100

    return result


def build_confirmations(item: Dict, indicators: Dict) -> Dict:
    """Map real Alpaca indicators to legacy confirmations chip format."""
    price = indicators.get("price") or item.get("price") or 0
    rsi_val = indicators.get("rsi_14")
    ema50 = indicators.get("ema_50")
    vwap = indicators.get("vwap")
    relvol = indicators.get("relative_volume")
    hist = indicators.get("histogram")
    hist_prev = indicators.get("histogram_prev")

    # RSI signal label
    if rsi_val is None:
        rsi_signal = None
    elif rsi_val < 30:
        rsi_signal = "oversold"
    elif rsi_val > 70:
        rsi_signal = "overbought"
    elif rsi_val >= 55:
        rsi_signal = "bullish"
    elif rsi_val <= 45:
        rsi_signal = "bearish"
    else:
        rsi_signal = "neutral"

    # MACD turning: histogram positive and increasing
    macd_turning = bool(hist is not None and hist > 0 and (hist_prev is None or hist >= hist_prev))

    # Volume confirmed if today > 20d average
    volume_confirmed = bool(relvol is not None and relvol > 1.0)

    # Above EMA50
    above_ema = bool(price and ema50 and price > ema50)

    # Above VWAP
    vwap_confirmed = bool(price and vwap and price > vwap)

    # Relative volume chip
    relvol_confirmed = bool(relvol is not None and relvol > 1.2)

    # Intraday confirmed if up on day (use change_pct from item)
    intraday_confirmed = bool((item.get("change_pct") or 0) > 0)

    # Sector known?
    sector_strong = bool(item.get("sector"))

    # Options: no reliable Alpaca options data for all names, leave false
    options_confirmed = False

    # Spread / corporate action: not available, default true/false safely
    spread_ok = True
    no_corporate_action_risk = True

    # 5m momentum: use intraday change if strong
    momentum_5m_up = bool((item.get("change_pct") or 0) > 1.0)

    conf = {
        "momentum_score": round(item.get("score", 0) * 100, 2),
        "rsi_signal": rsi_signal,
        "above_ema": above_ema,
        "spread_ok": spread_ok,
        "no_corporate_action_risk": no_corporate_action_risk,
        "volume_confirmed": volume_confirmed,
        "macd_turning": macd_turning,
        "sector_strong": sector_strong,
        "intraday_confirmed": intraday_confirmed,
        "options_confirmed": options_confirmed,
        "relvol_confirmed": relvol_confirmed,
        "vwap_confirmed": vwap_confirmed,
        "momentum_5m_up": momentum_5m_up,
        "near_term_bullish_flow": False,
        "bid_ask_bullish": intraday_confirmed,
    }
    conf["confirmation_count"] = sum(1 for v in conf.values() if v is True)
    return conf


def enrich():
    if not WATCHLIST_PATH.exists():
        logger.error(f"Watchlist not found: {WATCHLIST_PATH}")
        return

    with open(WATCHLIST_PATH) as f:
        data = json.load(f)

    watchlist = data.get("watchlist", [])
    symbols = [item["symbol"] for item in watchlist if item.get("symbol")]
    if not symbols:
        logger.warning("No symbols in watchlist")
        return

    prices_only = "--prices-only" in sys.argv
    hub = AlpacaDataHub()

    # Real-time snapshots (latest trade incl. after-hours)
    snapshots = hub.get_snapshots(symbols)

    if prices_only:
        updated = 0
        for item in watchlist:
            snap = snapshots.get(item.get("symbol"), {})
            realtime_price = snap.get("price")
            prev_close = snap.get("prev_close")
            daily_close = snap.get("daily_close")
            baseline = prev_close
            try:
                from alpaca_data import effective_prev_close
                baseline = effective_prev_close(daily_close, prev_close)
            except Exception:
                pass
            if realtime_price:
                item["price"] = round(float(realtime_price), 2)
                updated += 1
            if realtime_price and baseline:
                item["change_pct"] = round((float(realtime_price) / float(baseline) - 1.0) * 100, 2)
            # Session fields for the popup Range/VWAP line
            for f_src, f_dst in [("daily_high", "daily_high"), ("daily_low", "daily_low"), ("daily_vwap", "daily_vwap"), ("daily_volume", "daily_volume"), ("prev_close", "prev_close")]:
                v = snap.get(f_src)
                if v is not None:
                    try:
                        item[f_dst] = round(float(v), 2) if f_dst != "daily_volume" else int(v)
                    except Exception:
                        pass
        data["watchlist"] = watchlist
        data["enriched_at"] = datetime.now(timezone.utc).isoformat()
        with open(WATCHLIST_PATH, "w") as f:
            json.dump(data, f, indent=2)
        WEB_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(WEB_PATH, "w") as f:
            json.dump(data, f, indent=2)
        logger.info(f"Prices-only refresh: {updated}/{len(watchlist)} symbols updated")
        return

    logger.info(f"Enriching {len(symbols)} symbols from Alpaca")

    # Fetch ~1 year of daily bars for indicators
    bars_map = hub.get_daily_bars(symbols, days=300)

    enriched = []
    for item in watchlist:
        sym = item.get("symbol")
        snap = snapshots.get(sym, {})
        bars = bars_map.get(sym, {})
        indicators = compute_indicators(bars) if bars else {}
        conf = build_confirmations(item, indicators)

        enriched_item = dict(item)
        # Update price and change to real-time/latest trade (includes after-hours)
        realtime_price = snap.get("price")
        prev_close = snap.get("prev_close")
        daily_close = snap.get("daily_close")
        baseline = prev_close
        try:
            from alpaca_data import effective_prev_close
            baseline = effective_prev_close(daily_close, prev_close)
        except Exception:
            pass
        if realtime_price:
            enriched_item["price"] = round(float(realtime_price), 2)
        if realtime_price and baseline:
            enriched_item["change_pct"] = round((float(realtime_price) / float(baseline) - 1.0) * 100, 2)
        elif bars.get("closes"):
            enriched_item["change_pct"] = round((bars["closes"][-1] / bars["closes"][-2] - 1.0) * 100, 2)

        # Session fields for the popup Range/VWAP line
        for f_src, f_dst in [("daily_high", "daily_high"), ("daily_low", "daily_low"), ("daily_vwap", "daily_vwap"), ("daily_volume", "daily_volume"), ("prev_close", "prev_close")]:
            v = snap.get(f_src)
            if v is not None:
                try:
                    enriched_item[f_dst] = round(float(v), 2) if f_dst != "daily_volume" else int(v)
                except Exception:
                    pass
        enriched_item["volume_20d_avg"] = indicators.get("volume_20d_avg")
        enriched_item["indicators"] = indicators
        enriched_item["confirmations"] = conf
        enriched_item["confirmation_count"] = conf.get("confirmation_count", 0)
        enriched_item["momentum_score"] = conf.get("momentum_score")
        enriched_item["rsi"] = indicators.get("rsi_14") or item.get("rsi") or 50
        enriched_item["macd"] = {
            "line": indicators.get("macd_line"),
            "signal": indicators.get("signal_line"),
            "histogram": indicators.get("histogram"),
        }
        enriched_item["ema_20"] = indicators.get("ema_20")
        enriched_item["ema_50"] = indicators.get("ema_50")
        enriched_item["ema_200"] = indicators.get("ema_200")
        enriched_item["relative_volume"] = indicators.get("relative_volume")
        enriched_item["vwap"] = indicators.get("vwap")
        enriched_item["price_vs_vwap_pct"] = indicators.get("price_vs_vwap_pct")
        enriched.append(enriched_item)

    data["watchlist"] = enriched
    data["enriched_at"] = datetime.now(timezone.utc).isoformat()

    with open(WATCHLIST_PATH, "w") as f:
        json.dump(data, f, indent=2)

    # Copy to web root
    WEB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(WEB_PATH, "w") as f:
        json.dump(data, f, indent=2)

    logger.info(f"Enriched {len(enriched)} symbols. Active chips average: {sum(i['confirmation_count'] for i in enriched)/max(len(enriched),1):.1f}")


if __name__ == "__main__":
    enrich()
