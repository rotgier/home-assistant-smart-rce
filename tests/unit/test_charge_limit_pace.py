"""Charge pace under the BMS charge current limit (a cold battery gets 7 A)."""

from datetime import date, datetime, time, timedelta, timezone

from custom_components.smart_rce.domain.battery_schedule import (
    BatteryScheduleEntry,
    SlotKind,
)
from custom_components.smart_rce.domain.battery_schedule.direction import (
    Direction,
    pace_charge_limit,
)
import pytest

TZ = timezone.utc
DAY = date(2026, 11, 30)  # Monday


def _at(h: int, m: int = 0) -> datetime:
    return datetime(DAY.year, DAY.month, DAY.day, h, m, tzinfo=TZ)


class TestRateZonesAt:
    @pytest.mark.parametrize("limit", [None, 0.0, 1.5, 18.0, 18.5])
    def test_full_unknown_or_implausible_limit_keeps_the_measured_zones(self, limit):
        assert Direction.CHARGE.rate_zones_at(limit) is Direction.CHARGE.rate_zones

    def test_discharge_ignores_the_charge_limit(self):
        assert Direction.DISCHARGE.rate_zones_at(7.0) is Direction.DISCHARGE.rate_zones

    def test_7a_below_the_plateau_matches_29_11(self):
        # 29.11.2026 at 7 A: 10->50% in 148 min.
        minutes = Direction.CHARGE.seconds_for_soc_traversal(10.0, 50.0, 7.0) / 60
        assert minutes == pytest.approx(150.0)
        assert minutes > 2.9 * (
            Direction.CHARGE.seconds_for_soc_traversal(10.0, 50.0) / 60
        )

    def test_7a_leaves_the_top_to_the_bms_taper(self):
        full = Direction.CHARGE.seconds_for_soc_traversal(89.0, 100.0)
        assert Direction.CHARGE.seconds_for_soc_traversal(89.0, 100.0, 7.0) == full

    def test_a_lower_limit_is_slower(self):
        at_12 = Direction.CHARGE.seconds_for_soc_traversal(20.0, 80.0, 12.0)
        at_7 = Direction.CHARGE.seconds_for_soc_traversal(20.0, 80.0, 7.0)
        full = Direction.CHARGE.seconds_for_soc_traversal(20.0, 80.0)
        assert full < at_12 < at_7


class TestPaceChargeLimit:
    def test_below_the_plateau_the_reading_paces(self):
        assert pace_charge_limit(7.0, 30.0) == 7.0

    @pytest.mark.parametrize("soc", [89.0, 95.0, 100.0])
    def test_near_full_the_reading_is_the_bms_taper(self, soc):
        # 25.11.2026: full by PV at noon, 7 -> 2 -> 0 A, back to 18 A only
        # after the 14:00 sale — the T3 plan at 13:00 must not pace by it.
        assert pace_charge_limit(2.0, soc) is None

    def test_no_reading_or_no_soc(self):
        assert pace_charge_limit(None, 30.0) is None
        assert pace_charge_limit(7.0, None) is None


class TestNightChargeAt7A:
    def _night(self, target: float) -> BatteryScheduleEntry:
        return BatteryScheduleEntry(
            kind=SlotKind.CHARGE_MORNING_AUTO,
            enabled=True,
            start=time(1, 0),
            end=time(7, 0),
            target_soc=target,
        )

    def test_the_window_opens_at_01(self):
        night = BatteryScheduleEntry.default_for(SlotKind.CHARGE_MORNING_AUTO)
        assert (night.start, night.end) == (time(1, 0), time(7, 0))

    def test_delayed_start_moves_earlier_under_7a(self):
        night = self._night(100.0)
        lead = SlotKind.CHARGE_MORNING_AUTO.profile.delayed_lead_sec
        full = night.time_to_complete_at(10.0)
        cold = night.time_to_complete_at(10.0, 7.0)
        start_full = _at(7) - timedelta(seconds=full + lead)
        start_cold = _at(7) - timedelta(seconds=cold + lead)
        # 10->100%: 18 A ~2h14m (04:42, inside the old 04-07 window); 7 A
        # ~5h32m (01:24) — only the 01:00 window holds it.
        assert _at(4, 30) < start_full < _at(4, 50)
        assert _at(1, 0) < start_cold < _at(1, 40)
        assert night.should_apply_now(start_cold + timedelta(minutes=1), 10.0, 7.0)
        assert not night.should_apply_now(start_cold + timedelta(minutes=1), 10.0)
