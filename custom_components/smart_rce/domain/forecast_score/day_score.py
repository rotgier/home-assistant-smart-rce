"""DayScore — one day of the forecast scoreboard: decisions scored, facts kept.

A day is scored several times and checked once:
- PRELIMINARY during the day (from 18.10.2026): at the charge start, at S0, when
  the battery reaches 100%, at 13:06, on the button, and at 16:06. Such a run
  sees the data only up to its `cutoff`, so a part that needs more waits
  (`pending`): D1 until the T1 window closes (13:00); D2 until more data
  cannot move it — scored under the worst rest of the day (no sun, a large
  consumption) and the best, it must come out the same: typically once the
  system started at S0 and the surplus since covers the need (about when the
  battery is full); at the latest at T2 (16:00 in winter), as the 16:06 run
  always did. Its diagnostics (forecast PV with the ACTUAL consumption, the
  consumption models) read the data to the end of the price window, so they
  wait for T2 even when the rest has settled (`START_DIAGNOSTICS`). D3 until its full
  charges are measured.
  The accuracy so far (`so_far`) is there from the first run;
- FINAL at 21:06 — after sunset nothing that matters moves (the D2 windows and
  the afternoon top-up close before the evening T2);
- the 00:20 CHECK rescores from the energy archive (written 00:15); a
  different result (say, a gap in the statistics) replaces the final one.
Rankings read final scores only.

Pure: every input is passed in — the archive, the recorder and the workday
calendar are the adapters' business.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, ClassVar, Final

from ..charge_start_shift import to_minutes
from ..cheap_hours import is_high_rce_day
from ..consumption_percentile import percentile_by_key
from ..pv_surplus import DayType, minute_of_day, surplus_window_end
from ..rce import RceDayPrices
from .day_type import DayTypeFigures, day_type_figures
from .full_charge_score import FullChargeScore, PlanReading, score_full_charge
from .production_outcome import (
    ChargeStartFact,
    ProductionOutcome,
    T3PeakSale,
    production_outcome,
)
from .production_setup import ProductionSetup, setup_on, start_setup_on
from .reserve_score import (
    DISCHARGE_LINE_MOMENT,
    MAIN_MOMENT,
    ModelReserve,
    MomentReserve,
    score_reserve,
)
from .so_far_score import DAY_END, WINDOW_END, MomentSoFar, score_so_far
from .start_score import PREVIEW_MOMENTS, START_MOMENT, MomentStart, score_start
from .variant_results import consumed

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from .day_actuals import DayActuals
    from .variant_results import ScoredSnapshot

# 2: production scored with the setup of its day (`production_setup`).
# 3: reserve errors signed system − needed (− = too little), as the charge start.
# 4: the variant ranking with the hour credit (0f65863) on every day.
# 5: the 04:41 reserve moment, the accuracy so far, runs during the day
#    (trigger, cutoff, pending).
# 6: D3 reads the plan with its attribute-only changes (the last plan before
#    its first hour, not the last change of its state) — 17-18.10 rescored.
# 7: the accuracy so far in kWh and %, no points; on days off its consumption
#    model is p60 of earlier days of the same type.
# 8: D3's surplus error split into PV and consumption (`with_model`).
# 9: D3 at the moments before the charge start (06:11 … the last evaluation).
# 10: a decision reads the snapshot taken just after it from a fetch before it
#     (04:41, 06:41, 08:41 read a 30-40 min old one before).
# 11: a catch-up beyond the recorder's reach keeps the start, the spans and the
#     plan readings of the day's earlier records (10 rescored 11.10 from a
#     purged history).
# 12: the accuracy so far also to 16:00 (`so_far_day`), the dearest discharge hour.
# 13: 99% on the BMS counts as full (the fact, the D3 trigger, the charging model).
# 14: D2 by production's start rule of the day (`cheaper_later_start` from
#     28.10, the start in force held), moments until the start (also past S0),
#     the LAST strike as the fact, the start history kept; the dear day.
# 15: a dear day only on a day with the morning auto slots (31.10 was flagged).
# 16: the day-off rule's choice (`day_off_choice`); a day it moved the start
#     ranks D2 apart. The dear day's variant (`dear_day_choice`, from 08.11)
#     came without a bump: no earlier day has one.
# 17: the dear day's variant read also while the plan is `unknown` (a FULL day
#     all day — 12.11 was no dear day); hand-intervention days
#     (`HAND_INTERVENTIONS`): out of the rankings and statistics, or no top-up.
# Older records are ignored, so the startup catch-up rescores those days.
SCHEMA_VERSION: Final = 17

# The day-off rule's choice that leaves the start as it was (`day_off_charge.S0`).
DAY_OFF_KEEPS_START: Final = "s0"
# The dear-day variant that charges to 100 and sells nothing in the morning
# (`dear_day_choice.HighRceDayVariant.FULL`).
DEAR_DAY_FULL: Final = "full"
# From 14.12.2026 (7b24ff0): the night to 100, then the full battery sells to
# the floor in the dearest T1 pair. The reserve does not steer either, and the
# start rule (unchanged) sees the full battery before the pair: D1 and D2 rank
# apart as on a FULL day; D3 does not apply — the plan stands on the floor
# (`dear_day_sale`, no full charge forecast).
DEAR_DAY_FULL_SALE: Final = "full_sale"

# Beyond anything the roof makes or the house uses in 5 minutes (the bounds of
# the D2 settlement test).
_LARGE_KWH: Final = 1.0


class ScoreStatus(StrEnum):
    PRELIMINARY = "preliminary"
    FINAL = "final"


class Pending(StrEnum):
    """A part of the day a run before the day's end cannot score yet."""

    RESERVE = "reserve"  # until the T1 window closes (13:00)
    START = "start"  # until more data cannot move it (see the module doc)
    START_DIAGNOSTICS = "start_diagnostics"  # actual-use calls, models: until T2
    FULL_CHARGE = "full_charge"  # until its full charges are measured, or T2
    DAY_TYPE = "day_type"  # the actual PV of 07-13 is still coming


