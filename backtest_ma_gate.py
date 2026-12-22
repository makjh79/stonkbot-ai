#!/usr/bin/env python3
"""Backtest: SPY 200-day MA trend gate on the StonkBOT 12-1 momentum sleeve.

Standalone — imports STOCKS / ETFS / apply_dual_threshold / load_alpaca_config
from the production dm_tracker.py but never modifies it.

Variants (daily mark-to-market, trade at signal day's close):
  A - Baseline: 100% equity sleeve, dual-threshold momentum (enter rank<=8,
      exit rank>12, max 10, no backfill), equal weight.
  B - MA gate:  2 consecutive SPY closes below 200d SMA -> sleeve capped at
      50% equity / 50% SHY; 2 consecutive closes back above -> 100% equity.
  C - Hard gate: same trigger but sleeve -> 0% equity (100% SHY) while gated.

Data: Alpaca market-data API daily bars, adjustment=all (total-return style
adjusted close), 2017-01-01 -> present, cached to a pickle next to this file.

LIMITATION: the production FGI/radar regime cannot be replayed historically
(radar history starts 2026-12-06) so it is held constant at 100% baseline;
this test isolates the MA gate's marginal effect on the momentum sleeve.
"""
import json
import os
import pickle
import sys
import time
import urllib.parse
from datetime import datetime

import requests

sys.path.insert(0, "/opt/stonk-ai/dm_paper")
from dm_tracker import STOCKS, ETFS, apply_dual_threshold, load_alpaca_config  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_PATH = os.path.join(HERE, "ma_gate_bars_cache.pkl")
OUT_DIR = "/root/.openclaw/workspace/backtest_ma_gate"

START_FETCH = "2016-10-01"  # covers 252-trading-day momentum warmup for sim start 2018-01-02
SIM_START = "2018-01-02"
START_EQUITY = 100_000.0
SLEEVE = "SHY"  # defensive asset for gated variants

SYMBOLS = list(dict.fromkeys(STOCKS + ETFS + ["SPY"]))


# ---------------------------------------------------------------- fetch ----

def fetch_bars_full(symbol: str, cfg: dict) -> dict[str, float]:
    """Fetch all daily bars (adjusted close) from START_FETCH to now, paginated."""
    data_url = cfg.get("data_url", "https://data.alpaca.markets").rstrip("/")
    headers = {
        "APCA-API-KEY-ID": cfg.get("api_key") or cfg.get("APCA_API_KEY_ID"),
        "APCA-API-SECRET-KEY": cfg.get("api_secret") or cfg.get("APCA_API_SECRET_KEY"),
        "Accept": "application/json",
    }
    out: dict[str, float] = {}
    page_token = None
    session = requests.Session()
    session.headers.update(headers)
    while True:
        url = (
            f"{data_url}/v2/stocks/{urllib.parse.quote(symbol, safe='')}/bars"
            f"?timeframe=1Day&start={START_FETCH}T00:00:00Z"
            f"&limit=10000&adjustment=all"
        )
        if page_token:
            url += f"&page_token={urllib.parse.quote(page_token, safe='')}"
        for attempt in range(5):
            r = session.get(url, timeout=60)
            if r.status_code == 200:
                break
            if r.status_code in (429, 500, 502, 503, 504):
                wait = min(30, 2 ** attempt + 1)
                print(f"  {symbol}: HTTP {r.status_code}, retry in {wait}s")
                time.sleep(wait)
                continue
            raise RuntimeError(f"bars {symbol}: {r.status_code} {r.text[:200]}")
        else:
            raise RuntimeError(f"bars {symbol}: failed after retries")
        d = r.json()
        for b in d.get("bars", []) or []:
            out[b["t"][:10]] = float(b["c"])
        page_token = d.get("next_page_token")
        if not page_token:
            return out


def load_all_bars() -> dict[str, dict[str, float]]:
    cache = {}
    if os.path.exists(CACHE_PATH):
        with open(CACHE_PATH, "rb") as f:
            cache = pickle.load(f)
    cfg = load_alpaca_config()
    P = {}
    for k, s in enumerate(SYMBOLS):
        if s in cache and cache[s]:
            P[s] = cache[s]
            continue
        bars = fetch_bars_full(s, cfg)
        if not bars:
            print(f"WARN: no bars for {s}; skipping")
            continue
        P[s] = bars
        cache[s] = bars
        with open(CACHE_PATH, "wb") as f:
            pickle.dump(cache, f)
        print(f"fetched {s}: {len(bars)} bars {min(bars)}..{max(bars)} "
              f"({k + 1}/{len(SYMBOLS)})")
        time.sleep(0.15)
    return P


# ------------------------------------------------------------- simulate ----

