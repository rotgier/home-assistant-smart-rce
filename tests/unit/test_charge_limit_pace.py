"""Charge pace under the BMS charge current limit (a cold battery gets 7 A)."""

from datetime import date, datetime, time, timedelta, timezone

from custom_components.smart_rce.domain.battery_schedule import (
    BatteryScheduleEntry,
    SlotKind,
)
from custom_components.smart_rce.domain.battery_schedule.direction import (
    Direction,
    limited_charge_kwh_per_h,
    pace_charge_limit,
)
from custom_components.smart_rce.domain.charge_curve import kwh_to_full
from custom_components.smart_rce.domain.charge_start_shift import (
    Candidate,
    find_candidate,
)
from custom_components.smart_rce.domain.day_off_charge import (
    DayOffChargeDecision,
    DayOffHour,
)
from custom_components.smart_rce.domain.pv_surplus import (
    SurplusProfile,
    slots_from_hourly,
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
        # 29.11.2026 at 7 A, the battery steady at -2.08 kW: 17->50% in 114 min.
        minutes = Direction.CHARGE.seconds_for_soc_traversal(17.0, 50.0, 7.0) / 60
        assert minutes == pytest.approx(115.5)
        assert minutes > 2.75 * (
            Direction.CHARGE.seconds_for_soc_traversal(17.0, 50.0) / 60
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
        # ~5h12m (01:44) — only the 01:00 window holds it.
        assert _at(4, 30) < start_full < _at(4, 50)
        assert _at(1, 30) < start_cold < _at(2, 0)
        assert night.should_apply_now(start_cold + timedelta(minutes=1), 10.0, 7.0)
        assert not night.should_apply_now(start_cold + timedelta(minutes=1), 10.0)


class TestLimitedChargeKwhPerH:
    def test_7a_takes_about_2_kwh_per_hour(self):
        assert limited_charge_kwh_per_h(7.0) == pytest.approx(1.971, abs=0.001)

    @pytest.mark.parametrize("limit", [None, 1.0, 18.0])
    def test_no_cap_without_a_slowing_limit(self, limit):
        assert limited_charge_kwh_per_h(limit) is None


class TestPvChargeStartUnderTheLimit:
    """C (user's decision 29.11.2026): the PV start comes earlier at 7 A."""

    # Cheapest around noon, so S0 sits at 12:00.
    PRICES = [
        500, 500, 500, 500, 500, 500, 450, 420, 400, 380, 300, 200,
        100, 100, 200, 400, 600, 700, 700, 650, 600, 550, 500, 500,
    ]  # fmt: skip

    def _profile(self) -> SurplusProfile:
        # Strong midday sun, 6 kWh/h of PV 09-15 (flat 0.9 kWh/h house).
        pv = dict.fromkeys(range(9, 15), 6.0)
        return SurplusProfile.build(DAY, slots_from_hourly(pv), None)

    def test_takeable_caps_each_slot(self):
        profile = self._profile()
        assert profile.takeable(12 * 60, 14 * 60, None) == profile.total(
            12 * 60, 14 * 60
        )
        assert profile.takeable(12 * 60, 14 * 60, 1.84) == pytest.approx(2 * 1.84)

    def test_a_cold_battery_opens_earlier(self):
        profile = self._profile()
        need = kwh_to_full(60.0)  # ~4.6 kWh
        full = find_candidate(profile, self.PRICES, 7 * 60, need, 12 * 60)
        cold = find_candidate(
            profile, self.PRICES, 7 * 60, need, 12 * 60, charge_limit_a=7.0
        )
        assert full == Candidate(12 * 60, True)
        assert cold.start < full.start


class TestDayOffUnderTheLimit:
    def _hours(self) -> list[DayOffHour]:
        # Flat RCE (0.5 zl), 5 kWh/h of surplus 09-15, evening sale dearer.
        return [
            DayOffHour(
                (5.5 if 9 <= h < 15 else 0.5),
                0.5,
                (5.0 if 9 <= h < 15 else 0.0),
                (0.9 if 16 <= h < 18 else 0.5),
                0.43,
                0.10,
            )
            for h in range(24)
        ]

    def test_a_later_start_stores_less_at_7a(self):
        hours = self._hours()

        def charged(cap: float | None, key: str) -> float:
            decision = DayOffChargeDecision.decide(
                DAY,
                hours,
                soc=10.0,
                s0_hour=10,
                t2_hour=16,
                discharge_hours=(16, 17),
                charge_kwh_per_h=cap,
            )
            return decision.variant(key).charged_kwh

        assert charged(None, "from_13") == pytest.approx(kwh_to_full(10.0), abs=0.1)
        # Sun in 13 and 14 only: two capped hours.
        assert charged(1.84, "from_13") == pytest.approx(2 * 1.84, abs=0.01)


class TestNightChargeLimit:
    """User's decision 01.12.2026: the night charge's limit, for the day."""

    def _schedule(self):
        from custom_components.smart_rce.domain.battery_schedule import (  # noqa: PLC0415
            BatterySchedule,
        )

        today = BatteryScheduleEntry.defaults_for_all_kinds()
        today[SlotKind.CHARGE_MORNING_AUTO] = BatteryScheduleEntry(
            kind=SlotKind.CHARGE_MORNING_AUTO,
            enabled=True,
            start=time(1, 0),
            end=time(7, 0),
            target_soc=100.0,
        )
        return BatterySchedule(today=today)

    def test_keeps_the_lowest_credible_reading_of_the_night_charge(self):
        sch = self._schedule()
        sch.compute_operation(_at(5, 0), 10.0, is_workday=True, charge_limit_a=18.0)
        assert sch.currently_engaging is SlotKind.CHARGE_MORNING_AUTO
        sch.compute_operation(_at(5, 1), 11.0, is_workday=True, charge_limit_a=0.0)
        sch.compute_operation(_at(5, 2), 12.0, is_workday=True, charge_limit_a=7.0)
        sch.compute_operation(_at(5, 3), 13.0, is_workday=True, charge_limit_a=18.0)
        assert sch.night_charge_limit_for(DAY) == 7.0
        assert sch.night_charge_limit_for(date(2026, 12, 1)) is None
        restored = sch.from_dict(sch.to_dict())
        assert restored.night_charge_limit_for(DAY) == 7.0

    def test_nothing_outside_the_night_charge(self):
        sch = self._schedule()
        sch.compute_operation(_at(9, 0), 50.0, is_workday=True, charge_limit_a=7.0)
        assert sch.night_charge_limit_for(DAY) is None
