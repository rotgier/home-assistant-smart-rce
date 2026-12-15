"""Evening all-out — sell the battery in the dearest T2 pair instead of the ladder.

User's decision 14.12.2026 (ADR-028 pt 4a): when the evening pays far above
the T2 purchase price, the battery sells at full power in the dearest adjacent
pair of T2 hours and the house buys the rest of T2 from the grid; the battery
stands still in the T2 hours before the pair. Chosen at a 3 zl advantage.
"""

from datetime import date, datetime, time

from custom_components.smart_rce.domain.battery_schedule import (
    BatterySchedule,
    SetSlotTargetSocCommand,
    SlotBehavior,
    SlotKind,
)
from custom_components.smart_rce.domain.dod_policy import DodPolicy, Phase
from custom_components.smart_rce.domain.evening_all_out import (
    EveningAllOutChoice,
    EveningAllOutInputs,
    EveningHour,
)
from custom_components.smart_rce.domain.evening_plan import EveningPlan
from custom_components.smart_rce.domain.input_state import InputState
from custom_components.smart_rce.domain.rce import TIMEZONE, RceDayPrices
import pytest

DAY = date(2026, 12, 14)  # Monday, winter T2 16-21
T2 = range(16, 21)
LADDER = [(16, 75.0), (17, 61.0), (18, 47.0), (19, 33.0), (20, 10.0)]
# G13 from 05.2026, gross.
_EN = {"T2": 0.783 * 1.23, "T3": 0.426 * 1.23}
_DI = {"T2": 0.4333 * 1.23, "T3": 0.0827 * 1.23}
RESIDUAL = _EN["T3"] + _DI["T3"]
# 14.12.2026, net PLN/MWh.
DEC_14 = (
    740, 745, 709, 697, 669, 633, 1048, 1268, 1392, 1379, 1262, 1239,
    1460, 2138, 2334, 2285, 3123, 3039, 2982, 2937, 2905, 1168, 976, 844,
)  # fmt: skip


def _hours(net: tuple[float, ...], house: float = 1.8) -> tuple[EveningHour, ...]:
    def zone(h: int) -> str:
        return "T2" if h in T2 else "T3"

    return tuple(
        EveningHour(
            deficit_kwh=house if h in T2 else 0.7,
            rce_gross=net[h] * 1.23 / 1000,
            buy_energy=_EN[zone(h)],
            buy_distribution=_DI[zone(h)],
        )
        for h in range(24)
    )


def _decide(net=DEC_14, *, soc=100.0, pairs=(16, 17, 18, 19), singles=(), house=1.8):
    return EveningAllOutChoice.decide(
        DAY,
        _hours(net, house),
        soc=soc,
        t2_hours=T2,
        rungs=LADDER,
        sale_windows=[(h,) for h in singles] + [(h, h + 1) for h in pairs],
        residual_value=RESIDUAL,
    )


