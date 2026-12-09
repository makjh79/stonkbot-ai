#!/usr/bin/env python3
"""
regime_tuning_sweep.py - A/B sweep of regime hysteresis/crash rules.

Single replay pass: component scores computed once per day (production math,
VIX variant A), then N hysteresis configurations run in lockstep on the same
raw scores. Compares crash-entry lag, recovery lag, overlay economics, and
whipsaw per configuration. Analysis only - no production constants changed.
"""
import json
import logging
from datetime import date, timedelta
from pathlib import Path

import market_analyzer as ma
import regime_replay as rr

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("tuning_sweep")

CONFIGS = {
    "base":        {},
    "fast_crash":  {"crash_vix": 25.0},
    "spike":       {"vix_spike": 0.40},
    "no_friday":   {"friday_only": False},
    "persist2":    {"persistence": 2},
    "thr67":       {"risk_on_threshold": 67.0},
    "thr65":       {"risk_on_threshold": 65.0},
    "combo":       {"crash_vix": 25.0, "risk_on_threshold": 65.0},
}


def band_label(score: float, thr: float = ma.REGIME_THRESHOLD_RISK_ON) -> str:
    if score >= thr:
        return "Risk-On"
    if score >= ma.REGIME_THRESHOLD_CAUTION:
        return "Caution / Chop"
    if score >= ma.REGIME_THRESHOLD_RECOVERY:
        return "Recovery Thrust"
    return "Defensive"


class CfgHysteresis:
    """ReplayHysteresis with tunable crash level, spike trigger, persistence, Friday rule."""

    def __init__(self, crash_vix=ma.REGIME_CRASH_VIX_LEVEL, crash_term=ma.REGIME_CRASH_VIX_TERM_MAX,
                 persistence=ma.REGIME_PERSISTENCE_DAYS, friday_only=ma.REGIME_UPGRADE_ONLY_FRIDAY,
                 vix_spike=None, risk_on_threshold=ma.REGIME_THRESHOLD_RISK_ON):
        self.history = []
        self.crash_vix, self.crash_term = crash_vix, crash_term
        self.persistence, self.friday_only = persistence, friday_only
        self.vix_spike = vix_spike
        self.ro_thr = risk_on_threshold
        self.vix_hist = []
        self.spike_days = 0

    def step(self, day, raw_score, raw_label, vix_value, vix_term_ratio, ema50_pct):
        is_friday = day.weekday() == 4
        spike = False
        if self.vix_spike and vix_value is not None and len(self.vix_hist) >= 2:
            ref = min(x for x in self.vix_hist[-2:] if x)
            if ref and vix_value > 20 and (vix_value / ref - 1) > self.vix_spike:
                spike = True
        crash = spike or (
            vix_value is not None and vix_term_ratio is not None
            and vix_value > self.crash_vix and vix_term_ratio > self.crash_term)
        if vix_value is not None:
            self.vix_hist.append(vix_value)
        if crash:
            self.spike_days += int(spike)
            return "Defensive", 15.0, {"crash_override": True, "ema50_change_5d": None}

        self.history.append({"date": day.isoformat(), "raw_score": raw_score,
                             "raw_regime": raw_label, "ema50_pct": ema50_pct})
        history = self.history[-60:]
        ema50_series = [h["ema50_pct"] for h in history if h.get("ema50_pct") is not None]
        chg5 = (ema50_series[-1] - ema50_series[-5]) if len(ema50_series) >= 5 else None

        band_counts = {}
        for h in reversed(history):
            b = band_label(h.get("raw_score", 50.0), self.ro_thr)
            band_counts[b] = band_counts.get(b, 0) + 1
        current = band_label(raw_score, self.ro_thr)
        days_in_band = band_counts.get(current, 1)
        persistence_met = days_in_band >= self.persistence
        final_label, final_score = current, raw_score

        if current == "Risk-On":
            if persistence_met and (not self.friday_only or is_friday):
                final_label = "Risk-On"
            else:
                if len(history) >= 2:
                    prev = history[-2]
                    final_label = prev.get("regime") or band_label(prev.get("raw_score", 50.0), self.ro_thr)
                    final_score = prev.get("score", raw_score)
                else:
                    final_label, final_score = "Caution / Chop", max(raw_score, 60.0)
        return final_label, round(final_score, 2), {"crash_override": False, "ema50_change_5d": chg5}


