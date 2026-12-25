"""Shared band/scoring utilities for narrative and UI consistency.

This module is the single source of truth for how numeric scores map
to human-readable band labels (Stress / Caution / Neutral / Favorable).
Both Python generators and the frontend JavaScript consume the same thresholds.

To regenerate the JS-visible config file:
    python narrative_bands.py --export /var/www/hedge-fund-website/band_config.json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

# ------------------------------------------------------------------
# Thresholds — single source of truth
# ------------------------------------------------------------------
_STRESS_MAX = 30   # <  30 = Stress
_CAUTION_MAX = 50  # <  50 = Caution
_NEUTRAL_MAX = 70  # <  70 = Neutral
# >= 70 = Favorable

_LABELS = ["Stress", "Caution", "Neutral", "Favorable"]
_COLORS = [  # hex colours used by both Python and JS visualisations
    "#ef4444",   # Stress — red
    "#ffbe46",   # Caution — amber
    "#94a3b8",   # Neutral — slate
    "#22c55e",   # Favorable — green
]


def get_band_label(score: float | None) -> str:
    """Return the band label for a 0–100 score."""
    if score is None:
        return "Neutral"
    s = float(score)
    if s < _STRESS_MAX:
        return "Stress"
    if s < _CAUTION_MAX:
        return "Caution"
    if s < _NEUTRAL_MAX:
        return "Neutral"
    return "Favorable"


def get_band_colour(label: str) -> str:
    """Return the hex colour for a band label."""
    label = label.split()[0].capitalize()
    try:
        return _COLORS[_LABELS.index(label)]
    except ValueError:
        return "#94a3b8"


def band_config() -> dict:
    """Return the threshold configuration as a dict for JSON export."""
    return {
        "stress_max": _STRESS_MAX,
        "caution_max": _CAUTION_MAX,
        "neutral_max": _NEUTRAL_MAX,
        "favorable_min": _NEUTRAL_MAX,
        "labels": _LABELS,
        "colours": _COLORS,
        "prompt_reference": (
            f"< {_STRESS_MAX} = Stress, "
            f"< {_CAUTION_MAX} = Caution, "
            f"< {_NEUTRAL_MAX} = Neutral, "
            f">= {_NEUTRAL_MAX} = Favorable"
        ),
    }


def export_band_config(path: str | Path) -> None:
    """Write band_config.json to *path* (and a .js wrapper)."""
    p = Path(path)
    p.write_text(json.dumps(band_config(), indent=2), encoding="utf-8")
    # Optional JS module wrapper for projects that use ES modules
    js = p.with_suffix(".js")
    js.write_text(
        "export const BAND_CONFIG = "
        + json.dumps(band_config(), indent=2)
        + ";\n",
        encoding="utf-8",
    )


# ------------------------------------------------------------------
# CLI helper
# ------------------------------------------------------------------
if __name__ == "__main__":
    # python narrative_bands.py [--export] [path]
    dest = "/opt/stonk-ai/band_config.json"
    if "--export" in sys.argv:
        idx = sys.argv.index("--export")
        if idx + 1 < len(sys.argv):
            dest = sys.argv[idx + 1]
    elif len(sys.argv) > 1:
        dest = sys.argv[1]
    export_band_config(dest)
    print(f"[OK] Exported band config to {dest}")
