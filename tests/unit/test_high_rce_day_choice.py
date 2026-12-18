"""HighRceDayChoice — a high-RCE workday kept full, run as a normal one (08.11.2026) or sold in the morning (14.12.2026)."""

from __future__ import annotations

import dataclasses
from datetime import UTC, date, datetime

from custom_components.smart_rce.domain.battery_schedule import (
    BatterySchedule,
    BatteryScheduleEntry,
    MorningChargeFloor,
    ReserveWindow,
    SlotKind,
    T1SocReserve,
)
from custom_components.smart_rce.domain.high_rce_day_choice import (
    MIN_ADVANTAGE_ZL,
    HighRceDayChoice,
    HighRceDayHour,
    HighRceDayVariant,
)
import pytest

DAY = date(2026, 11, 9)
# RCE 09.11.2026 (net PLN/MWh) and the Live Soft / p60 forecast of 08.11 22:40.
RCE = (
    937.78, 900.62, 881.06, 871.15, 887.81, 1115.19, 1896.55, 1914.99,
    1862.33, 1281.86, 827.07, 685.38, 856.83, 1269.76, 2155.14, 3059.79,
    2989.97, 2795.39, 2433.13, 2382.82, 1945.37, 1539.9, 1286.7, 963.76,
)  # fmt: skip
PV = {7: 0.775, 8: 2.564, 9: 3.679, 10: 4.532, 11: 4.883, 12: 4.832, 13: 3.909,
      14: 2.574, 15: 0.744}  # fmt: skip
CONS = {4: 0.321, 5: 0.465, 6: 0.543, 7: 0.759, 8: 0.696, 9: 1.168, 10: 1.094,
        11: 0.751, 12: 0.855, 13: 1.679, 14: 0.843, 15: 0.845}  # fmt: skip
# G13 2026 gross (zl/kWh): energy + distribution, T1 07-13, T3 otherwise.
T1, T3 = (0.83, 0.33), (0.45, 0.18)
# A T3 sale worth more than any morning: keeps FULL_SALE out of the FULL /
# NORMAL tests written before it (08.11.2026).
NO_FULL_SALE = 1000.0


def _hours(pv_factor: float = 1.0) -> list[HighRceDayHour]:
    out = []
    for h in range(24):
        pv, cons = PV.get(h, 0.0) * pv_factor, CONS.get(h, 0.5)
        energy, distribution = T1 if 7 <= h < 13 else T3
        out.append(
            HighRceDayHour(
                surplus_kwh=max(0.0, pv - cons),
                deficit_kwh=max(0.0, cons - pv),
                rce_gross=RCE[h] * 1.23 / 1000,
                buy_energy=energy,
                buy_distribution=distribution,
            )
        )
    return out


def _choice(
    soc: float,
    *,
    pv_factor: float = 1.0,
    sale=(7, 8, 9),
    t3_gain: float = NO_FULL_SALE,
) -> HighRceDayChoice:
    return HighRceDayChoice.decide(
        DAY,
        _hours(pv_factor),
        soc=soc,
        night_start_hour=4,
        night_end_hour=7,
        reserve=37,
        s0_hour=10,
        t2_hour=16,
        sale_hours=sale,
        sale_target=37 if sale else None,
        t3_gain_zl=t3_gain,
    )