def overlay_metrics(series):
    """series: list of (date, spy_close, exposure) -> dict of metrics."""
    eq = [1.0]
    for i in range(1, len(series)):
        ret = series[i][1] / series[i - 1][1] - 1
        eq.append(eq[-1] * (1 + series[i - 1][2] * ret))
    dates = [s[0] for s in series]
    n = len(eq)
    years = (date.fromisoformat(dates[-1]) - date.fromisoformat(dates[0])).days / 365.25
    cagr = (eq[-1] / eq[0]) ** (1 / years) - 1
    pk, mdd = eq[0], 0.0
    rets = []
    for i in range(1, n):
        rets.append(eq[i] / eq[i - 1] - 1)
        pk = max(pk, eq[i])
        mdd = min(mdd, eq[i] / pk - 1)
    mean = sum(rets) / len(rets)
    vol = (sum((r - mean) ** 2 for r in rets) / len(rets)) ** 0.5 * (252 ** 0.5)
    sharpe = (mean * 252) / vol if vol else 0
    # 2023-24 capture vs B&H
    seg = [s for s in series if "2023-01-03" <= s[0] <= "2024-12-31"]
    seg_eq = [1.0]
    for i in range(1, len(seg)):
        seg_eq.append(seg_eq[-1] * (1 + seg[i - 1][2] * (seg[i][1] / seg[i - 1][1] - 1)))
    bh_2324 = seg[-1][1] / seg[0][1] - 1
    return {"cagr": round(cagr * 100, 2), "max_dd": round(mdd * 100, 1),
            "sharpe": round(sharpe, 2), "ret_2324": round((seg_eq[-1] - 1) * 100, 1),
            "bh_2324": round(bh_2324 * 100, 1)}


def lag_metrics(days):
    """days: list of (date, regime, spy_close)."""
    out = {}
    peak20 = max((d for d in days if "2020-01-01" <= d[0] <= "2020-02-29"), key=lambda x: x[2])
    after = [d for d in days if d[0] > peak20[0]]
    fd = next((d for d in after if d[1] == "Defensive"), None)
    out["covid_entry"] = (
        {"date": fd[0], "td": sum(1 for d in days if peak20[0] < d[0] <= fd[0]),
         "off_peak_pct": round((fd[2] / peak20[2] - 1) * 100, 1)} if fd else None)
    for name, (a, b) in {"2018Q4": ("2018-10-01", "2018-12-31"),
                         "2020": ("2020-02-19", "2020-04-30"),
                         "2022": ("2022-06-01", "2022-12-30")}.items():
        win = [d for d in days if a <= d[0] <= b]
        trough = min(win, key=lambda x: x[2])
        after_t = [d for d in days if d[0] > trough[0]]
        ro = next((d for d in after_t if d[1] == "Risk-On"), None)
        out[f"risk_on_{name}"] = (
            {"date": ro[0], "td": sum(1 for d in days if trough[0] < d[0] <= ro[0]),
             "off_trough_pct": round((ro[2] / trough[2] - 1) * 100, 1)} if ro else None)
    return out