class TestChoice:
    def test_dear_evening_goes_all_out_in_the_dearest_pair(self):
        choice = _decide()
        assert choice.chosen
        assert choice.sale_hours == (16, 17)
        # The backtest on 14.12 prices: about +11 zl over the ladder.
        assert choice.gain_zl == pytest.approx(11.3, abs=1.0)

    def test_cheap_evening_keeps_the_ladder(self):
        """Below ~1200 net the battery is worth more feeding the house at T2."""
        net = list(DEC_14)
        for h in T2:
            net[h] = 1100
        choice = _decide(tuple(net))
        assert not choice.chosen
        assert choice.sale_hours == ()

    def test_a_later_peak_moves_the_pair(self):
        net = list(DEC_14)
        net[16], net[17], net[18], net[19], net[20] = 1500, 1500, 1600, 3500, 3400
        choice = _decide(tuple(net))
        assert choice.sale_hours == (19, 20)
        # Held until 19:00: nothing given before the pair, then all of it.
        assert choice.all_out is not None
        assert choice.all_out.left_kwh == 0

    def test_a_half_charged_battery_gains_less(self):
        full, half = _decide(soc=100.0), _decide(soc=50.0)
        assert half.gain_zl is not None
        assert full.gain_zl is not None
        assert half.gain_zl < full.gain_zl

    def test_the_bars_are_two_zl_for_one_hour_and_three_for_the_pair(self):
        assert EveningAllOutChoice.MIN_GAIN_ZL == {1: 2.0, 2: 3.0}

    def test_when_both_clear_the_pair_wins(self):
        net = list(DEC_14)
        net[16], net[17], net[18], net[19], net[20] = 900, 4500, 900, 900, 900
        choice = _decide(tuple(net), pairs=(17,), singles=(17,))
        assert choice.chosen
        assert choice.sale_hours == (17, 18)

    def test_one_hour_goes_alone_when_the_pair_misses_its_bar(self):
        # The only pair drags in a cheap 16:00; 17:00 alone clears 2 zl.
        net = list(DEC_14)
        net[16], net[17], net[18], net[19], net[20] = 100, 1800, 900, 900, 900
        choice = _decide(tuple(net), pairs=(16,), singles=(17,))
        assert choice.chosen
        assert choice.sale_hours == (17,)
        assert choice.min_gain_zl == 2.0

    def test_no_allowed_pair_keeps_the_ladder(self):
        choice = _decide(pairs=())
        assert not choice.chosen
        assert choice.all_out is None
        assert "żadne dwie godziny" in choice.describe()

    def test_describe_shows_deposit_and_cash_apart(self):
        text = _decide().describe()
        assert "depozyt" in text
        assert "gotówka" in text
        assert "16–18: TAK" in text


def _prices(net: tuple[float, ...]) -> RceDayPrices:
    return RceDayPrices(published_at=None, day=DAY, hour_price=tuple(net))


def _inputs(soc: float = 100.0) -> EveningAllOutInputs:
    return EveningAllOutInputs(hours=_hours(DEC_14), soc=soc, residual_value=RESIDUAL)


class TestPlan:
    def test_all_out_replaces_the_ladder_with_one_window(self):
        plan = EveningPlan.for_day(
            DAY, _prices(DEC_14), is_workday=True, all_out_inputs=_inputs()
        )
        assert plan.all_out_start == 16
        (window,) = plan.windows
        assert window.hours == (16, 17)
        assert window.target_soc == 10.0
        assert window.behavior is SlotBehavior.IMMEDIATE
        assert plan.reason.startswith("all out")

    def test_without_inputs_the_ladder_stands(self):
        plan = EveningPlan.for_day(DAY, _prices(DEC_14), is_workday=True)
        assert plan.all_out is None
        assert len(plan.windows) == 5

    def test_a_dearer_morning_vetoes_the_pair(self):
        morning = RceDayPrices(
            published_at=None, day=date(2026, 12, 15), hour_price=(4000.0,) * 24
        )
        plan = EveningPlan.for_day(
            DAY,
            _prices(DEC_14),
            is_workday=True,
            tomorrow=morning,
            all_out_inputs=_inputs(),
        )
        assert plan.all_out_start is None
        assert plan.windows == ()

    def test_slot_commands_put_the_pair_into_early_and_switch_the_rest_off(self):
        plan = EveningPlan.for_day(
            DAY, _prices(DEC_14), is_workday=True, all_out_inputs=_inputs()
        )
        schedule = BatterySchedule()
        for cmd in plan.slot_commands():
            schedule.apply_slot_command(cmd)
        early = schedule.today_entry_for(SlotKind.DISCHARGE_EVENING_EARLY)
        assert early.enabled
        assert (early.start, early.end) == (time(16), time(18))
        for kind in (
            SlotKind.DISCHARGE_EVENING_XXEARLY,
            SlotKind.DISCHARGE_EVENING_XEARLY,
            SlotKind.DISCHARGE_EVENING_MID,
            SlotKind.DISCHARGE_EVENING_LATE,
        ):
            assert not schedule.today_entry_for(kind).enabled