class TestFullSale:
    def test_a_dear_morning_sells_the_full_battery_in_its_dearest_pair(self):
        # 09.11.2026: 07:00 2333, 08:00 2355 gross — the pair 07-09.
        choice = _choice(22.0, t3_gain=0.0)
        assert choice.chosen is HighRceDayVariant.FULL_SALE
        assert choice.sale_hours in {(7,), (7, 8)}
        assert choice.full_sale is not None
        assert choice.full_sale.night_target == 100
        assert choice.full_sale.wear_zl < 0
        assert choice.full_sale_advantage_zl is not None
        assert choice.full_sale_min_advantage_zl is not None
        assert choice.full_sale_advantage_zl >= choice.full_sale_min_advantage_zl

    def test_the_t3_sale_given_up_counts_against_it(self):
        bare = _choice(22.0, t3_gain=0.0)
        assert bare.full_sale_advantage_zl is not None
        with_t3 = _choice(22.0, t3_gain=bare.full_sale_advantage_zl)
        assert with_t3.chosen is not HighRceDayVariant.FULL_SALE
        assert with_t3.sale_hours == ()

    def test_the_describe_line_names_the_hours_and_the_cash(self):
        text = _choice(22.0, t3_gain=0.0).describe()
        assert "sprzedaż 07–" in text
        assert "gotówka" in text

    def test_one_hour_and_the_pair_face_their_own_bars(self):
        from custom_components.smart_rce.domain.high_rce_day_choice import (  # noqa: PLC0415
            FULL_SALE_MIN_ADVANTAGE_ZL,
        )

        assert FULL_SALE_MIN_ADVANTAGE_ZL == {1: 2.3, 2: 5.0}

    def test_each_variant_keeps_the_t3_sale_its_1300_level_allows(self):
        # A one-hour sale leaves charge for T3; the empty pair none.
        seen: list[float] = []

        def gain(soc: float) -> float:
            seen.append(soc)
            return 0.1 * max(0.0, soc - 30)

        choice = HighRceDayChoice.decide(
            DAY,
            _hours(),
            soc=22.0,
            night_start_hour=4,
            night_end_hour=7,
            reserve=37,
            s0_hour=10,
            t2_hour=16,
            t3_gain_at=gain,
        )
        assert len(seen) == 3  # FULL, one hour, the pair
        assert choice.full.soc_at_t3 > 30
        assert choice.t3_gain_zl == pytest.approx(
            0.1 * (choice.full.soc_at_t3 - 30), abs=0.01
        )


class TestDecide:
    def test_a_full_battery_sells_in_the_dear_morning(self):
        # 09.11.2026: 07:00 at 2355 gross, the sun refills 10-12 at ~970.
        choice = _choice(99.0)
        assert choice.chosen is HighRceDayVariant.NORMAL
        assert choice.advantage_zl > 4.0
        assert choice.normal.sold_kwh > 5.0

    def test_an_empty_battery_charges_the_night_to_full(self):
        # The night's T3 energy covers T1 and the sun goes to the grid.
        choice = _choice(22.0)
        assert choice.chosen is HighRceDayVariant.FULL
        assert choice.normal.sold_kwh == 0.0

    def test_the_normal_night_never_buys_to_sell(self):
        # ADR-028 pt 3: the night charge stops at the reserve, so from an empty
        # battery the morning has nothing to sell.
        assert _choice(10.0).normal.sold_kwh == 0.0

    def test_a_weak_sun_tops_up_in_the_afternoon(self):
        # Half the sun: CHARGE_AFTERNOON buys the rest at T3 before T2.
        choice = _choice(99.0, pv_factor=0.5)
        assert choice.normal.top_up_kwh > choice.full.top_up_kwh

    def test_without_a_sale_the_normal_day_needs_the_bar(self):
        # A small edge is not enough: the forecast has its error.
        choice = _choice(60.0, sale=())
        assert choice.advantage_zl < MIN_ADVANTAGE_ZL
        assert choice.chosen is HighRceDayVariant.FULL

    def test_to_dict_lists_the_variants(self):
        d = _choice(99.0).to_dict()
        assert d["chosen"] == "normal"
        assert [v["key"] for v in d["variants"]] == ["full", "normal", "full_sale"]
        assert d["variants"][0]["night_target"] == 100

    def test_with_chosen_keeps_the_values(self):
        choice = _choice(99.0)
        latched = choice.with_chosen(HighRceDayVariant.FULL)
        assert latched.chosen is HighRceDayVariant.FULL
        assert latched.advantage_zl == choice.advantage_zl


def _reserve() -> T1SocReserve:
    return T1SocReserve(
        day=DAY,
        value=37,
        flat=37,
        prev_without_worst=None,
        dip_kwh=None,
        source="live_soft",
        window=ReserveWindow.FULL,
    )


def _schedule() -> BatterySchedule:
    today = BatteryScheduleEntry.defaults_for_all_kinds()
    night = today[SlotKind.CHARGE_MORNING_AUTO]
    today[SlotKind.CHARGE_MORNING_AUTO] = night.with_enabled(True)
    sch = BatterySchedule(today=today)
    sch.set_t1_reserve(_reserve(), datetime(2026, 11, 8, 22, 0, tzinfo=UTC))
    dear = MorningChargeFloor(
        day=DAY, surplus_kwh=0.0, fill=100, dip=12, target=100, high_rce_day=True
    )
    sch.set_morning_charge_floor(DAY, dear)
    return sch