# Days off on which the morning auto slots ran as on a workday — a one-off
# (17.10.2026: high morning RCE and a live test). History: the exception is gone
# from the schedule, but those days were run, and are scored, with a reserve.
_RAN_AS_WORKDAY: Final[frozenset[date]] = frozenset({date(2026, 10, 17)})


def has_morning_reserve(day: date) -> bool:
    """Workdays, and the days the morning auto slots ran by exception."""
    return DayType.of(day) is DayType.WORKDAY or day in _RAN_AS_WORKDAY


@dataclass(frozen=True)
class HandIntervention:
    """A hand change of the battery's day that the rules did not make.

    `excluded`: the day leaves every ranking and the daily statistics (user's
    call 17.11.2026); `hand_afternoon_charge`: the afternoon grid charge was a
    hand one, so there is no top-up figure. `note` is dashboard wording.
    """

    note: str
    excluded: bool = False
    hand_afternoon_charge: bool = False


# History, one row per day (research notes in home-assistant-ops).
HAND_INTERVENTIONS: Final[Mapping[date, HandIntervention]] = {
    # A one-off automation sold the battery on a dear FULL day
    # (research/2026-11-12-poranna-sprzedaz-rekord).
    date(2026, 11, 12): HandIntervention(
        "ręczna sprzedaż 09:00–10:33 (89% → 11%)", excluded=True
    ),
    # Charged from the grid 13-15 and sold 15:00-15:27 by hand
    # (research/2026-11-16-sprzedaz-o-15).
    date(2026, 11, 16): HandIntervention(
        "ręczne ładowanie z sieci 13:00–15:00 i sprzedaż 15:00–15:27",
        hand_afternoon_charge=True,
    ),
}


@dataclass(frozen=True)
class DayInputs:
    """Everything a day is scored from (the adapters gather it)."""

    actuals: DayActuals
    snapshots: Sequence[ScoredSnapshot]
    # Consumption without water heating per half hour (key 0..47) of the days
    # production learned from: the T1 reserve's earlier workdays, and the
    # charge start's earlier days of the same type.
    earlier_workdays: Mapping[date, Mapping[int, float]]
    earlier_same_type: Mapping[date, Mapping[int, float]]
    prices: Sequence[float] | None  # RCE per hour, 24 values
    s0: int | None  # cheapest-hours charge start, minute of the day
    start: ChargeStartFact
    # CHARGE_AFTERNOON spans (minutes of the day); None = history unavailable.
    afternoon_charge: Sequence[tuple[int, int]] | None
    # The morning discharge plan just before its first hour started (D3).
    morning_plan: PlanReading | None = None
    # The plan as it stood over the morning, oldest first (D3 moments).
    plan_readings: Sequence[PlanReading] = ()
    # How far the measured data reaches (a run during the day); None = whole day.
    cutoff: datetime | None = None
    # Production's export bar (gross PLN/MWh) — tells a dear day; None = unknown.
    export_threshold: float | None = None
    # The day-off rule's choice (`none`, `s0`, `from_<hh>`); None = no run.
    day_off_choice: str | None = None
    # The dear day's variant (`full`, `normal`); None = no choice that day.
    dear_day_choice: str | None = None
    # The afternoon T3 sale production latched that day; None = none.
    t3_peak: T3PeakSale | None = None


