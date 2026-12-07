"""Unit tests for the dynamic position-count cap.

Validates the formula against the live portfolio state and a few
edge cases.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "/opt/stonk-ai")

from risk_engine import effective_max_positions
from strategy_config import (
    V3_MAX_POSITIONS,
    DYN_MAX_POSITIONS_BASE,
    DYN_MAX_POSITIONS_MIN_POSITION_SIZE,
    DYN_MAX_POSITIONS_STRONG_NOW_BONUS,
    DYN_MAX_POSITIONS_FLOOR,
)


def _load_live_state():
    portfolio_path = Path("/opt/stonk-ai/portfolio_data.json")
    tq_path = Path("/var/www/hedge-fund-website/trade_quality.json")
    portfolio = json.loads(portfolio_path.read_text())
    tq = json.loads(tq_path.read_text())
    return {
        "cash": portfolio.get("cash", 0.0),
        "positions": portfolio.get("positions", []),
        "portfolio_value": portfolio.get("portfolio_value", 0.0),
        "pf": tq.get("all", {}).get("profit_factor", 1.0),
    }


def test_live_state_returns_reasonable_cap():
    live = _load_live_state()
    # Conservative: assume all held positions are non-STRONG_NOW for the
    # live test; real tier distribution would only add slots.
    cap = effective_max_positions(
        cash=live["cash"],
        tier_counts={"STRONG_NOW": 0, "NOW": 0, "WATCH": 0, "MONITOR": len(live["positions"])},
        portfolio_pf=live["pf"],
        qqq_vs_50dma=0.0,  # neutral tape
        min_position_size=DYN_MAX_POSITIONS_MIN_POSITION_SIZE,
        base_max_positions=min(V3_MAX_POSITIONS, DYN_MAX_POSITIONS_BASE),
        strong_now_bonus=DYN_MAX_POSITIONS_STRONG_NOW_BONUS,
        absolute_floor=DYN_MAX_POSITIONS_FLOOR,
    )
    print(
        f"Live state: cash={live['cash']:.2f} positions={len(live['positions'])} "
        f"pv={live['portfolio_value']:.2f} pf={live['pf']} -> cap={cap}"
    )
    # Current 20 positions and $14.6k cash should yield a cap below 20,
    # forcing replacement-only behavior.
    assert cap < len(live["positions"]), (
        f"cap {cap} should be below current line count {len(live['positions'])} "
        f"given cash={live['cash']:.2f}"
    )
    assert cap >= DYN_MAX_POSITIONS_FLOOR


def test_cash_flush_healthy_tape():
    cap = effective_max_positions(
        cash=50000.0,
        tier_counts={"STRONG_NOW": 3},
        portfolio_pf=1.3,
        qqq_vs_50dma=0.05,
    )
    assert cap == 12 + 1  # base 12 + tier bonus 1 = 13


def test_low_cash_weak_tape():
    cap = effective_max_positions(
        cash=15000.0,
        tier_counts={"STRONG_NOW": 6},
        portfolio_pf=0.8,
        qqq_vs_50dma=-0.03,
    )
    # cash_implied = 5, bonus = min(6//3, 2) = 2 -> raw = min(12, 5) + 2 = 7
    # discount 1.0 - 0.25 - 0.15 = 0.6 -> 4.2 -> floor 10
    assert cap == 10


def test_absolute_floor():
    cap = effective_max_positions(
        cash=1000.0,
        tier_counts={},
        portfolio_pf=0.5,
        qqq_vs_50dma=-0.10,
    )
    assert cap == 10


def test_strong_now_bonus_capped():
    cap = effective_max_positions(
        cash=100000.0,
        tier_counts={"STRONG_NOW": 20},
        portfolio_pf=1.5,
        qqq_vs_50dma=0.10,
    )
    # base 12 + bonus capped at 2 -> 14
    assert cap == 14


if __name__ == "__main__":
    test_live_state_returns_reasonable_cap()
    test_cash_flush_healthy_tape()
    test_low_cash_weak_tape()
    test_absolute_floor()
    test_strong_now_bonus_capped()
    print("All dynamic position cap tests passed.")