def _pair_schedule(start: int) -> BatterySchedule:
    net = list(DEC_14)
    if start != 16:
        net[16], net[17], net[18], net[19], net[20] = 1500, 1500, 1600, 3500, 3400
    hours = _hours(tuple(net))
    plan = EveningPlan.for_day(
        DAY,
        _prices(tuple(net)),
        is_workday=True,
        all_out_inputs=EveningAllOutInputs(
            hours=hours, soc=100.0, residual_value=RESIDUAL
        ),
    )
    assert plan.all_out_start == start
    schedule = BatterySchedule()
    for cmd in plan.slot_commands():
        schedule.apply_slot_command(cmd)
    schedule.stamp_evening(DAY)
    schedule.set_evening_all_out(DAY, plan.all_out_start)
    return schedule


class TestScheduleMark:
    def test_the_pair_start_reads_back_while_the_slot_holds_it(self):
        schedule = _pair_schedule(19)
        assert schedule.evening_all_out_start_on(DAY) == 19
        assert schedule.evening_all_out_start_on(date(2026, 12, 15)) is None

    def test_a_hand_edit_of_an_evening_slot_drops_the_mark(self):
        schedule = _pair_schedule(19)
        schedule.apply_manual_slot_command(
            SetSlotTargetSocCommand(
                scope="today", kind=SlotKind.DISCHARGE_EVENING_EARLY, value=30.0
            ),
            today=DAY,
        )
        assert schedule.evening_all_out_start_on(DAY) is None

    def test_the_mark_survives_a_restart(self):
        schedule = _pair_schedule(19)
        restored = BatterySchedule.from_dict(schedule.to_dict())
        assert restored.evening_all_out_start_on(DAY) == 19


def _at(h: int, m: int = 0) -> InputState:
    return InputState(
        now=datetime(2026, 12, 14, h, m, tzinfo=TIMEZONE),
        is_workday=True,
        is_workday_tomorrow=True,
        dod_override=-1.0,
        exported_energy_hourly=0.0,
        consumption_minus_pv_5_minutes=None,
    )


class TestDodHold:
    def test_t2_hours_before_the_pair_hold_the_battery(self):
        policy = DodPolicy()
        policy.update(_at(16, 30), sale_planned=False, evening_sale_start=19)
        assert (policy.current_phase, policy.target_dod) == (
            Phase.HOLD_FOR_EVENING_SALE,
            0,
        )

    def test_from_the_pair_on_the_house_draws_the_battery(self):
        policy = DodPolicy()
        policy.update(_at(19, 10), sale_planned=False, evening_sale_start=19)
        assert (policy.current_phase, policy.target_dod) == (
            Phase.EVENING_DISCHARGE,
            90,
        )

    def test_a_running_slot_outranks_the_hold(self):
        policy = DodPolicy()
        policy.update(
            _at(17),
            ems_interventions_blocked=True,
            sale_planned=False,
            evening_sale_start=19,
        )
        assert policy.current_phase is Phase.INTERVENTIONS_BLOCKED

    def test_the_new_phase_survives_a_restart(self):
        policy = DodPolicy()
        policy.update(_at(16, 30), sale_planned=False, evening_sale_start=19)
        restored = DodPolicy.from_dict(policy.to_dict())
        assert restored.current_phase is Phase.HOLD_FOR_EVENING_SALE


async def test_adopting_an_all_out_plan_marks_the_pair_and_a_ladder_clears_it():
    from tests.unit.test_evening_plan_adoption import _service  # noqa: PLC0415

    schedule = BatterySchedule()
    service = _service(schedule)
    now = datetime(2026, 12, 14, 14, 30, tzinfo=TIMEZONE)
    all_out = EveningPlan.for_day(
        DAY, _prices(DEC_14), is_workday=True, all_out_inputs=_inputs()
    )
    await service.adopt_evening_plan(all_out, now)
    assert schedule.evening_all_out_start_on(DAY) == 16

    ladder = EveningPlan.for_day(DAY, _prices(DEC_14), is_workday=True)
    await service.adopt_evening_plan(ladder, now)
    assert schedule.evening_all_out_start_on(DAY) is None


