from datetime import UTC, datetime, timedelta

import pytest

from peblar_bridge.smart_charging import SmartCharging
from peblar_bridge.store import Store

NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)


@pytest.fixture
def smart(tmp_path):
    return SmartCharging(Store(str(tmp_path / "db.sqlite3")), phase_count=3)


def profile(profile_id, purpose, stack_level, periods, unit="A", kind="Absolute", start=NOW, **extra):
    return {
        "charging_profile_id": profile_id,
        "stack_level": stack_level,
        "charging_profile_purpose": purpose,
        "charging_profile_kind": kind,
        "charging_schedule": {
            "charging_rate_unit": unit,
            "start_schedule": start.isoformat().replace("+00:00", "Z"),
            "charging_schedule_period": [{"start_period": s, "limit": limit} for s, limit in periods],
        },
        **extra,
    }


def test_no_profiles_means_no_limit(smart):
    assert smart.limit_at(NOW, None) is None


def test_highest_stack_level_wins(smart):
    smart.set_profile(1, profile(1, "TxDefaultProfile", 0, [(0, 16)]), None)
    smart.set_profile(1, profile(2, "TxDefaultProfile", 1, [(0, 8)]), None)
    assert smart.limit_at(NOW, None) == 8


def test_schedule_periods_follow_time(smart):
    smart.set_profile(1, profile(1, "TxDefaultProfile", 0, [(0, 16), (3600, 6)]), None)
    assert smart.limit_at(NOW + timedelta(minutes=30), None) == 16
    assert smart.limit_at(NOW + timedelta(hours=2), None) == 6


def test_charge_point_max_caps_tx_profile(smart):
    smart.set_profile(0, profile(1, "ChargePointMaxProfile", 0, [(0, 10)]), None)
    smart.set_profile(1, profile(2, "TxProfile", 0, [(0, 16)]), 42)
    assert smart.limit_at(NOW, NOW) == 10


def test_tx_profile_requires_transaction(smart):
    assert smart.set_profile(1, profile(1, "TxProfile", 0, [(0, 16)]), None) == "Rejected"


def test_tx_profile_removed_at_transaction_end(smart):
    smart.set_profile(1, profile(1, "TxProfile", 0, [(0, 6)]), 42)
    smart.end_transaction()
    assert smart.limit_at(NOW, NOW) is None


def test_watts_are_converted_to_amps(smart):
    smart.set_profile(1, profile(1, "TxDefaultProfile", 0, [(0, 11040)], unit="W"), None)
    assert smart.limit_at(NOW, None) == pytest.approx(16)


def test_daily_recurring_profile(smart):
    start = NOW - timedelta(days=3)
    smart.set_profile(
        1,
        profile(1, "TxDefaultProfile", 0, [(0, 6), (6 * 3600, 16)], kind="Recurring", start=start, recurrency_kind="Daily"),
        None,
    )
    assert smart.limit_at(NOW + timedelta(hours=1), None) == 6
    assert smart.limit_at(NOW + timedelta(hours=7), None) == 16


def test_profiles_survive_restart(tmp_path):
    store = Store(str(tmp_path / "db.sqlite3"))
    SmartCharging(store, 3).set_profile(1, profile(1, "TxDefaultProfile", 0, [(0, 10)]), None)
    assert SmartCharging(store, 3).limit_at(NOW, None) == 10


def test_composite_schedule_merges_equal_periods(smart):
    smart.set_profile(1, profile(1, "TxDefaultProfile", 0, [(0, 10), (600, 6)]), None)
    schedule = smart.composite_schedule(NOW, 1200, None, None, max_current_a=16)
    assert schedule["charging_schedule_period"] == [
        {"start_period": 0, "limit": 10},
        {"start_period": 600, "limit": 6},
    ]