def score_day(
    inputs: DayInputs,
    *,
    status: ScoreStatus,
    computed_at: datetime,
    code_version: str,
    trigger: str = "",
) -> DayScore:
    """Score both decisions of the day and gather its facts.

    With `inputs.cutoff` only what the data up to it settles; the rest is
    listed in `pending`.
    """
    actuals = inputs.actuals
    day = actuals.day
    setup = setup_on(day, actuals.tz)
    cutoff = inputs.cutoff
    pending: list[Pending] = []
    t1_closed = cutoff is None or cutoff >= datetime.combine(
        day, WINDOW_END, actuals.tz
    )
    if not t1_closed:
        pending.append(Pending.DAY_TYPE)
    reserve: tuple[MomentReserve, ...] = ()
    models: tuple[ModelReserve, ...] = ()
    if has_morning_reserve(day) and not t1_closed:
        pending.append(Pending.RESERVE)
    elif has_morning_reserve(day):
        reserve, models = score_reserve(
            actuals, inputs.snapshots, list(inputs.earlier_workdays.values()), setup
        )
    # The consumption model of the accuracy so far: the reserve's on a day with
    # one, else the charge start's (earlier days of the same type).
    with_reserve = has_morning_reserve(day)
    so_far_args = (
        actuals,
        inputs.snapshots,
        setup.reserve_model if with_reserve else setup.start_model,
        list(
            (
                inputs.earlier_workdays if with_reserve else inputs.earlier_same_type
            ).values()
        ),
        DayType.WORKDAY.value if with_reserve else DayType.of(day).value,
        setup,
        cutoff,
    )
    so_far = score_so_far(*so_far_args)
    so_far_day = score_so_far(*so_far_args, window_end_at=DAY_END)
    start: tuple[MomentStart, ...] = ()
    if inputs.prices is not None and inputs.s0 is not None and len(inputs.prices) == 24:
        settled = _settled_start(
            inputs, start_setup_on(day, actuals.tz), inputs.prices, inputs.s0
        )
        if settled is None:
            pending.append(Pending.START)
        else:
            start, diagnostics_settled = settled
            if not diagnostics_settled:
                pending.append(Pending.START_DIAGNOSTICS)
    main = consumed(inputs.snapshots, datetime.combine(day, MAIN_MOMENT.at, actuals.tz))
    hand = HAND_INTERVENTIONS.get(day)
    outcome = production_outcome(
        actuals,
        inputs.start,
        inputs.afternoon_charge,
        inputs.t3_peak,
        hand_afternoon_charge=hand is not None and hand.hand_afternoon_charge,
    )
    full_charge = (
        score_full_charge(
            actuals,
            inputs.morning_plan,
            inputs.prices,
            inputs.s0,
            # A full battery the T3 arbitrage's grid charge made is no PV one.
            outcome.pv_full_at,
            inputs.start.start,
            # The surplus production charged on: p60 of the same type's days.
            percentile_by_key(inputs.earlier_same_type.values())
            if inputs.earlier_same_type
            else None,
            inputs.plan_readings,
        )
        if inputs.morning_plan is not None
        and inputs.dear_day_choice != DEAR_DAY_FULL_SALE
        and inputs.prices is not None
        and inputs.s0 is not None
        and len(inputs.prices) == 24
        else None
    )
    if (
        full_charge is not None
        and cutoff is not None
        and not _full_charge_settled(full_charge, cutoff)
    ):
        full_charge = None
        pending.append(Pending.FULL_CHARGE)
    return DayScore(
        day=day,
        status=status,
        computed_at=computed_at,
        code_version=code_version,
        day_type=day_type_figures(actuals, main),
        reserve=reserve,
        reserve_models=models,
        start=start,
        outcome=outcome,
        earlier_workdays=tuple(sorted(inputs.earlier_workdays)),
        earlier_same_type=tuple(sorted(inputs.earlier_same_type)),
        snapshot_sources=tuple(sorted({s.source for s in inputs.snapshots})),
        s0=inputs.s0,
        setup=setup.label,
        full_charge=full_charge,
        so_far=so_far,
        so_far_day=so_far_day,
        discharge_peak_hour=_discharge_peak_hour(inputs),
        dear_day=_dear_day(inputs, setup),
        day_off_choice=inputs.day_off_choice,
        dear_day_choice=inputs.dear_day_choice,
        hand_note=hand.note if hand is not None else None,
        excluded=hand is not None and hand.excluded,
        trigger=trigger,
        cutoff=cutoff,
        pending=tuple(pending),
    )