class TestLatchedEvening:
    def test_a_latched_pair_stays_whatever_the_battery_now_says(self):
        plan = EveningPlan.for_day(
            DAY, _prices(DEC_14), is_workday=True, latched_all_out=(16, 17)
        )
        assert plan.all_out_start == 16
        (window,) = plan.windows
        assert window.hours == (16, 17)
        assert plan.all_out is None  # not valued again

    def test_a_latched_pair_wins_over_fresh_inputs(self):
        plan = EveningPlan.for_day(
            DAY,
            _prices(DEC_14),
            is_workday=True,
            all_out_inputs=_inputs(soc=20.0),
            latched_all_out=(16, 17),
        )
        assert plan.all_out_start == 16


class _FakeProfile:
    def __init__(self, per_hour: float = 1.0) -> None:
        self._per_hour = per_hour

    def deficit(self, start: float, end: float) -> float:
        return self._per_hour * max(0.0, end - start) / 60


def _service(
    *,
    now: datetime,
    soc: float,
    pace: float | None = None,
    sale=None,
    charge_enabled: bool = True,
):
    from types import SimpleNamespace  # noqa: PLC0415

    from custom_components.smart_rce.application.evening_all_out_service import (  # noqa: PLC0415
        EveningAllOutService,
    )

    charge = SimpleNamespace(
        start=time(13), end=time(16), target_soc=100.0, enabled=charge_enabled
    )
    schedule = SimpleNamespace(
        slot=lambda scope, kind: charge, t3_peak_for=lambda day: sale
    )
    ems = SimpleNamespace(
        battery_schedule_service=schedule,
        last_input_state=SimpleNamespace(battery_soc=soc),
        pace_charge_kwh_per_h=pace,
    )
    return EveningAllOutService(ems, SimpleNamespace(), lambda: now)


def _project(service, now: datetime, soc: float, *, tomorrow: bool = False) -> float:
    return service._soc_at_t2(DAY, _FakeProfile(), soc, now, tomorrow=tomorrow)


def _sale(sell_hour: int, target: int = 10, *, cut: bool = False):
    from types import SimpleNamespace  # noqa: PLC0415

    return SimpleNamespace(sell_hour=sell_hour, target=target, cut=cut)


class TestProjection:
    def test_full_pace_fills_the_battery_by_t2(self):
        now = datetime(2026, 12, 14, 14, 0, tzinfo=TIMEZONE)
        assert _project(_service(now=now, soc=10.0), now, 10.0) == 100.0

    def test_a_cold_battery_does_not_reach_full(self):
        """7 A (~1.97 kWh/h) from 14:00 to 16:00 adds ~4 kWh: about half way up."""
        now = datetime(2026, 12, 14, 14, 0, tzinfo=TIMEZONE)
        soc = _project(_service(now=now, soc=10.0, pace=1.97), now, 10.0)
        assert 40.0 < soc < 55.0

    def test_tomorrow_starts_the_afternoon_from_the_floor(self):
        now = datetime(2026, 12, 13, 21, 5, tzinfo=TIMEZONE)
        service = _service(now=now, soc=80.0, pace=1.97)
        soc = _project(service, now, 80.0, tomorrow=True)
        assert 55.0 < soc < 75.0  # three hours at 7 A from 10%

    def test_a_t3_sale_still_ahead_restarts_the_charge_after_it(self):
        now = datetime(2026, 12, 14, 12, 0, tzinfo=TIMEZONE)
        service = _service(now=now, soc=90.0, pace=1.97, sale=_sale(14))
        soc = _project(service, now, 90.0)
        assert 10.0 < soc < 35.0  # one hour at 7 A after the 14:00 sale

    def test_a_cut_sale_does_not_count(self):
        now = datetime(2026, 12, 14, 12, 0, tzinfo=TIMEZONE)
        service = _service(now=now, soc=90.0, sale=_sale(13, cut=True))
        assert _project(service, now, 90.0) == 100.0

    def test_after_t2_began_the_reading_stands(self):
        now = datetime(2026, 12, 14, 16, 30, tzinfo=TIMEZONE)
        assert _project(_service(now=now, soc=42.0), now, 42.0) == 42.0

    def test_without_the_afternoon_charge_the_level_stays(self):
        now = datetime(2026, 12, 14, 14, 0, tzinfo=TIMEZONE)
        service = _service(now=now, soc=60.0, charge_enabled=False)
        assert _project(service, now, 60.0) == 60.0
