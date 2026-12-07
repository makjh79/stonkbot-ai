"""
Unit tests for 2026-08-14 permanent machinery fixes:
1. Configurable persistence gate knobs in strategy_config
2. Signal freshness policy knobs in strategy_config
3. Off-hours behavior knob in strategy_config

Run: cd /opt/stonk-ai && python3 tests/test_permanent_fixes_20260814.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import strategy_config


def test_strategy_config_validates():
    issues = strategy_config.validate()
    assert not issues, f"strategy_config validation failed: {issues}"


def test_new_config_knobs_present():
    assert strategy_config.ENTRY_PERSISTENCE_SCANS in (1, 2)
    assert strategy_config.SIGNAL_FRESHNESS_POLICY in ("strict", "fail_open_recent")
    assert strategy_config.OFF_HOURS_BEHAVIOR in ("maintain_only", "full_strategy")
    assert 0 < strategy_config.SIGNAL_FAIL_OPEN_SIZE_MULT <= 1
    assert strategy_config.SIGNAL_MAX_STALE_MINUTES < strategy_config.SIGNAL_FAIL_OPEN_MAX_STALE_MINUTES


def test_export_includes_new_keys():
    exported = strategy_config.export_for_website()
    entry = exported["entry_gate"]
    for key in ("persistence_scans", "signal_freshness_policy", "off_hours_behavior"):
        assert key in entry, f"missing {key} in export"


def test_persistence_scans_default():
    assert strategy_config.ENTRY_PERSISTENCE_SCANS == 1


def test_signal_freshness_default():
    assert strategy_config.SIGNAL_FRESHNESS_POLICY == "fail_open_recent"
    assert strategy_config.SIGNAL_FAIL_OPEN_SIZE_MULT == 0.5
    assert strategy_config.SIGNAL_FAIL_OPEN_EXTRA_HARD_CONF == 1


def test_off_hours_default():
    assert strategy_config.OFF_HOURS_BEHAVIOR == "maintain_only"


if __name__ == "__main__":
    import traceback
    failures = []
    for name, obj in list(globals().items()):
        if name.startswith("test_") and callable(obj):
            try:
                obj()
                print(f"PASS {name}")
            except Exception as e:
                print(f"FAIL {name}: {e}")
                failures.append((name, traceback.format_exc()))
    if failures:
        print(f"\n{len(failures)} test(s) failed")
        sys.exit(1)
    else:
        print("\nAll tests passed")
        sys.exit(0)