def build_spy_gate(ds, spy):
    """Return (sma200 list, gated list) indexed like ds.

    Gate ON when 2 consecutive closes below SMA200; OFF when 2 consecutive
    closes back above. State persists otherwise. SMA uses close prices up to
    and including that day; needs 200 points.
    """
    n = len(ds)
    sma = [None] * n
    closes = [spy.get(d) for d in ds]
    run = 0.0
    for i in range(n):
        c = closes[i]
        if c is not None:
            run += c
        if i >= 200 and closes[i - 200] is not None:
            run -= closes[i - 200]
        if i >= 199:
            window = closes[i - 199:i + 1]
            sma[i] = sum(window) / 200.0 if all(v is not None for v in window) else None
    gated = [False] * n
    state = False
    for i in range(n):
        if sma[i] is not None and i >= 1 and sma[i - 1] is not None:
            c0, c1 = closes[i - 1], closes[i]
            if not state and c0 < sma[i - 1] and c1 < sma[i]:
                state = True
            elif state and c0 > sma[i - 1] and c1 > sma[i]:
                state = False
        gated[i] = state
    return sma, gated


def simulate(variant, ds, P, gated, i0):
    """Run one variant. Returns dict with equity curve, trades, gate stats."""
    idx = {d: k for k, d in enumerate(ds)}
    holdings: dict[str, float] = {}   # symbol -> dollar value
    equity = START_EQUITY
    curve = []          # (date, equity)
    gated_days = []     # (date, gated_bool)
    flips = []          # (date, from, to)
    n_trades = 0        # position entries + exits
    prev_gate = None
    prev_holdings_set: set[str] = set()

    for i in range(i0, len(ds)):
        d = ds[i]
        prev = ds[i - 1]
        # 1) mark to market: apply overnight+intraday return prev close -> this close
        for a in list(holdings):
            pa = P.get(a)
            if not pa:
                continue  # CASH stays flat
            a0, a1 = pa.get(prev), pa.get(d)
            if a0 and a1:
                holdings[a] *= a1 / a0
        if holdings:
            equity = sum(holdings.values())
        curve.append((d, equity))
        g = gated[i]
        gated_days.append((d, g))

        # 2) gate state changes at this close
        if prev_gate is not None and g != prev_gate:
            flips.append((d, "OPEN" if g else "GATED", "GATED" if g else "OPEN"))  # (date, from, to)
        prev_gate = g

        # 3) momentum ranking at this close (production rule)
        cands = []
        for s in STOCKS:
            ps = P.get(s)
            if not ps:
                continue
            a, b = ps.get(ds[i - 21]), ps.get(ds[i - 252])
            if a is None or b is None or b == 0:
                continue
            cands.append((s, a / b - 1.0))
        cands.sort(key=lambda x: -x[1])
        stock_names = apply_dual_threshold(cands, set(holdings) - {SLEEVE, "CASH"})

        new_set = set(stock_names)
        n_trades += len(new_set - prev_holdings_set) + len(prev_holdings_set - new_set)
        prev_holdings_set = new_set

        # 4) target weights at this close
        if variant == "A":
            stock_pct = 1.0
        elif variant == "B":
            stock_pct = 0.5 if g else 1.0
        else:  # C
            stock_pct = 0.0 if g else 1.0

        holdings = {}
        if stock_names and stock_pct > 0:
            per = equity * stock_pct / len(stock_names)
            for s in stock_names:
                holdings[s] = per
        rest = equity - sum(holdings.values())
        if variant == "A":
            if rest > 1e-6:
                holdings["CASH"] = rest  # only if sleeve runs under-filled
        else:
            if rest > 1e-6:
                holdings[SLEEVE] = rest

    return {
        "curve": curve,
        "gated_days": gated_days,
        "flips": flips,
        "n_trades": n_trades,
    }


# --------------------------------------------------------------- metrics ----