def _settled_start(
    inputs: DayInputs, setup: ProductionSetup, prices: Sequence[float], s0: int
) -> tuple[tuple[MomentStart, ...], bool] | None:
    """D2 as far as the data settles it, and whether its diagnostics are settled too.

    None while more data could move the score itself. Every moment has to be
    behind the cutoff (the start among them), and the score has to come out
    the same under the worst rest of the day (no sun, a large consumption) and
    the best (much sun, no consumption) — then nothing still to come can change
    it. From T2 on it stands as it is: the afternoon after T2 adds little and
    the evening none.
    """
    actuals, cutoff = inputs.actuals, inputs.cutoff

    def score(on: DayActuals) -> tuple[MomentStart, ...]:
        return score_start(
            on,
            inputs.snapshots,
            prices,
            s0,
            list(inputs.earlier_same_type.values()),
            inputs.start.start,
            setup,
            inputs.start.changes,
        )

    if (
        cutoff is None
        or minute_of_day(cutoff) >= surplus_window_end(cutoff.date()) * 60
    ):
        return score(actuals), True
    struck = inputs.start.start
    now = minute_of_day(cutoff)
    if struck is None or struck > now:
        return None
    end = max(s0, struck)  # production evaluates until the start
    if any(now < m < end for m in (to_minutes(at) for _label, at in PREVIEW_MOMENTS)):
        return None  # a preview moment still to come
    worst = score(
        actuals.with_future(cutoff, pv_kwh_per_slot=0.0, cons_kwh_per_slot=_LARGE_KWH)
    )
    best = score(
        actuals.with_future(cutoff, pv_kwh_per_slot=_LARGE_KWH, cons_kwh_per_slot=0.0)
    )
    if worst == best:
        return worst, True
    if _without_diagnostics(worst) == _without_diagnostics(best):
        return worst, False
    return None


def _without_diagnostics(moments: tuple[MomentStart, ...]) -> tuple[MomentStart, ...]:
    """Return the moments without the diagnostics.

    That is the variants' actual-use calls and the consumption models (each
    judged on its own surplus to its price window).
    """
    return tuple(
        replace(
            m,
            variants=tuple(replace(v, call_actual_cons=v.call) for v in m.variants),
            models=(),
        )
        for m in moments
    )


def _discharge_peak_hour(inputs: DayInputs) -> int | None:
    """Hour the morning discharge sold at the dearest price (None: no plan)."""
    plan, prices = inputs.morning_plan, inputs.prices
    if plan is None or not plan.hours or prices is None or len(prices) != 24:
        return None
    return max(plan.hours, key=lambda hour: prices[hour])


def _dear_day(inputs: DayInputs, setup: ProductionSetup) -> bool | None:
    """Tell whether the day ran as a dear day (night to 100, the reserve not steering).

    None when unknown (no prices or bar). Only from the setup that has the mode
    (28.10.2026): before it a dear day ran like any other. Only on a day with
    the morning auto slots — a day off has no night charge floor
    (`MorningChargeService`), so dear prices change nothing there.
    """
    if not setup.dear_day_mode or not has_morning_reserve(inputs.actuals.day):
        return False
    # From 08.11.2026 a dear day may run as any other (NORMAL).
    if setup.dear_day_choice and inputs.dear_day_choice not in (
        DEAR_DAY_FULL,
        DEAR_DAY_FULL_SALE,
    ):
        return False
    prices, bar = inputs.prices, inputs.export_threshold
    if prices is None or len(prices) != 24 or bar is None:
        return None
    day = inputs.actuals.day
    return is_high_rce_day(day, RceDayPrices(None, day, tuple(prices)), bar)


def _full_charge_settled(score: FullChargeScore, cutoff: datetime) -> bool:
    """Tell whether D3 stands on data up to `cutoff` alone.

    Each full charge it compares is a minute computed from (or measured in) the
    data before it; once every one of them lies before the cutoff, more data
    cannot move them. Past T2 nothing more is waited for.
    """
    now = int(minute_of_day(cutoff))
    if now >= surplus_window_end(cutoff.date()) * 60:
        return True
    moments = [
        m for moment in score.moments for m in (moment.optimal, moment.with_model)
    ]
    return all(
        minute is not None and minute <= now
        for minute in (
            score.actual,
            score.optimal,
            score.model,
            score.with_model,
            *moments,
        )
    )