class TestSchedule:
    def test_a_high_rce_day_lifts_the_night_to_full(self):
        sch = _schedule()
        assert sch.night_floor_for(DAY) is not None
        entry = sch._effective_entry(SlotKind.CHARGE_MORNING_AUTO, DAY)
        assert entry.target_soc == 100

    def test_a_high_rce_day_run_as_normal_charges_to_the_reserve(self):
        sch = _schedule()
        sch.set_high_rce_day_choice(DAY, _choice(99.0))
        assert sch.night_floor_for(DAY) is None
        assert sch.morning_charge_floor_for(DAY) is not None  # raw, for the plan
        entry = sch._effective_entry(SlotKind.CHARGE_MORNING_AUTO, DAY)
        assert entry.target_soc == 37

    def test_a_full_sale_day_keeps_the_night_at_full(self):
        sch = _schedule()
        choice = _choice(22.0, t3_gain=0.0)
        assert choice.chosen is HighRceDayVariant.FULL_SALE
        sch.set_high_rce_day_choice(DAY, choice)
        entry = sch._effective_entry(SlotKind.CHARGE_MORNING_AUTO, DAY)
        assert entry.target_soc == 100

    def test_a_full_sale_latch_reads_back(self):
        sch = _schedule()
        sch.latch_high_rce_day(DAY, HighRceDayVariant.FULL_SALE.value)
        restored = BatterySchedule.from_dict(sch.to_dict())
        assert (
            HighRceDayVariant(restored.high_rce_day_latched(DAY))
            is HighRceDayVariant.FULL_SALE
        )

    def test_the_latch_survives_a_restart(self):
        sch = _schedule()
        assert sch.latch_high_rce_day(DAY, "full")
        assert not sch.latch_high_rce_day(DAY, "full")
        restored = BatterySchedule.from_dict(sch.to_dict())
        assert restored.high_rce_day_latched(DAY) == "full"
        assert restored.high_rce_day_latched(date(2026, 11, 10)) is None

    def test_the_latched_valuation_survives_a_restart(self):
        # 15.12.2026: after a restart the latched choice was revalued on a
        # profile of the hours still ahead — the valuation is stored with it.
        sch = _schedule()
        choice = _choice(22.0, t3_gain=0.0)
        sch.latch_high_rce_day(DAY, choice.chosen.value, choice.to_dict())

        restored = BatterySchedule.from_dict(sch.to_dict())

        raw = restored.high_rce_day_valuation(DAY)
        assert raw is not None
        assert HighRceDayChoice.from_dict(raw) == dataclasses.replace(
            choice, soc=round(choice.soc, 1)
        )
        assert restored.high_rce_day_valuation(date(2026, 11, 10)) is None

    def test_clearing_the_latch_drops_its_valuation(self):
        sch = _schedule()
        choice = _choice(22.0)
        sch.latch_high_rce_day(DAY, choice.chosen.value, choice.to_dict())

        sch.latch_high_rce_day(DAY, None)

        assert sch.high_rce_day_valuation(DAY) is None

    @pytest.mark.parametrize("raw", [None, ["bad"], ["2026-11-09"]])
    def test_a_broken_latch_is_dropped(self, raw):
        data = _schedule().to_dict() | {"high_rce_day_latch": raw}
        assert BatterySchedule.from_dict(data).high_rce_day_latched(DAY) is None


def test_a_full_sale_morning_runs_its_whole_pair_at_full_power():
    from datetime import time  # noqa: PLC0415

    from custom_components.smart_rce.domain.battery_schedule import (  # noqa: PLC0415
        MorningDischargePlan,
        SlotBehavior,
    )

    today = BatteryScheduleEntry.defaults_for_all_kinds()
    kind = SlotKind.DISCHARGE_MORNING_AUTO
    today[kind] = today[kind].with_enabled(True)
    sch = BatterySchedule(today=today)
    plan = MorningDischargePlan.high_rce_day_sale(
        day=DAY, hour=8, pair=(8, 9), gross_price=3600.0
    )
    sch.set_morning_discharge(plan)
    entry = sch._effective_entry(kind, DAY)
    assert entry.enabled
    assert (entry.start, entry.end) == (time(8), time(10))
    assert entry.target_soc == 10
    assert entry.behavior is SlotBehavior.IMMEDIATE


def test_a_latch_stored_under_the_old_key_reads_back():
    """`dear_day_latch` until 15.12.2026 — a restart after the rename keeps it."""
    sch = BatterySchedule.from_dict({"dear_day_latch": ["2026-11-09", "full_sale"]})
    assert sch.high_rce_day_latched(DAY) == "full_sale"
    assert "high_rce_day_latch" in sch.to_dict()
