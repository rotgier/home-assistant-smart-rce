"""Evening all-out: empty the battery in the dearest pair of T2 hours, or keep the ladder.

The workday ladder (`EveningPlan`) holds a reserve for every T2 hour still
ahead: the battery mostly feeds the house and little reaches the grid. When
the evening pays far above the T2 purchase price (December 2026: RCE
2300-3200 net against 1.50 zl gross for T2), the battery is worth more sold
in the dearest T2 hour or the two dearest adjacent ones (user, 15.12.2026:
one hour weighed against two), with the house buying the rest of T2 from
the grid (user's decision 14.12.2026, ADR-028 pt 4a; he did it by hand
on 04.12, 07.12 and 14.12).

Two variants, valued hour by hour over T2 from the battery level at its start:

- `LADDER` — the planned rungs: in a rung hour the battery stands on the
  rung's target when the hour closes and feeds the house meanwhile; any other
  T2 hour it only feeds the house (DoD 90);
- `ALL_OUT` — the battery stands still until its hours (the house buys at
  T2), sells at full power through them (one hour: ~5 kWh, two: down to the
  floor), and feeds the house with whatever is left after them.

Per hour the grid balance is worth RCE gross when exported (the deposit) and
the zone's purchase price when bought (energy from the deposit, distribution
in cash), like `HighRceDayChoice`. The battery's wear (`CYCLE_COST_PER_KWH` per
kWh it gives) is charged in both. Energy still stored when T2 ends saves a
night purchase at T3. A pair goes all out when it beats the ladder by
`MIN_GAIN_ZL[2]` (3 zl), one hour by `MIN_GAIN_ZL[1]` (2 zl); when both
clear their bars the pair wins (user's decision 15.12.2026).

Pure and outside `battery_schedule`: imports nothing from it (`live_reload`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any, ClassVar

from .charge_curve import kwh_to_full

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


@dataclass(frozen=True)
class EveningAllOutChoice:
    """Both variants of one evening, valued, and whether to go all out."""

    # User's decision 14.12.2026.
    # By the hours sold — user's decision 15.12.2026.
    MIN_GAIN_ZL: ClassVar[dict[int, float]] = {1: 2.0, 2: 3.0}
    CYCLE_COST_PER_KWH: ClassVar[float] = 0.25
    FLOOR_SOC: ClassVar[float] = 10.0
    # Battery power either way (`high_rce_day_choice.MAX_KWH_PER_H`).
    MAX_KWH_PER_H: ClassVar[float] = 5.0
    ROUND_TRIP: ClassVar[float] = 0.9

    day: date
    soc: float
    ladder: EveningVariantValue
    all_out: EveningVariantValue | None
    chosen: bool

    @classmethod
    def decide(  # noqa: PLR0913 — the evening's inputs
        cls,
        day: date,
        hours: Sequence[EveningHour],
        *,
        soc: float,
        t2_hours: range,
        rungs: Sequence[tuple[int, float]],
        sale_windows: Sequence[tuple[int, ...]],
        residual_value: float,
    ) -> EveningAllOutChoice:
        """Value the ladder and every allowed sale window from `soc` at the start of T2.

        `hours` is indexed by the hour of the day. `rungs` — the ladder's
        (hour, target SoC). `sale_windows` — single hours and adjacent pairs
        allowed to sell (inside T2, clearing the planner's price bars).
        `residual_value` — zl per kWh stored when T2 ends (a T3 night purchase).
        """
        evening = _Evening(hours, t2_hours, residual_value)
        ladder = evening.ladder(soc, dict(rungs))
        sales = [evening.all_out(soc, window) for window in sale_windows]
        by_length = {
            length: max(
                (v for v in sales if len(v.sale_hours) == length),
                key=lambda v: v.value_zl,
                default=None,
            )
            for length in (2, 1)
        }
        for length, best in by_length.items():
            if (
                best is not None
                and best.value_zl - ladder.value_zl >= cls.MIN_GAIN_ZL[length]
            ):
                return cls(day=day, soc=soc, ladder=ladder, all_out=best, chosen=True)
        shown = max(
            (v for v in by_length.values() if v is not None),
            key=lambda v: v.value_zl - cls.MIN_GAIN_ZL[len(v.sale_hours)],
            default=None,
        )
        return cls(day=day, soc=soc, ladder=ladder, all_out=shown, chosen=False)

    @property
    def gain_zl(self) -> float | None:
        """How much better the best pair is than the ladder; None without a pair."""
        if self.all_out is None:
            return None
        return round(self.all_out.value_zl - self.ladder.value_zl, 2)

    @property
    def min_gain_zl(self) -> float | None:
        """The bar the shown sale faces (by its hours); None without one."""
        if self.all_out is None:
            return None
        return self.MIN_GAIN_ZL[len(self.all_out.sale_hours)]

    @property
    def sale_hours(self) -> tuple[int, ...]:
        """The hours to sell in when chosen, else ()."""
        if not self.chosen or self.all_out is None:
            return ()
        return self.all_out.sale_hours

    def describe(self) -> str:
        """One line (Polish, Telegram and the dashboard read it)."""
        ladder = self.ladder
        if self.all_out is None:
            return (
                f"wieczór na maksa: żadne dwie godziny T2 nie przechodzą progów (drabinka {ladder.value_zl:+.2f} zł, "
                f"SOC o starcie T2 {self.soc:.0f}%)"
            )
        best = self.all_out
        start, end = best.sale_hours[0], best.sale_hours[-1] + 1
        verdict = "TAK" if self.chosen else "nie"
        return (
            f"wieczór na maksa {start:02d}–{end:02d}: {verdict} — "
            f"na maksa {best.value_zl:+.2f} zł (depozyt {best.deposit_zl:+.2f}, "
            f"gotówka {best.cash_zl:+.2f}), drabinka {ladder.value_zl:+.2f} zł "
            f"(depozyt {ladder.deposit_zl:+.2f}, gotówka {ladder.cash_zl:+.2f}); "
            f"różnica {self.gain_zl:+.2f}, próg {self.min_gain_zl:.2f}, "
            f"SOC o starcie T2 {self.soc:.0f}%"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "day": self.day.isoformat(),
            "soc": round(self.soc, 1),
            "chosen": self.chosen,
            "sale_hours": list(self.sale_hours),
            "gain_zl": self.gain_zl,
            "min_gain_zl": self.min_gain_zl,
            "ladder": self.ladder.to_dict(),
            "all_out": self.all_out.to_dict() if self.all_out is not None else None,
        }


@dataclass(frozen=True)
class EveningHour:
    """One hour of the evening (kWh; zl/kWh gross)."""

    deficit_kwh: float
    rce_gross: float
    buy_energy: float
    buy_distribution: float


class _Evening:
    """The hour-by-hour simulation shared by both variants."""

    def __init__(
        self, hours: Sequence[EveningHour], t2_hours: range, residual_value: float
    ) -> None:
        self._hours = hours
        self._t2 = t2_hours
        self._residual_value = residual_value
        # Stored energy above the floor when full (charge-side kWh).
        self._capacity = kwh_to_full(EveningAllOutChoice.FLOOR_SOC)

    def ladder(self, soc: float, rungs: dict[int, float]) -> EveningVariantValue:
        def out(h: int, level: float, house: float) -> float:
            if h not in rungs:
                return house / EveningAllOutChoice.ROUND_TRIP
            # DELAYED_TO_END: the battery feeds the house through the hour and
            # stands on the rung's target as it closes.
            to_target = level - self._level(rungs[h])
            return max(to_target, house / EveningAllOutChoice.ROUND_TRIP)

        return self._run(soc, out, ())

    def all_out(self, soc: float, window: tuple[int, ...]) -> EveningVariantValue:
        start = window[0]

        def out(h: int, level: float, house: float) -> float:
            if h < start:
                return 0.0  # held for the sale: the house buys at T2
            if h in window:
                return level
            return house / EveningAllOutChoice.ROUND_TRIP

        return self._run(soc, out, window)

    def _run(
        self,
        soc: float,
        out: Callable[[int, float, float], float],
        sale_hours: tuple[int, ...],
    ) -> EveningVariantValue:
        rt = EveningAllOutChoice.ROUND_TRIP
        level = self._level(soc)
        deposit = cash = given = 0.0
        for h in self._t2:
            hour = self._hours[h]
            wanted = out(h, level, hour.deficit_kwh)
            drawn = max(0.0, min(wanted, level, EveningAllOutChoice.MAX_KWH_PER_H))
            level -= drawn
            given += drawn * rt
            grid = drawn * rt - hour.deficit_kwh  # + exported, - bought
            if grid > 0:
                deposit += grid * hour.rce_gross
            else:
                deposit += grid * hour.buy_energy
                cash += grid * hour.buy_distribution
        wear = given * EveningAllOutChoice.CYCLE_COST_PER_KWH
        residual = level * rt * self._residual_value
        return EveningVariantValue(
            sale_hours=sale_hours,
            value_zl=round(deposit + cash - wear + residual, 2),
            deposit_zl=round(deposit, 2),
            cash_zl=round(cash, 2),
            given_kwh=round(given, 2),
            left_kwh=round(level, 2),
        )

    def _level(self, soc: float) -> float:
        """Return the stored energy above the floor at `soc` (charge-side kWh)."""
        return max(0.0, self._capacity - kwh_to_full(soc))


@dataclass(frozen=True)
class EveningVariantValue:
    """One variant's T2: value against the grid, deposit / cash, energy given."""

    sale_hours: tuple[int, ...]
    value_zl: float
    deposit_zl: float
    cash_zl: float
    given_kwh: float
    left_kwh: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "sale_hours": list(self.sale_hours),
            "value_zl": self.value_zl,
            "deposit_zl": self.deposit_zl,
            "cash_zl": self.cash_zl,
            "given_kwh": self.given_kwh,
            "left_kwh": self.left_kwh,
        }


@dataclass(frozen=True)
class EveningAllOutInputs:
    """What the planner needs to value the evening all-out: the house, prices, battery.

    `hours` indexed by the hour of the day; `soc` — the level expected when T2
    opens; `residual_value` — zl per kWh still stored when T2 ends.
    """

    hours: tuple[EveningHour, ...]
    soc: float
    residual_value: float
