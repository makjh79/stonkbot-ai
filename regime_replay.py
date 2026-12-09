#!/usr/bin/env python3
"""
regime_replay.py - Historical replay harness for the STONK.AI 4-state regime engine.

Replays market_analyzer.py's regime machine (trend 50% / breadth 20% /
vol-credit 25% / sentiment 10% composite + hysteresis + recovery-thrust
refinement) continuously over 2018-2024, then produces the four diagnostics:
  1. State occupancy (overall + per episode)
  2. Transition matrix + dwell times
  3. Forward SPY returns / max drawdown by regime (5d / 21d)
  4. Recovery lag after major troughs (2018-12-24, 2020-03-23, 2022-10-12)

Production parity rules replicated:
  - Rolling 270-calendar-day bar window per replay day (fetch_daily_bars days=260
    -> start = end - 270d); EMA200 in internal breadth therefore stays inactive,
    exactly like production.
  - FRED HY OAS lagged 1 trading day (published T+1); VIXCLS/VXVCLS same-day close.
  - Sentiment leg held at neutral 50.0 (historical FGI not reconstructable).
  - Two VIX score variants: A = _vix_to_score (CBOE-live mapping used by the
    production cron path), B = fetch_fred_vix FRED band mapping (sensitivity).
  - Hysteresis: 3-day persistence counted over trailing 60 entries, Friday-only
    Risk-On upgrade, crash override (VIX>30 & VIX/VXV>1.05 -> Defensive, no
    history append), hold-previous on pending upgrades. All quirks preserved.

Usage:
  python3 regime_replay.py [--refresh] [--out-dir analysis]
"""
import argparse
import bisect
import csv
import json
import logging
import math
import os
import pickle
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

import market_analyzer as ma

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("regime_replay")

FETCH_START = "2017-01-01"          # warm-up for 270-day windows
REPLAY_START = date(2018, 1, 1)
REPLAY_END = date(2024, 12, 31)
WINDOW_DAYS = 270                   # production parity
CACHE_FILE = "regime_replay_cache.pkl"

CORE_SYMBOLS = ["SPY", "QQQ", "VIXY", "VIXM", "HYG", "LQD", "IEF"]
EPISODES = {
    "2018 Q4": (date(2018, 10, 1), date(2018, 12, 31)),
    "2020 Mar-May": (date(2020, 3, 2), date(2020, 5, 29)),
    "2022 bear": (date(2022, 1, 3), date(2022, 12, 30)),
    "2023-24": (date(2023, 1, 3), date(2024, 12, 31)),
}
TROUGH_WINDOWS = {
    "2018 Q4 (trough 2018-12-24)": (date(2018, 10, 1), date(2018, 12, 31)),
    "2020 COVID (trough 2020-03-23)": (date(2020, 2, 19), date(2020, 4, 30)),
    "2022 bear (trough 2022-10-12)": (date(2022, 6, 1), date(2022, 12, 30)),
}
REGIMES = ["Risk-On", "Caution / Chop", "Recovery Thrust", "Defensive"]