def perf_metrics(curve, gated_days=None, flips=None, n_trades=0):
    dates = [c[0] for c in curve]
    vals = [c[1] for c in curve]
    rets = [vals[i] / vals[i - 1] - 1.0 for i in range(1, len(vals))]
    n = len(rets)
    years = n / 252.0
    total_ret = vals[-1] / vals[0] - 1.0
    cagr = (vals[-1] / vals[0]) ** (1.0 / years) - 1.0 if years > 0 else 0.0
    mean = sum(rets) / n if n else 0.0
    var = sum((r - mean) ** 2 for r in rets) / (n - 1) if n > 1 else 0.0
    vol = var ** 0.5 * (252 ** 0.5)
    sharpe = (mean / (var ** 0.5) * (252 ** 0.5)) if var > 0 else 0.0
    # max drawdown with dates
    peak = vals[0]
    peak_date = dates[0]
    max_dd = 0.0
    dd_peak_date = dd_trough_date = dates[0]
    for d, v in curve:
        if v > peak:
            peak, peak_date = v, d
        dd = v / peak - 1.0
        if dd < max_dd:
            max_dd, dd_peak_date, dd_trough_date = dd, peak_date, d
    calmar = cagr / abs(max_dd) if max_dd < 0 else 0.0
    worst = sorted(zip(rets, dates[1:]))[:5]
    out = {
        "start": dates[0], "end": dates[-1],
        "start_equity": round(vals[0], 2), "end_equity": round(vals[-1], 2),
        "total_return_pct": round(total_ret * 100, 2),
        "cagr_pct": round(cagr * 100, 2),
        "ann_vol_pct": round(vol * 100, 2),
        "sharpe_rf0": round(sharpe, 3),
        "max_drawdown_pct": round(max_dd * 100, 2),
        "max_dd_peak_date": dd_peak_date,
        "max_dd_trough_date": dd_trough_date,
        "calmar": round(calmar, 3),
        "total_position_trades": n_trades,
        "worst_5_days": [
            {"date": d, "return_pct": round(r * 100, 2)} for r, d in worst
        ],
    }
    if gated_days is not None:
        ng = sum(1 for _, g in gated_days if g)
        out["gate_flips"] = len(flips or [])
        out["pct_days_gated"] = round(ng / len(gated_days) * 100, 2)
        out["flip_log"] = [
            {"date": f[0], "new_state": f[2]} for f in (flips or [])
        ]
    return out


def episode_stats(curve, ep_start, ep_end):
    seg = [(d, v) for d, v in curve if ep_start <= d <= ep_end]
    if len(seg) < 2:
        return None
    # include the day before ep_start as base so the return spans the episode
    prior = [(d, v) for d, v in curve if d < ep_start]
    base = prior[-1] if prior else seg[0]
    ret = seg[-1][1] / base[1] - 1.0
    peak = base[1]
    max_dd = 0.0
    for _, v in [base] + seg:
        peak = max(peak, v)
        max_dd = min(max_dd, v / peak - 1.0)
    return {"return_pct": round(ret * 100, 2), "max_dd_pct": round(max_dd * 100, 2)}


EPISODES = [
    ("2018 full year", "2018-01-02", "2018-12-31"),
    ("2018 Q4 (Oct-Dec)", "2018-10-01", "2018-12-31"),
    ("COVID (Feb-Apr 2020)", "2020-02-01", "2020-04-30"),
    ("2022 full year", "2022-01-01", "2022-12-31"),
    ("2023-01 to 2024-12", "2023-01-01", "2024-12-31"),
    ("2025-01 to present", "2025-01-01", "9999-12-31"),
]


# ----------------------------------------------------------------- main ----

def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    P = load_all_bars()
    need = set(SYMBOLS) - set(P)
    if need:
        print(f"WARN missing symbols: {sorted(need)}")
    ds = sorted(set().union(*[set(P[s]) for s in P]))
    ds = [d for d in ds if d >= START_FETCH]
    print(f"calendar: {ds[0]} .. {ds[-1]} ({len(ds)} days)")

    sma, gated = build_spy_gate(ds, P["SPY"])
    i0 = next(k for k, d in enumerate(ds) if d >= SIM_START)
    # require 252d momentum warmup too
    i0 = max(i0, 252)
    print(f"sim starts {ds[i0]} (index {i0})")

    results = {"meta": {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "sim_start": ds[i0], "sim_end": ds[-1],
        "start_equity": START_EQUITY,
        "symbols_fetched": len(P),
        "data": "Alpaca daily bars, adjustment=all",
        "limitation": ("FGI/radar regime held constant at 100% baseline; "
                       "radar history only starts 2026-12-06 and cannot be "
                       "replayed. This isolates the MA gate's marginal effect "
                       "on the momentum sleeve."),
    }}

    sims = {}
    for v in ("A", "B", "C"):
        print(f"simulating variant {v}...")
        sims[v] = simulate(v, ds, P, gated, i0)

    for v in ("A", "B", "C"):
        s = sims[v]
        m = perf_metrics(
            s["curve"],
            gated_days=s["gated_days"] if v in ("B", "C") else None,
            flips=s["flips"] if v in ("B", "C") else None,
            n_trades=s["n_trades"],
        )
        results[f"variant_{v}"] = m

    # episodes
    eps = {}
    for name, a, b in EPISODES:
        eps[name] = {}
        for v in ("A", "B", "C"):
            eps[name][v] = episode_stats(sims[v]["curve"], a, b)
    results["episodes"] = eps

    # raw curves + flip log for the report
    dump = {"results": results,
            "curves": {v: sims[v]["curve"] for v in sims},
            "flips": {v: sims[v]["flips"] for v in ("B", "C")},
            "gated": {v: sims[v]["gated_days"] for v in ("B", "C")}}
    with open(os.path.join(OUT_DIR, "results.json"), "w") as f:
        json.dump(dump, f, indent=1)
    print(f"wrote {OUT_DIR}/results.json")
    print(json.dumps(results, indent=1)[:4000])


if __name__ == "__main__":
    main()