def main():
    out_dir = Path("analysis")
    cfg = ma.find_config()
    fred_key = rr.load_fred_key()
    symbols = sorted(set(rr.CORE_SYMBOLS) | set(ma.SP500_BREADTH_SYMBOLS))
    bars = rr.fetch_bars_bulk(symbols, cfg, rr.FETCH_START, "2025-01-01", out_dir, refresh=False)
    fred = {s: rr.fetch_fred_history(s, rr.FETCH_START, fred_key) for s in ("VIXCLS", "VXVCLS", "BAMLH0A0HYM2")}

    store = {}
    for sym in symbols:
        series = bars.get(sym)
        if series:
            store[sym] = (tuple(d for d, _ in series), [{"t": d, "c": c} for d, c in series])
    spy_dates_all = [d for d, _ in bars["SPY"]]
    replay_dates = [d for d in spy_dates_all if rr.REPLAY_START.isoformat() <= d <= rr.REPLAY_END.isoformat()]
    vix_d, vix_v = fred["VIXCLS"]; vxv_d, vxv_v = fred["VXVCLS"]; oas_d, oas_v = fred["BAMLH0A0HYM2"]

    machines = {name: CfgHysteresis(**kw) for name, kw in CONFIGS.items()}
    daily = {name: [] for name in CONFIGS}
    import bisect, time
    t0 = time.time()
    for idx, ts in enumerate(replay_dates):
        day = date.fromisoformat(ts)
        win_start = (day - timedelta(days=rr.WINDOW_DAYS)).isoformat()
        prev_ts = replay_dates[idx - 1] if idx > 0 else (day - timedelta(days=1)).isoformat()
        slice_bars = {}
        for sym, (dts, dicts) in store.items():
            lo = bisect.bisect_left(dts, win_start)
            hi = bisect.bisect_right(dts, ts)
            if hi - lo >= 2:
                slice_bars[sym] = dicts[lo:hi]
        vix = rr.leval(vix_d, vix_v, day)
        vxv = rr.leval(vxv_d, vxv_v, day)
        oas = rr.leval(oas_d, oas_v, date.fromisoformat(prev_ts))
        fred_vix_term = {"vix": vix, "vxv": vxv} if (vix and vxv) else None
        fred_credit = ({"spread_bp": oas * 100.0, "score": rr.fred_band_oas_score(oas * 100.0),
                        "date": prev_ts, "source": "fred_hy_oas"} if oas is not None else None)
        fred_vix_A = {"vix": vix, "score": ma._vix_to_score(vix), "source": "cboe_live"} if vix else None

        trend = ma.compute_primary_trend(slice_bars)
        breadth = ma.compute_internal_breadth(slice_bars, output_dir=None)
        vc = ma.compute_vol_credit_regime(slice_bars, fred_vix_A, fred_vix_term, fred_credit)
        score, _ = ma.compute_regime_score(trend, breadth, vc, 50.0)
        raw = ma._raw_regime_label(score)
        ema50_pct = breadth.get("ema50", {}).get("pct", 0.0)
        vs_200 = trend.get("SPY", {}).get("price_vs_sma200_pct")
        spy_close = slice_bars["SPY"][-1]["c"]

        for name, m in machines.items():
            raw_c = band_label(score, m.ro_thr)
            label, _, det = m.step(day, score, raw_c, vc.get("vix_value"), vc.get("vix_term_ratio"), ema50_pct)
            label, _ = rr.refine_recovery(label, ema50_pct, vs_200, det.get("ema50_change_5d"))
            daily[name].append((ts, label, spy_close))
    logger.info("Sweep replay done: %d days x %d configs in %.0fs", len(replay_dates), len(CONFIGS), time.time() - t0)

    results = {}
    for name, days in daily.items():
        switches = sum(1 for i in range(1, len(days)) if days[i][1] != days[i - 1][1])
        series = [(d, c, ma.REGIME_EXPOSURE_TARGETS.get(g, 0.50)) for d, g, c in days]
        occ = {g: round(100 * sum(1 for d in days if d[1] == g) / len(days), 1) for g in rr.REGIMES}
        results[name] = {**overlay_metrics(series), "switches": switches,
                         "spike_days": machines[name].spike_days, "occupancy": occ,
                         **lag_metrics(days)}

    Path("analysis/regime_tuning_sweep.json").write_text(json.dumps(results, indent=2))
    print("\nconfig      CAGR   maxDD  Sharpe  23-24 vs B&H   switches  spike  COVID entry        Risk-On after 2020 trough")
    for name, r in results.items():
        ce = r["covid_entry"]; ro = r["risk_on_2020"]
        print(f"{name:11} {r['cagr']:5.2f}  {r['max_dd']:6.1f}  {r['sharpe']:5.2f}  {r['ret_2324']:5.1f} vs {r['bh_2324']:5.1f}  {r['switches']:5d}   {r['spike_days']:4d}   "
              f"{(ce['date'] + ' ' + str(ce['off_peak_pct']) + '%') if ce else 'n/a':18} {(ro['date'] + ' +' + str(ro['td']) + 'td ' + str(ro['off_trough_pct']) + '%') if ro else 'n/a'}")


if __name__ == "__main__":
    main()