def load_fred_key() -> str:
    env_path = Path("/opt/stonk-ai/.env")
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            if line.startswith("FRED_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return os.getenv("FRED_API_KEY", "")


def fetch_fred_history(series_id: str, start: str, api_key: str):
    """Full daily history for a FRED series -> (dates[date], vals[float]) asc."""
    url = (
        "https://api.stlouisfed.org/fred/series/observations"
        f"?series_id={series_id}&api_key={api_key}&file_type=json"
        f"&sort_order=asc&observation_start={start}&limit=100000"
    )
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    obs = resp.json().get("observations", [])
    dates, vals = [], []
    for o in obs:
        v = o.get("value")
        if v and v != ".":
            dates.append(date.fromisoformat(o["date"]))
            vals.append(float(v))
    logger.info("FRED %s: %d obs, %s .. %s", series_id, len(dates), dates[0], dates[-1])
    return dates, vals


def fred_band_vix_score(vix: float) -> float:
    """Replicates the FRED fallback mapping inside market_analyzer.fetch_fred_vix."""
    if vix >= 40: return 15.0
    if vix >= 32: return 30.0
    if vix >= 25: return 45.0
    if vix >= 18: return 60.0
    if vix >= 13: return 75.0
    return 90.0


def fred_band_oas_score(bp: float) -> float:
    """Replicates market_analyzer.fetch_fred_credit_spread coarse banding."""
    if bp >= 700: return 20.0
    if bp >= 500: return 35.0
    if bp >= 380: return 50.0
    if bp >= 300: return 65.0
    return 80.0


def leval(dates, vals, d: date):
    """Last value with observation date <= d (None if none yet)."""
    i = bisect.bisect_right(dates, d) - 1
    return vals[i] if i >= 0 else None


def fetch_bars_bulk(symbols, cfg, start: str, end: str, out_dir: Path, refresh: bool = False):
    """
    Paginated bulk daily-bar fetch -> {sym: [(date_str, close), ...]} asc.
    Caches to pickle so reruns are instant.
    """
    cache = out_dir / CACHE_FILE
    if cache.exists() and not refresh:
        try:
            blob = pickle.loads(cache.read_bytes())
            if blob.get("start") == start and blob.get("end") == end and set(blob.get("bars", {})) >= set(symbols):
                logger.info("Bars cache hit: %d symbols", len(blob["bars"]))
                return blob["bars"]
        except Exception as e:
            logger.warning("Cache unreadable (%s); refetching", e)

    headers = ma.alpaca_headers(cfg)
    url = cfg.get("data_url", "https://data.alpaca.markets").rstrip("/") + "/v2/stocks/bars"
    bars = defaultdict(list)
    CHUNK = 50
    for ci in range(0, len(symbols), CHUNK):
        chunk = symbols[ci:ci + CHUNK]
        page_token = None
        pages = 0
        while True:
            params = {
                "symbols": ",".join(chunk),
                "timeframe": "1Day",
                "start": start,
                "end": end,
                "limit": 10000,
                "feed": "sip",
                "adjustment": "all",
            }
            if page_token:
                params["page_token"] = page_token
            data = None
            for attempt in range(4):
                try:
                    resp = requests.get(url, params=params, headers=headers, timeout=60)
                    if resp.status_code == 429:
                        wait = float(resp.headers.get("Retry-After", 2 * (attempt + 1)))
                        logger.warning("429 rate limit; sleeping %.1fs", wait)
                        time.sleep(wait)
                        continue
                    if resp.status_code != 200:
                        logger.warning("Bars HTTP %s: %s", resp.status_code, resp.text[:200])
                        time.sleep(2 * (attempt + 1))
                        continue
                    data = resp.json()
                    break
                except Exception as e:
                    logger.warning("Bars fetch error (attempt %d): %s", attempt + 1, e)
                    time.sleep(2 * (attempt + 1))
            if data is None:
                raise RuntimeError(f"Alpaca bars fetch failed for chunk starting {chunk[0]}")
            for sym, series in (data.get("bars") or {}).items():
                for b in series:
                    c = b.get("c")
                    if c:
                        bars[sym].append((b["t"][:10], float(c)))
            page_token = data.get("next_page_token")
            pages += 1
            time.sleep(0.25)
            if not page_token:
                break
        logger.info("Chunk %d-%d: %d pages, symbols so far: %d", ci, ci + len(chunk) - 1, pages, len(bars))

    out = {s: sorted(v) for s, v in bars.items() if v}
    cache.write_bytes(pickle.dumps({"start": start, "end": end, "bars": out}))
    logger.info("Fetched bars for %d/%d symbols -> cache %s", len(out), len(symbols), cache)
    return out


class ReplayHysteresis:
    """Faithful port of market_analyzer.apply_regime_hysteresis, date-driven."""

    def __init__(self):
        self.history = []

    def step(self, day: date, raw_score: float, raw_label: str, vix_value, vix_term_ratio, ema50_pct):
        is_friday = day.weekday() == 4
        crash = (
            vix_value is not None
            and vix_term_ratio is not None
            and vix_value > ma.REGIME_CRASH_VIX_LEVEL
            and vix_term_ratio > ma.REGIME_CRASH_VIX_TERM_MAX
        )
        if crash:
            # Production returns early and does NOT append to history on crash days.
            return "Defensive", 15.0, {
                "raw_regime": raw_label, "raw_score": raw_score,
                "persistence_days": 0, "crash_override": True,
                "reason": f"VIX {vix_value:.2f} crash override",
                "ema50_change_5d": None,
            }

        self.history.append({
            "date": day.isoformat(), "raw_score": raw_score,
            "raw_regime": raw_label, "ema50_pct": ema50_pct,
        })
        history = self.history[-60:]
        ema50_series = [h["ema50_pct"] for h in history if h.get("ema50_pct") is not None]
        ema50_change_5d = (ema50_series[-1] - ema50_series[-5]) if len(ema50_series) >= 5 else None

        band_counts = {}
        for h in reversed(history):
            band = ma._raw_regime_label(h.get("raw_score", 50.0))
            band_counts[band] = band_counts.get(band, 0) + 1

        current_band = ma._raw_regime_label(raw_score)
        days_in_band = band_counts.get(current_band, 1)
        persistence_met = days_in_band >= ma.REGIME_PERSISTENCE_DAYS
        final_label, final_score = current_band, raw_score
        reason = f"Score {raw_score:.1f} in {current_band} ({days_in_band}d)"

        if current_band in ("Caution / Chop", "Recovery Thrust", "Defensive"):
            # Downgrades are immediate in production (days_in_band >= 1 always true).
            final_label = current_band

        if current_band == "Risk-On":
            if persistence_met and (not ma.REGIME_UPGRADE_ONLY_FRIDAY or is_friday):
                final_label = "Risk-On"
            else:
                if len(history) >= 2:
                    prev = history[-2]
                    final_label = prev.get("regime") or ma._raw_regime_label(prev.get("raw_score", 50.0))
                    final_score = prev.get("score", raw_score)
                else:
                    final_label = "Caution / Chop"
                    final_score = max(raw_score, 60.0)
                wait = "Friday close" if (ma.REGIME_UPGRADE_ONLY_FRIDAY and not is_friday) else "persistence"
                reason = f"Upgrade to Risk-On pending {wait}"

        return final_label, round(final_score, 2), {
            "raw_regime": raw_label, "raw_score": raw_score,
            "persistence_days": days_in_band, "persistence_met": persistence_met,
            "is_friday": is_friday, "crash_override": False, "reason": reason,
            "ema50_change_5d": round(ema50_change_5d, 2) if ema50_change_5d is not None else None,
        }


def refine_recovery(final_label: str, ema50_pct: float, vs_200, ema50_change_5d):
    """Port of market_analyzer.refine_recovery_thrust."""
    if final_label != "Recovery Thrust":
        return final_label, None
    has_floor = ema50_pct >= 50.0
    reclaim = vs_200 is not None and vs_200 >= -3.0
    thrust = (ema50_change_5d or 0.0) >= 8.0
    if has_floor and (reclaim or thrust):
        return "Recovery Thrust", True
    return "Caution / Chop", False


def run_replay(bars, fred, out_dir: Path):
    """Day-by-day replay. Returns list of per-day row dicts."""
    symbols = sorted(set(CORE_SYMBOLS) | set(ma.SP500_BREADTH_SYMBOLS))
    # Prebuild per-symbol (dates, bar-dict list); dicts created once, slices share refs.
    store = {}
    for sym in symbols:
        series = bars.get(sym)
        if not series:
            continue
        dts = tuple(d for d, _ in series)
        dicts = [{"t": d, "c": c} for d, c in series]
        store[sym] = (dts, dicts)
    if "SPY" not in store:
        raise RuntimeError("SPY bars missing - cannot build trading calendar")

    spy_dates_all = [d for d, _ in bars["SPY"]]
    replay_dates = [d for d in spy_dates_all if REPLAY_START.isoformat() <= d <= REPLAY_END.isoformat()]
    logger.info("Replay days: %d (%s .. %s)", len(replay_dates), replay_dates[0], replay_dates[-1])

    vix_dates, vix_vals = fred["VIXCLS"]
    vxv_dates, vxv_vals = fred["VXVCLS"]
    oas_dates, oas_vals = fred["BAMLH0A0HYM2"]

    hyst_A, hyst_B = ReplayHysteresis(), ReplayHysteresis()
    rows = []
    t0 = time.time()
    for idx, ts in enumerate(replay_dates):
        day = date.fromisoformat(ts)
        win_start = (day - timedelta(days=WINDOW_DAYS)).isoformat()
        prev_ts = replay_dates[idx - 1] if idx > 0 else (day - timedelta(days=1)).isoformat()

        slice_bars = {}
        for sym, (dts, dicts) in store.items():
            lo = bisect.bisect_left(dts, win_start)
            hi = bisect.bisect_right(dts, ts)
            if hi - lo >= 2:
                slice_bars[sym] = dicts[lo:hi]
        # No-lookahead invariant
        assert all(sb[-1]["t"] <= ts for sb in slice_bars.values())

        vix = leval(vix_dates, vix_vals, day)
        vxv = leval(vxv_dates, vxv_vals, day)
        oas = leval(oas_dates, oas_vals, date.fromisoformat(prev_ts))  # T+1 lag

        fred_vix_term = {"vix": vix, "vxv": vxv} if (vix and vxv) else None
        fred_credit = (
            {"spread_bp": oas * 100.0, "score": fred_band_oas_score(oas * 100.0),
             "date": prev_ts, "source": "fred_hy_oas"}
            if oas is not None else None
        )
        fred_vix_A = {"vix": vix, "score": ma._vix_to_score(vix), "source": "cboe_live"} if vix else None
        fred_vix_B = {"vix": vix, "score": fred_band_vix_score(vix), "source": "fred_vixcls"} if vix else None

        primary_trend = ma.compute_primary_trend(slice_bars)
        internal_breadth = ma.compute_internal_breadth(slice_bars, output_dir=None)
        vc_A = ma.compute_vol_credit_regime(slice_bars, fred_vix_A, fred_vix_term, fred_credit)
        vc_B = ma.compute_vol_credit_regime(slice_bars, fred_vix_B, fred_vix_term, fred_credit)

        score_A, bd_A = ma.compute_regime_score(primary_trend, internal_breadth, vc_A, 50.0)
        score_B, bd_B = ma.compute_regime_score(primary_trend, internal_breadth, vc_B, 50.0)
        raw_A, raw_B = ma._raw_regime_label(score_A), ma._raw_regime_label(score_B)

        ema50_pct = internal_breadth.get("ema50", {}).get("pct", 0.0)
        vs_200 = primary_trend.get("SPY", {}).get("price_vs_sma200_pct")

        fin_A, fscore_A, det_A = hyst_A.step(day, score_A, raw_A, vc_A.get("vix_value"), vc_A.get("vix_term_ratio"), ema50_pct)
        fin_B, fscore_B, det_B = hyst_B.step(day, score_B, raw_B, vc_B.get("vix_value"), vc_B.get("vix_term_ratio"), ema50_pct)

        chg5_A = det_A.get("ema50_change_5d")
        fin_A, rt_conf_A = refine_recovery(fin_A, ema50_pct, vs_200, chg5_A)
        chg5_B = det_B.get("ema50_change_5d")
        fin_B, rt_conf_B = refine_recovery(fin_B, ema50_pct, vs_200, chg5_B)

        spy_close = slice_bars["SPY"][-1]["c"] if "SPY" in slice_bars else None
        rows.append({
            "date": ts, "spy_close": spy_close,
            "trend_score": bd_A["trend"], "breadth_score": bd_A["breadth"],
            "ema50_pct": ema50_pct, "ema50_change_5d": chg5_A,
            "vol_credit_A": bd_A["vol_credit"], "vol_credit_B": bd_B["vol_credit"],
            "vix": vix, "vxv": vxv,
            "vix_term_ratio": vc_A.get("vix_term_ratio"),
            "oas_bp": round(oas * 100.0, 1) if oas is not None else None,
            "credit_score": vc_A.get("credit", {}).get("score"),
            "score_A": score_A, "raw_A": raw_A, "regime_A": fin_A,
            "crash_A": det_A.get("crash_override", False),
            "exposure_A": ma.REGIME_EXPOSURE_TARGETS.get(fin_A, 0.50),
            "score_B": score_B, "raw_B": raw_B, "regime_B": fin_B,
            "crash_B": det_B.get("crash_override", False),
            "rt_confirmed_A": rt_conf_A, "rt_confirmed_B": rt_conf_B,
            "vs_200": vs_200,
        })
        if (idx + 1) % 250 == 0:
            logger.info("  replayed %d/%d days (%.0fs)", idx + 1, len(replay_dates), time.time() - t0)

    logger.info("Replay complete: %d days in %.0fs", len(rows), time.time() - t0)
    return rows


def add_forward_returns(rows):
    """Attach fwd 5d/21d SPY returns and 21d forward max drawdown (evaluation only)."""
    closes = [r["spy_close"] for r in rows]
    for i, r in enumerate(rows):
        for h in (5, 21):
            if i + h < len(rows) and closes[i]:
                r[f"fwd{h}d"] = (closes[i + h] / closes[i] - 1.0) * 100.0
            else:
                r[f"fwd{h}d"] = None
        if i + 21 < len(rows) and closes[i]:
            window = closes[i + 1: i + 22]
            r["mdd21"] = (min(window) / closes[i] - 1.0) * 100.0
        else:
            r["mdd21"] = None


def diag_occupancy(rows, key="regime_A"):
    def occupancy(sub):
        n = len(sub)
        return {g: round(100.0 * sum(1 for r in sub if r[key] == g) / n, 1) if n else 0.0 for g in REGIMES}
    out = {"overall": occupancy(rows), "days": len(rows)}
    for name, (a, b) in EPISODES.items():
        sub = [r for r in rows if a.isoformat() <= r["date"] <= b.isoformat()]
        out[name] = occupancy(sub)
        out[name]["days"] = len(sub)
    return out


def diag_transitions(rows, key="regime_A"):
    matrix = {g: {h: 0 for h in REGIMES} for g in REGIMES}
    runs = []
    prev = None
    for r in rows:
        cur = r[key]
        if prev is not None and cur != prev:
            matrix[prev][cur] += 1
        if cur != prev:
            runs.append([cur, r["date"], r["date"], 1])
        else:
            runs[-1][2] = r["date"]
            runs[-1][3] += 1
        prev = cur
    dwell = {g: [run[3] for run in runs if run[0] == g] for g in REGIMES}
    dwell_stats = {}
    for g, ds in dwell.items():
        if ds:
            ds_sorted = sorted(ds)
            dwell_stats[g] = {
                "runs": len(ds), "mean": round(sum(ds) / len(ds), 1),
                "median": ds_sorted[len(ds) // 2], "max": max(ds),
            }
    return {"matrix": matrix, "total_switches": sum(sum(m.values()) for m in matrix.values()),
            "dwell_days": dwell_stats}


def diag_forward(rows, key="regime_A"):
    valid = [r for r in rows if r["fwd21d"] is not None]
    def stats(sub):
        out = {"n": len(sub)}
        for f in ("fwd5d", "fwd21d", "mdd21"):
            vals = [r[f] for r in sub if r[f] is not None]
            if vals:
                s = sorted(vals)
                out[f] = {
                    "mean": round(sum(vals) / len(vals), 2),
                    "median": round(s[len(s) // 2], 2),
                    "p10": round(s[max(0, int(0.1 * len(s)))], 2),
                    "p90": round(s[min(len(s) - 1, int(0.9 * len(s)))], 2),
                    "min": round(s[0], 2),
                }
        pos = [r for r in sub if r["fwd21d"] is not None and r["fwd21d"] > 0]
        out["fwd21_hit_pct"] = round(100.0 * len(pos) / len(sub), 1) if sub else 0.0
        return out
    out = {g: stats([r for r in valid if r[key] == g]) for g in REGIMES}
    out["ALL"] = stats(valid)
    return out


def diag_recovery_lag(rows, key="regime_A"):
    """For each trough: days from SPY closing trough to (a) exit Defensive, (b) Risk-On."""
    by_date = {r["date"]: r for r in rows}
    out = {}
    for name, (a, b) in TROUGH_WINDOWS.items():
        window = [r for r in rows if a.isoformat() <= r["date"] <= b.isoformat() and r["spy_close"]]
        if not window:
            continue
        trough = min(window, key=lambda r: r["spy_close"])
        tdate = trough["date"]
        after = [r for r in rows if r["date"] > tdate]
        exit_def = next((r for r in after if r[key] != "Defensive"), None)
        risk_on = next((r for r in after if r[key] == "Risk-On"), None)
        def lag(hit):
            if not hit:
                return None
            tds = sum(1 for r in rows if tdate < r["date"] <= hit["date"])
            cal = (date.fromisoformat(hit["date"]) - date.fromisoformat(tdate)).days
            return {"date": hit["date"], "trading_days": tds, "calendar_days": cal,
                    "spy_off_trough_pct": round((hit["spy_close"] / trough["spy_close"] - 1) * 100, 1),
                    "regime_at_exit": hit[key]}
        out[name] = {
            "trough_date": tdate, "trough_close": trough["spy_close"],
            "regime_on_trough_day": trough[key],
            "exit_defensive": lag(exit_def),
            "risk_on": lag(risk_on),
        }
    return out


REGIME_COLORS = {"Risk-On": "#2ecc71", "Caution / Chop": "#f1c40f",
                 "Recovery Thrust": "#3498db", "Defensive": "#e74c3c"}


def make_chart(rows, out_dir: Path):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates

    dates = [date.fromisoformat(r["date"]) for r in rows]
    spy = [r["spy_close"] for r in rows]
    fig, (ax1, ax2, ax3) = plt.subplots(3, 1, figsize=(16, 11), sharex=True,
                                       gridspec_kw={"height_ratios": [3, 2, 1.4]})
    # Regime background shading (run-length axvspan)
    prev, start_i = None, 0
    for i, r in enumerate(rows):
        if r["regime_A"] != prev:
            if prev is not None:
                ax1.axvspan(dates[start_i], dates[i - 1], color=REGIME_COLORS.get(prev, "#999"), alpha=0.22, lw=0)
            prev, start_i = r["regime_A"], i
    ax1.axvspan(dates[start_i], dates[-1], color=REGIME_COLORS.get(prev, "#999"), alpha=0.22, lw=0)
    ax1.plot(dates, spy, color="black", lw=1.1)
    ax1.set_yscale("log")
    ax1.set_title("SPY with replayed regime (variant A: CBOE/_vix_to_score mapping)  |  green=Risk-On  yellow=Caution  blue=Recovery  red=Defensive")
    ax1.grid(alpha=0.3)
    handles = [plt.Rectangle((0, 0), 1, 1, color=c, alpha=0.4) for c in REGIME_COLORS.values()]
    ax1.legend(handles, REGIME_COLORS.keys(), loc="upper left", fontsize=8)

    ax2.plot(dates, [r["score_A"] for r in rows], color="#2c3e50", lw=1.0, label="regime score (A)")
    ax2.plot(dates, [r["score_B"] for r in rows], color="#95a5a6", lw=0.7, alpha=0.8, label="regime score (B: FRED VIX bands)")
    for thr, lbl in ((70, "Risk-On"), (50, "Caution"), (30, "Recovery")):
        ax2.axhline(thr, color="#888", ls="--", lw=0.7)
        ax2.text(dates[5], thr + 1, lbl, fontsize=7, color="#555")
    ax2.set_ylim(0, 100); ax2.set_ylabel("score"); ax2.grid(alpha=0.3); ax2.legend(fontsize=8, loc="lower left")

    ax3.plot(dates, [r["ema50_pct"] for r in rows], color="#8e44ad", lw=0.9)
    ax3.axhline(50, color="#888", ls="--", lw=0.7)
    ax3.set_ylabel("% > EMA50"); ax3.set_ylim(0, 100); ax3.grid(alpha=0.3)
    ax3.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))

    fig.tight_layout()
    png = out_dir / "regime_replay.png"
    fig.savefig(png, dpi=110)
    logger.info("Chart -> %s", png)
    return png


def write_report(rows, diags, out_dir: Path, png_name: str):
    occA, occB = diags["occ_A"], diags["occ_B"]
    tr = diags["trans_A"]
    fwd = diags["fwd_A"]
    lagA, lagB = diags["lag_A"], diags["lag_B"]
    crash_days = sum(1 for r in rows if r["crash_A"])
    proxy_days = sum(1 for r in rows if r["oas_bp"] is None)

    def occ_line(occ):
        cells = [f"{occ.get(g, 0.0):.1f}%" if not isinstance(occ.get(g), dict) else "" for g in REGIMES]
        return "| " + " | ".join(cells) + f" | {occ.get('days', '')} |"

    L = []
    L.append("# Regime Engine Replay - 2018-2024\n")
    L.append(f"Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}  ")
    L.append(f"Days replayed: **{len(rows)}** ({rows[0]['date']} .. {rows[-1]['date']})  ")
    L.append(f"Chart: `{png_name}`\n")
    L.append("## Method / parity notes")
    L.append("- Component math reused verbatim from `market_analyzer.py` (trend, internal breadth, vol-credit, composite score).")
    L.append("- Rolling 270-calendar-day Alpaca SIP window per replay day (matches `fetch_daily_bars(days=260)`); EMA200 breadth leg inactive, as in production.")
    L.append("- VIX/VXV same-day close (FRED); HY OAS lagged 1 trading day. **FRED now only redistributes ~3y of ICE BofA HY OAS history (observed from 2023-12-11)** — before that the replay passes `fred_credit=None`, so the engine uses its own HYG/IEF proxy fallback. This exercises exactly the normalization path commit 628232f introduced.")
    L.append("- Sentiment leg fixed at neutral 50.0 (10% weight; historical FGI not reconstructable).")
    L.append("- Variant A = production `_vix_to_score` mapping; Variant B = FRED fallback bands (sensitivity).")
    L.append("- Hysteresis quirks preserved: persistence = count of band occurrences within trailing 60 entries (not consecutive), crash-override days skip history append, Risk-On upgrades need 3-day persistence AND Friday.\n")

    L.append("## 1. State occupancy (% of days)")
    L.append("| Period | Risk-On | Caution / Chop | Recovery Thrust | Defensive | days |")
    L.append("|---|---|---|---|---|---|")
    for name in ["overall"] + list(EPISODES):
        L.append(f"| {name} (A) " + occ_line(occA[name] if name != "overall" else occA["overall"]))
    L.append(f"\nVariant B overall: " + ", ".join(f"{g} {occB['overall'][g]}%" for g in REGIMES) + "\n")

    L.append("## 2. Transitions (variant A)")
    L.append(f"Total regime switches: **{tr['total_switches']}** over {len(rows)} days "
             f"(~1 per {len(rows)/max(1,tr['total_switches']):.1f} days)\n")
    L.append("| from \\ to | " + " | ".join(REGIMES) + " |")
    L.append("|---|---|---|---|---|")
    for g in REGIMES:
        L.append(f"| **{g}** | " + " | ".join(str(tr["matrix"][g][h]) for h in REGIMES) + " |")
    L.append("\nDwell time (trading days per continuous run):")
    L.append("| Regime | runs | mean | median | max |")
    L.append("|---|---|---|---|---|")
    for g in REGIMES:
        d = tr["dwell_days"].get(g)
        L.append(f"| {g} | {d['runs']} | {d['mean']} | {d['median']} | {d['max']} |" if d else f"| {g} | 0 | - | - | - |")
    L.append("")

    L.append("## 3. Forward SPY returns / MDD by regime (variant A)")
    L.append("| Regime | n | fwd5d mean | fwd21d mean | fwd21d median | fwd21d p10 | fwd21d p90 | fwd21d hit% | mdd21 mean | mdd21 worst |")
    L.append("|---|---|---|---|---|---|---|---|---|---|")
    for g in REGIMES + ["ALL"]:
        s = fwd[g]
        if s["n"]:
            L.append(f"| {g} | {s['n']} | {s['fwd5d']['mean']} | {s['fwd21d']['mean']} | {s['fwd21d']['median']} | {s['fwd21d']['p10']} | {s['fwd21d']['p90']} | {s['fwd21_hit_pct']} | {s['mdd21']['mean']} | {s['mdd21']['min']} |")
    L.append("")

    L.append("## 4. Recovery lag after troughs (variant A)")
    L.append("| Episode | Trough | Regime at trough | Exit Defensive | Risk-On |")
    L.append("|---|---|---|---|---|")
    for name, d in lagA.items():
        ed = d["exit_defensive"]; ro = d["risk_on"]
        ed_s = f"{ed['date']} (+{ed['trading_days']}td/{ed['calendar_days']}cd, SPY {ed['spy_off_trough_pct']:+}%)" if ed else "never"
        ro_s = f"{ro['date']} (+{ro['trading_days']}td/{ro['calendar_days']}cd, SPY {ro['spy_off_trough_pct']:+}%)" if ro else "never in sample"
        L.append(f"| {name} | {d['trough_date']} | {d['regime_on_trough_day']} | {ed_s} | {ro_s} |")
    L.append("")
    L.append("Variant B 2020 comparison: exit Defensive = "
             f"{(lagB.get('2020 COVID (trough 2020-03-23)') or {}).get('exit_defensive') or 'n/a'}, Risk-On = "
             f"{(lagB.get('2020 COVID (trough 2020-03-23)') or {}).get('risk_on') or 'n/a'}\n")

    L.append("## Notable engine behaviours observed")
    L.append(f"- Crash override fired on **{crash_days}** days (VIX>30 & VIX/VXV>1.05).")
    L.append(f"- HY OAS unavailable on **{proxy_days}** days ({100.0*proxy_days/len(rows):.0f}%) — those days used the engine's HYG/IEF proxy fallback, same as production on a FRED outage.")
    L.append("- See caveats: survivorship bias (current 100-name universe replayed back to 2018), FGI neutral, no transaction-cost/exposure simulation - this validates regime *classification*, not P&L.")
    report = out_dir / "regime_replay_report.md"
    report.write_text("\n".join(L))
    logger.info("Report -> %s", report)
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true", help="Refetch bars (ignore cache)")
    ap.add_argument("--out-dir", default="analysis")
    args = ap.parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    cfg = ma.find_config()
    fred_key = load_fred_key()
    if not fred_key:
        raise RuntimeError("FRED_API_KEY not found in /opt/stonk-ai/.env or env")

    symbols = sorted(set(CORE_SYMBOLS) | set(ma.SP500_BREADTH_SYMBOLS))
    bars = fetch_bars_bulk(symbols, cfg, FETCH_START, (REPLAY_END + timedelta(days=1)).isoformat(), out_dir, refresh=args.refresh)
    missing = [s for s in symbols if s not in bars]
    logger.info("Universe: %d symbols fetched; missing: %s", len(bars), missing or "none")

    fred = {
        "VIXCLS": fetch_fred_history("VIXCLS", FETCH_START, fred_key),
        "VXVCLS": fetch_fred_history("VXVCLS", FETCH_START, fred_key),
        "BAMLH0A0HYM2": fetch_fred_history("BAMLH0A0HYM2", FETCH_START, fred_key),
    }

    rows = run_replay(bars, fred, out_dir)
    add_forward_returns(rows)

    csv_path = out_dir / "regime_replay_daily.csv"
    with open(csv_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    logger.info("Daily CSV -> %s", csv_path)

    diags = {
        "occ_A": diag_occupancy(rows, "regime_A"),
        "occ_B": diag_occupancy(rows, "regime_B"),
        "trans_A": diag_transitions(rows, "regime_A"),
        "fwd_A": diag_forward(rows, "regime_A"),
        "lag_A": diag_recovery_lag(rows, "regime_A"),
        "lag_B": diag_recovery_lag(rows, "regime_B"),
    }
    (out_dir / "regime_replay_diagnostics.json").write_text(json.dumps(diags, indent=2, default=str))

    png = make_chart(rows, out_dir)
    write_report(rows, diags, out_dir, png.name)

    # Headline summary for chat
    occ = diags["occ_A"]["overall"]
    print("\n=== HEADLINES (variant A) ===")
    print("Occupancy:", {g: occ[g] for g in REGIMES})
    for name, d in diags["lag_A"].items():
        print(f"{name}: trough {d['trough_date']} regime={d['regime_on_trough_day']} exitDef={d['exit_defensive']} riskOn={d['risk_on']}")
    f = diags["fwd_A"]
    for g in REGIMES:
        if f[g]["n"]:
            print(f"fwd21 by {g}: mean {f[g]['fwd21d']['mean']} hit {f[g]['fwd21_hit_pct']}% mdd_mean {f[g]['mdd21']['mean']}")


if __name__ == "__main__":
    sys.exit(main())