@dataclass(frozen=True)
class DayScore:
    """The scored day (value object, persisted one record per scoring run)."""

    KIND: ClassVar[str] = "forecast_day_score"

    day: date
    status: ScoreStatus
    computed_at: datetime
    code_version: str
    day_type: DayTypeFigures
    reserve: tuple[MomentReserve, ...]
    reserve_models: tuple[ModelReserve, ...]
    start: tuple[MomentStart, ...]
    outcome: ProductionOutcome
    earlier_workdays: tuple[date, ...]
    earlier_same_type: tuple[date, ...]
    snapshot_sources: tuple[str, ...]
    s0: int | None
    # Filled by the 00:20 check when it replaced the 21:06 result: what moved.
    replaced: tuple[str, ...] = ()
    # The production setup the day ran on (`production_setup`).
    setup: str = ""
    # D3: the forecast full charge of the morning discharge (from 17.10.2026).
    full_charge: FullChargeScore | None = None
    # How the morning's forecasts are doing over the measured window (18.10.2026).
    so_far: tuple[MomentSoFar, ...] = ()
    # The same accuracy over the charging day, to 16:00.
    so_far_day: tuple[MomentSoFar, ...] = ()
    # The morning discharge hour at the dearest price (the card sorts by it).
    discharge_peak_hour: int | None = None
    # A dear day: the night charged to 100, nothing sold in the morning — its
    # reserve did not steer; ranked apart (None = unknown).
    dear_day: bool | None = None
    # The day-off rule's choice (from 01.11.2026): `none` = no PV charging,
    # `from_<hh>` = a later start, `s0` = the start as it was; None = no run.
    day_off_choice: str | None = None
    # The dear day's variant (from 08.11.2026): `full` = night to 100, no
    # morning sale (`dear_day` True); `normal` = run as any day.
    dear_day_choice: str | None = None
    # A hand intervention that day (`HAND_INTERVENTIONS`); `excluded`: out of
    # every ranking and the daily statistics.
    hand_note: str | None = None
    excluded: bool = False
    # What ran it: charge_start, s0, full_charge, 13:06, 16:06, 21:06, manual...
    trigger: str = ""
    # How far the data reached (a run during the day); None = the whole day.
    cutoff: datetime | None = None
    pending: tuple[Pending, ...] = ()

    # --- headline figures (the long-term statistics sensors) --- #

    @property
    def day_off_moved_start(self) -> bool:
        """Tell whether the day-off rule set the start, not the start rule D2 scores."""
        return self.day_off_choice not in {None, DAY_OFF_KEEPS_START}

    def reserve_moment(self, label: str) -> MomentReserve | None:
        return next((m for m in self.reserve if m.label == label), None)

    def start_moment(self, label: str) -> MomentStart | None:
        return next((m for m in self.start if m.label == label), None)

    @property
    def reserve_error_pp(self) -> int | None:
        """System's T1 reserve error at 06:11 (asked − needed); − = too little."""
        main = self.reserve_moment(MAIN_MOMENT.label)
        return main.production_error_pp if main is not None else None

    @property
    def reserve_error_pv_pp(self) -> int | None:
        main = self.reserve_moment(MAIN_MOMENT.label)
        return main.pv_part_pp if main is not None else None

    @property
    def reserve_error_consumption_pp(self) -> int | None:
        main = self.reserve_moment(MAIN_MOMENT.label)
        return main.consumption_part_pp if main is not None else None

    @property
    def reserve_error_margin_pp(self) -> int | None:
        main = self.reserve_moment(MAIN_MOMENT.label)
        return main.margin_part_pp if main is not None else None

    @property
    def full_charge_error_min(self) -> int | None:
        """Forecast full charge − optimal, minutes (+ = forecast later)."""
        return self.full_charge.error_min if self.full_charge is not None else None

    @property
    def reserve_line_error_pp(self) -> int | None:
        """The rest-of-T1 reserve at 08:41 — the morning discharge line."""
        line = self.reserve_moment(DISCHARGE_LINE_MOMENT)
        return line.production_error_pp if line is not None else None

    @property
    def start_delta_h(self) -> float | None:
        """Production's start call at the moment it struck vs the benchmark (h)."""
        moment = self.start_moment(START_MOMENT)
        if moment is None or moment.production is None:
            return None
        return moment.production.call.delta_h

    # --- persistence --- #

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "kind": self.KIND,
            "day": self.day.isoformat(),
            "status": str(self.status),
            "computed_at": self.computed_at.isoformat(),
            "code_version": self.code_version,
            "day_type": self.day_type.to_dict(),
            "reserve": [m.to_dict() for m in self.reserve],
            "reserve_models": [m.to_dict() for m in self.reserve_models],
            "start": [m.to_dict() for m in self.start],
            "outcome": self.outcome.to_dict(),
            "earlier_workdays": [d.isoformat() for d in self.earlier_workdays],
            "earlier_same_type": [d.isoformat() for d in self.earlier_same_type],
            "snapshot_sources": list(self.snapshot_sources),
            "s0": self.s0,
            "replaced": list(self.replaced),
            "setup": self.setup,
            "full_charge": (
                self.full_charge.to_dict() if self.full_charge is not None else None
            ),
            "so_far": [m.to_dict() for m in self.so_far],
            "so_far_day": [m.to_dict() for m in self.so_far_day],
            "discharge_peak_hour": self.discharge_peak_hour,
            "dear_day": self.dear_day,
            "day_off_choice": self.day_off_choice,
            "dear_day_choice": self.dear_day_choice,
            "hand_note": self.hand_note,
            "excluded": self.excluded,
            "trigger": self.trigger,
            "cutoff": self.cutoff.isoformat() if self.cutoff is not None else None,
            "pending": [str(p) for p in self.pending],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DayScore:
        return cls(
            day=date.fromisoformat(data["day"]),
            status=ScoreStatus(data["status"]),
            computed_at=datetime.fromisoformat(data["computed_at"]),
            code_version=str(data.get("code_version", "unknown")),
            day_type=DayTypeFigures.from_dict(data.get("day_type", {})),
            reserve=tuple(MomentReserve.from_dict(m) for m in data["reserve"]),
            reserve_models=tuple(
                ModelReserve.from_dict(m) for m in data["reserve_models"]
            ),
            start=tuple(MomentStart.from_dict(m) for m in data["start"]),
            outcome=ProductionOutcome.from_dict(data["outcome"]),
            earlier_workdays=tuple(
                date.fromisoformat(d) for d in data.get("earlier_workdays", [])
            ),
            earlier_same_type=tuple(
                date.fromisoformat(d) for d in data.get("earlier_same_type", [])
            ),
            snapshot_sources=tuple(data.get("snapshot_sources", [])),
            s0=data.get("s0"),
            replaced=tuple(data.get("replaced", [])),
            setup=str(data.get("setup", "")),
            full_charge=(
                FullChargeScore.from_dict(raw)
                if isinstance(raw := data.get("full_charge"), dict)
                else None
            ),
            so_far=tuple(MomentSoFar.from_dict(m) for m in data.get("so_far", [])),
            so_far_day=tuple(
                MomentSoFar.from_dict(m) for m in data.get("so_far_day", [])
            ),
            discharge_peak_hour=data.get("discharge_peak_hour"),
            dear_day=data.get("dear_day"),
            day_off_choice=data.get("day_off_choice"),
            dear_day_choice=data.get("dear_day_choice"),
            hand_note=data.get("hand_note"),
            excluded=bool(data.get("excluded", False)),
            trigger=str(data.get("trigger", "")),
            cutoff=(
                datetime.fromisoformat(cut)
                if isinstance(cut := data.get("cutoff"), str)
                else None
            ),
            pending=tuple(Pending(p) for p in data.get("pending", [])),
        )

    @classmethod
    def latest_of(cls, records: Sequence[Mapping[str, Any]]) -> DayScore | None:
        """Pick the day's score from its records: the last final, else the last one."""
        scores = [
            cls.from_dict(r)
            for r in records
            if r.get("kind") == cls.KIND
            and r.get("schema_version", 1) == SCHEMA_VERSION
        ]
        finals = [s for s in scores if s.status is ScoreStatus.FINAL]
        if finals:
            return finals[-1]
        return scores[-1] if scores else None

    def differences(self, other: DayScore) -> tuple[str, ...]:
        """Top-level parts that differ from `other` (status and timestamps aside)."""
        mine, theirs = self.to_dict(), other.to_dict()
        ignored = {"status", "computed_at", "code_version", "replaced", "trigger"}
        return tuple(
            key
            for key in mine
            if key not in ignored and mine.get(key) != theirs.get(key)
        )
