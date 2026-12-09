#!/usr/bin/env python3
"""
regime_overlay_backtest.py - Portfolio-level validation of the regime engine.

Applies the replayed regime exposure targets (Risk-On 0.95 / Caution 0.65 /
Recovery 0.55 / Defensive 0.20) to SPY daily returns, 2018-2024, and compares
vs buy-and-hold. Signal at close of day t is applied to day t+1's return
(1-day execution lag, no lookahead). Cash earns 0%.
"""
import csv
import json
import math
from collections import defaultdict
from datetime import date
from pathlib import Path

ROWS = list(csv.DictReader(open("analysis/regime_replay_daily.csv")))
EPISODES = {
    "2018 Q4": ("2018-10-01", "2018-12-31"),
    "2020 COVID": ("2020-02-19", "2020-08-31"),
    "2022 bear": ("2022-01-03", "2022-12-30"),
    "2023-24": ("2023-01-03", "2024-12-31"),
}


def perf(equity, dates):
    n = len(equity)
    total = equity[-1] / equity[0] - 1
    years = (date.fromisoformat(dates[-1]) - date.fromisoformat(dates[0])).days / 365.25
    cagr = (equity[-1] / equity[0]) ** (1 / years) - 1
    peak, mdd, mdd_date = equity[0], 0.0, dates[0]
    rets = []
    for i in range(1, n):
        rets.append(equity[i] / equity[i - 1] - 1)
        if equity[i] > peak:
            peak = equity[i]
        dd = equity[i] / peak - 1
        if dd < mdd:
            mdd, mdd_date = dd, dates[i]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    vol = math.sqrt(var) * math.sqrt(252)
    sharpe = (mean * 252) / vol if vol > 0 else 0
    return {"total_pct": round(total * 100, 1), "cagr_pct": round(cagr * 100, 2),
            "max_dd_pct": round(mdd * 100, 1), "max_dd_date": mdd_date,
            "vol_pct": round(vol * 100, 1), "sharpe": round(sharpe, 2)}


def main():
    dates, spy, expo, regimes = [], [], [], []
    for r in ROWS:
        dates.append(r["date"])
        spy.append(float(r["spy_close"]))
        expo.append(float(r["exposure_A"]))
        regimes.append(r["regime_A"])

    bh = [1.0]
    strat = [1.0]
    # exposure decided at close of day t applies to day t+1 return
    for i in range(1, len(dates)):
        ret = spy[i] / spy[i - 1] - 1
        bh.append(bh[-1] * (1 + ret))
        strat.append(strat[-1] * (1 + expo[i - 1] * ret))

    print("=== FULL PERIOD 2018-2024 ===")
    print(f"Buy & Hold : {json.dumps(perf(bh, dates))}")
    print(f"Regime     : {json.dumps(perf(strat, dates))}")

    print("\n=== EPISODES (return / maxDD, B&H vs Regime) ===")
    ep_rows = {}
    for name, (a, b) in EPISODES.items():
        idx = [i for i, d in enumerate(dates) if a <= d <= b]
        if not idx:
            continue
        s, e = idx[0], idx[-1]
        def ep_perf(series):
            seg = series[s:e + 1]
            ret = seg[-1] / seg[0] - 1
            pk, mdd = seg[0], 0.0
            for v in seg:
                pk = max(pk, v)
                mdd = min(mdd, v / pk - 1)
            return round(ret * 100, 1), round(mdd * 100, 1)
        bh_r, bh_d = ep_perf(bh)
        st_r, st_d = ep_perf(strat)
        ep_rows[name] = {"bh_ret": bh_r, "bh_mdd": bh_d, "strat_ret": st_r, "strat_mdd": st_d}
        print(f"{name:11} B&H {bh_r:+6.1f}% / DD {bh_d:6.1f}%   Regime {st_r:+6.1f}% / DD {st_d:6.1f}%")

    # exposure usage
    expo_days = defaultdict(int)
    for g in regimes:
        expo_days[g] += 1
    print("\nDays per regime:", dict(expo_days))

    # Drawdown capture: worst 20 B&H days, how did strategy do
    daily = [(dates[i], spy[i] / spy[i - 1] - 1, expo[i - 1]) for i in range(1, len(dates))]
    worst = sorted(daily, key=lambda x: x[1])[:20]
    print("\nWorst 20 SPY days - B&H ret vs Regime ret (avg):")
    print(f"  B&H {100*sum(w[1] for w in worst)/20:+.2f}%  Regime {100*sum(w[2]*w[1] for w in worst)/20:+.2f}%")

    # chart
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    ds = [date.fromisoformat(d) for d in dates]
    fig, (ax1, ax2, ax3) = plt.subplots(3, 1, figsize=(16, 10), sharex=True,
                                        gridspec_kw={"height_ratios": [3, 1.6, 1.2]})
    ax1.plot(ds, bh, label="Buy & Hold", color="#888", lw=1.2)
    ax1.plot(ds, strat, label="Regime overlay", color="#2ecc71", lw=1.4)
    ax1.set_yscale("log"); ax1.grid(alpha=0.3); ax1.legend(loc="upper left")
    ax1.set_title("Regime exposure overlay vs Buy & Hold (2018-2024, 1-day execution lag, cash=0%)")
    def dd_series(eq):
        pk, out = eq[0], []
        for v in eq:
            pk = max(pk, v)
            out.append(100 * (v / pk - 1))
        return out
    ax2.fill_between(ds, dd_series(bh), color="#888", alpha=0.5, label="B&H DD")
    ax2.fill_between(ds, dd_series(strat), color="#2ecc71", alpha=0.6, label="Regime DD")
    ax2.set_ylabel("drawdown %"); ax2.grid(alpha=0.3); ax2.legend(loc="lower left", fontsize=8)
    ax3.step(ds, expo, color="#3498db", lw=1.0)
    ax3.set_ylabel("exposure"); ax3.set_ylim(0, 1.05); ax3.grid(alpha=0.3)
    ax3.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    fig.tight_layout()
    fig.savefig("analysis/regime_overlay_backtest.png", dpi=110)
    print("\nChart -> analysis/regime_overlay_backtest.png")

    Path("analysis/regime_overlay_backtest.json").write_text(json.dumps({
        "full": {"buy_hold": perf(bh, dates), "regime": perf(strat, dates)},
        "episodes": ep_rows,
    }, indent=2))


if __name__ == "__main__":
    main()
