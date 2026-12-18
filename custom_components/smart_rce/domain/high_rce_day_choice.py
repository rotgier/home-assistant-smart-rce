"""High-RCE workday: keep the battery full, or run the day as a normal one.

A high-RCE day (`cheap_hours.is_high_rce_day`: no hour from 07:00 to T2 below the
export bar) charges the night to 100 and sells nothing in the morning
(`MorningChargeFloor.HIGH_RCE_DAY_CAP`, user's decision 28.10.2026): the sun then
goes to the grid at a good price all day. When the morning is much dearer than
the hours the sun refills the battery in, the normal day pays better: the
night charges to the T1 reserve only and the automatic morning discharge sells
what the battery holds above it (09.11.2026: 07:00 at 2355 gross, the refill
hours 10-12 at ~970; user's decision 08.11.2026).

Two variants, valued hour by hour from the night charge's start until T2:

- `FULL` — the night charges to 100, no morning sale, the battery covers T1
  and the sun's surplus goes to the grid;
- `NORMAL` — the night charges to the T1 reserve, the morning plan sells down
  to its target in its hours, the battery covers T1, the sun refills it from
  the charge start and the rest goes to the grid.

The night charge buys only up to its target: a battery already above it stays
as it is. No variant charges at night to sell in the morning (ADR-028 pt 3;
the user ruled it out again 08.11.2026). Before T2 the afternoon charge
(CHARGE_AFTERNOON, grid, T3) tops the battery up to full in both, so the
evening is the same and is left out. Per hour the grid balance is worth RCE
(gross) when exported — the deposit — and the zone's purchase price when
bought: active energy from the deposit, distribution in cash (as
`DayOffChargeDecision`). `NORMAL` wins only `MIN_ADVANTAGE_ZL` better: the
forecast of the sun and the house has its error.

A third variant (user's decision 14.12.2026, ADR-028 pt 3b):

- `FULL_SALE` — the night charges to 100 as in `FULL`, then the battery sells
  at full power in the dearest T1 hour, or down to the floor in the dearest
  adjacent pair of T1 hours (user, 15.12.2026: one hour at 07:00 1730 was
  worth ~2.5 zl while the pair stayed under its bar); the house draws what is
  left through T1, then buys. The afternoon top-up refills it before T2.
  Its wear (`CYCLE_COST_PER_KWH` per kWh sold) is charged, and so is the T3
  sale it changes: every variant is credited with the T3 gain from its own
  level at 13:00 (`t3_gain_at`) — from an empty battery the T3 plan finds
  no sale (07.12.2026), after a one-hour sale it still sells some. The
  top-up runs at the BMS pace (a cold battery: ~2 kWh an hour), and what it
  leaves short of full at T2 beyond `FULL`'s shortfall is valued at the
  evening's price (as `T3PeakPlan`). One hour wins 2.30 zl better than
  `FULL` with its T3, the pair 5 zl (`FULL_SALE_MIN_ADVANTAGE_ZL`); the
  better of the two, before `NORMAL` is asked.

Pure and kept outside `battery_schedule` (`live_reload` order).
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final

from .charge_curve import kwh_to_full, pp_below_full
from .target_soc import MIN_SOC_PERCENT

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

# Battery power either way, kWh per hour (`day_off_charge.MAX_KWH_PER_H`).
MAX_KWH_PER_H: Final[float] = 5.0
# Round trip of a kWh through the battery, charged on the way out.
ROUND_TRIP: Final[float] = 0.9
# The afternoon top-up runs in the hours right before T2 (13:00-15:55 in winter).
TOP_UP_HOURS: Final[int] = 3
# User's decision 08.11.2026.
MIN_ADVANTAGE_ZL: Final[float] = 1.0
# By the hours sold — user's decisions 14.12.2026 (pair), 15.12.2026 (one: 2.40) and 17.12.2026 (one: 2.30).
FULL_SALE_MIN_ADVANTAGE_ZL: Final[dict[int, float]] = {1: 2.3, 2: 5.0}
CYCLE_COST_PER_KWH: Final[float] = 0.25
FULL_SOC: Final[int] = 100
FLOOR_SOC: Final[int] = int(MIN_SOC_PERCENT)


class HighRceDayVariant(StrEnum):
    FULL = "full"
    NORMAL = "normal"
    FULL_SALE = "full_sale"


@dataclass(frozen=True)
class HighRceDayChoice:
    """Both variants of one high-RCE workday, valued, and the one to run."""

    day: date
    soc: float
    full: VariantValue
    normal: VariantValue
    chosen: HighRceDayVariant
    full_sale: VariantValue | None = None
    # T3 gain from FULL's level at 13:00 and from the shown sale's.
    t3_gain_zl: float = 0.0
    sale_t3_gain_zl: float = 0.0

    @classmethod
    def decide(  # noqa: PLR0913 — the day's inputs
        cls,
        day: date,
        hours: Sequence[HighRceDayHour],
        *,
        soc: float,
        night_start_hour: int,
        night_end_hour: int,
        reserve: int,
        s0_hour: int,
        t2_hour: int,
        sale_hours: Sequence[int] = (),
        sale_target: int | None = None,
        t3_gain_zl: float = 0.0,
        top_up_kwh_per_h: float | None = None,
        t2_shortfall_value: float = 0.0,
        t3_gain_at: Callable[[float], float] | None = None,
    ) -> HighRceDayChoice:
        """Value the variants from `soc` (the battery before the night charge).

        `t3_gain_at` — the day's T3 gain from a SoC at 13:00
        (`T3PeakService.workday_gain_at`); without it `FULL` is credited with
        `t3_gain_zl` and a sale with none. `top_up_kwh_per_h` — the afternoon
        top-up's pace after the sale (None: full power); `t2_shortfall_value`
        — zl per kWh the battery is short at T2.
        """
        day_ = _Day(hours, night_start_hour, night_end_hour, s0_hour, t2_hour)
        full = day_.value(HighRceDayVariant.FULL, soc, FULL_SOC, (), None)
        normal = day_.value(
            HighRceDayVariant.NORMAL, soc, reserve, tuple(sale_hours), sale_target
        )

        def t3(value: VariantValue, fallback: float) -> float:
            if t3_gain_at is None:
                return fallback
            return round(t3_gain_at(value.soc_at_t3), 2)

        t3_full = t3(full, t3_gain_zl)
        candidates = [
            (sale, t3(sale, 0.0))
            for sale in day_.full_sales(
                soc,
                top_up_kwh_per_h or MAX_KWH_PER_H,
                t2_shortfall_value,
                baseline_short_kwh=full.short_kwh,
            )
        ]

        def margin(c: tuple[VariantValue, float]) -> float:
            sale, gain = c
            advantage = sale.value_zl + gain - (full.value_zl + t3_full)
            return advantage - FULL_SALE_MIN_ADVANTAGE_ZL[len(sale.sale_hours)]

        best = max(candidates, key=margin, default=None)
        if best is not None and margin(best) >= 0:
            chosen = HighRceDayVariant.FULL_SALE
        elif normal.value_zl - full.value_zl >= MIN_ADVANTAGE_ZL:
            chosen = HighRceDayVariant.NORMAL
        else:
            chosen = HighRceDayVariant.FULL
        return cls(
            day=day,
            soc=soc,
            full=full,
            normal=normal,
            chosen=chosen,
            full_sale=best[0] if best is not None else None,
            t3_gain_zl=t3_full,
            sale_t3_gain_zl=best[1] if best is not None else 0.0,
        )

    @property
    def advantage_zl(self) -> float:
        """How much better NORMAL is than FULL (negative: worse)."""
        return round(self.normal.value_zl - self.full.value_zl, 2)

    @property
    def full_sale_advantage_zl(self) -> float | None:
        """How much better the sale is than FULL, both with their T3; None: none."""
        if self.full_sale is None:
            return None
        return round(
            self.full_sale.value_zl
            + self.sale_t3_gain_zl
            - (self.full.value_zl + self.t3_gain_zl),
            2,
        )

    @property
    def full_sale_min_advantage_zl(self) -> float | None:
        """The bar the shown sale faces (by its hours); None: no sale."""
        if self.full_sale is None:
            return None
        return FULL_SALE_MIN_ADVANTAGE_ZL[len(self.full_sale.sale_hours)]

    @property
    def sale_hours(self) -> tuple[int, ...]:
        """The morning hours FULL_SALE sells in when chosen, else ()."""
        if self.chosen is not HighRceDayVariant.FULL_SALE or self.full_sale is None:
            return ()
        return self.full_sale.sale_hours

    def with_chosen(self, chosen: HighRceDayVariant) -> HighRceDayChoice:
        """Return the same valuation with the variant latched earlier."""
        return dataclasses.replace(self, chosen=chosen)

    def describe(self) -> str:
        """One line (Polish, the dashboard reads it)."""
        text = (
            f"drogi dzień: pełna bateria {self.full.value_zl:+.2f} zł, "
            f"zwykły dzień {self.normal.value_zl:+.2f} zł "
            f"(różnica {self.advantage_zl:+.2f}, próg {MIN_ADVANTAGE_ZL:.2f}, "
            f"SOC {self.soc:.0f}%)"
        )
        sale = self.full_sale
        if sale is None or not sale.sale_hours:
            return text
        first, last = sale.sale_hours[0], sale.sale_hours[-1] + 1
        return (
            f"{text}; pełna + sprzedaż {first:02d}–{last:02d} "
            f"{sale.value_zl:+.2f} zł (depozyt {sale.deposit_zl:+.2f}, "
            f"gotówka {sale.cash_zl:+.2f}, zużycie {sale.wear_zl:+.2f}, "
            f"brak w T2 {sale.short_zl:+.2f}, T3 {self.sale_t3_gain_zl:+.2f}) wobec "
            f"pełnej z T3 {self.full.value_zl + self.t3_gain_zl:+.2f} zł "
            f"(różnica {self.full_sale_advantage_zl:+.2f}, "
            f"próg {self.full_sale_min_advantage_zl:.2f})"
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> HighRceDayChoice:
        """Rebuild a choice from `to_dict` (the latched valuation, persisted)."""
        variants = {
            v.key: v for v in (VariantValue.from_dict(raw) for raw in data["variants"])
        }
        return cls(
            day=date.fromisoformat(data["day"]),
            soc=float(data["soc"]),
            full=variants[HighRceDayVariant.FULL],
            normal=variants[HighRceDayVariant.NORMAL],
            chosen=HighRceDayVariant(data["chosen"]),
            full_sale=variants.get(HighRceDayVariant.FULL_SALE),
            t3_gain_zl=float(data["t3_gain_zl"]),
            sale_t3_gain_zl=float(data["sale_t3_gain_zl"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "day": self.day.isoformat(),
            "soc": round(self.soc, 1),
            "chosen": self.chosen.value,
            "advantage_zl": self.advantage_zl,
            "min_advantage_zl": MIN_ADVANTAGE_ZL,
            "full_sale_advantage_zl": self.full_sale_advantage_zl,
            "full_sale_min_advantage_zl": self.full_sale_min_advantage_zl,
            "t3_gain_zl": self.t3_gain_zl,
            "sale_t3_gain_zl": self.sale_t3_gain_zl,
            "variants": [
                v.to_dict()
                for v in (self.full, self.normal, self.full_sale)
                if v is not None
            ],
        }


@dataclass(frozen=True)
class HighRceDayHour:
    """One hour of the day (kWh; zl/kWh gross)."""

    surplus_kwh: float
    deficit_kwh: float
    rce_gross: float
    buy_energy: float
    buy_distribution: float


class _Day:
    """The hour-by-hour simulation shared by both variants."""

    def __init__(
        self,
        hours: Sequence[HighRceDayHour],
        night_start_hour: int,
        night_end_hour: int,
        s0_hour: int,
        t2_hour: int,
    ) -> None:
        self._hours = hours
        self._night = range(night_start_hour, night_end_hour)
        self._first = night_start_hour
        self._s0 = s0_hour
        self._t2 = t2_hour
        # Stored energy above the floor when full (charge-side kWh).
        self._capacity = kwh_to_full(MIN_SOC_PERCENT)

    def full_sales(
        self,
        soc: float,
        top_up_kwh_per_h: float,
        t2_shortfall_value: float,
        *,
        baseline_short_kwh: float = 0.0,
    ) -> list[VariantValue]:
        """FULL_SALE in the dearest T1 hour and in the dearest adjacent pair.

        Only the shortfall beyond FULL's is charged: the simulation lets the
        house draw the battery through the afternoon (in reality HOLD_FOR_T2
        holds it), so every variant ends a little short at T2 — 15.12.2026:
        1.5 kWh in FULL as well, 2.13 zl charged to the sale alone.
        """
        t1 = range(self._night.stop, self._t2 - TOP_UP_HOURS)
        if not t1:
            return []

        def price(h: int) -> float:
            return self._hours[h].rce_gross

        sales: list[tuple[int, ...]] = [(max(t1, key=price),)]
        starts = [h for h in t1 if h + 1 in t1]
        if starts:
            first = max(starts, key=lambda h: price(h) + price(h + 1))
            sales.append((first, first + 1))
        out = []
        for hours in sales:
            value = self.value(
                HighRceDayVariant.FULL_SALE,
                soc,
                FULL_SOC,
                hours,
                FLOOR_SOC,
                top_up_kwh_per_h=top_up_kwh_per_h,
            )
            wear = round(value.sold_kwh * CYCLE_COST_PER_KWH, 2)
            extra_short = max(0.0, value.short_kwh - baseline_short_kwh)
            short = round(extra_short * ROUND_TRIP * t2_shortfall_value, 2)
            out.append(
                dataclasses.replace(
                    value,
                    value_zl=round(value.value_zl - wear - short, 2),
                    wear_zl=-wear,
                    short_zl=-short,
                    sale_hours=hours,
                )
            )
        return out

    def value(
        self,
        variant: HighRceDayVariant,
        soc: float,
        night_target: int,
        sale_hours: tuple[int, ...],
        sale_target: int | None,
        *,
        top_up_kwh_per_h: float = MAX_KWH_PER_H,
    ) -> VariantValue:
        level = self._level(soc)
        night_level = self._level(night_target)
        sale_level = self._level(sale_target) if sale_target is not None else None
        deposit = cash = bought = sold = 0.0
        at_t3 = level
        for h in range(self._first, self._t2):
            if h == self._t2 - TOP_UP_HOURS:
                at_t3 = level
            hour = self._hours[h]
            grid = 0.0  # + exported, - bought
            if h in self._night and level < night_level:
                take = min(MAX_KWH_PER_H, night_level - level)
                level += take
                grid -= take
            if sale_level is not None and h in sale_hours and level > sale_level:
                give = min(MAX_KWH_PER_H, level - sale_level)
                level -= give
                grid += give * ROUND_TRIP
                sold += give * ROUND_TRIP
            # From the night charge's end (T1) the house draws the battery, the
            # rest from the grid; before it the hold rule keeps the battery
            # (DoD 0 in either variant) and the house buys at T3.
            drawn = (
                min(hour.deficit_kwh / ROUND_TRIP, level, MAX_KWH_PER_H)
                if h >= self._night.stop
                else 0.0
            )
            level -= drawn
            grid -= hour.deficit_kwh - drawn * ROUND_TRIP
            surplus = hour.surplus_kwh
            if h >= self._s0:
                take = min(surplus, MAX_KWH_PER_H, self._capacity - level)
                level += take
                surplus -= take
            grid += surplus
            if h >= self._t2 - TOP_UP_HOURS:
                # DELAYED_TO_END: as late as the remaining hours allow.
                left = self._t2 - h - 1
                take = max(0.0, self._capacity - level - top_up_kwh_per_h * left)
                take = min(take, top_up_kwh_per_h)
                level += take
                grid -= take
                bought += take
            if grid > 0:
                deposit += grid * hour.rce_gross
            else:
                deposit += grid * hour.buy_energy
                cash += grid * hour.buy_distribution
        return VariantValue(
            key=variant,
            night_target=night_target,
            value_zl=round(deposit + cash, 2),
            deposit_zl=round(deposit, 2),
            cash_zl=round(cash, 2),
            sold_kwh=round(sold, 2),
            top_up_kwh=round(bought, 2),
            short_kwh=round(max(0.0, self._capacity - level), 2),
            soc_at_t3=round(self._soc(at_t3), 1),
        )

    def _level(self, soc: float) -> float:
        """Return the stored energy above the floor at `soc` (charge-side kWh)."""
        return max(0.0, self._capacity - kwh_to_full(soc))

    def _soc(self, level: float) -> float:
        """Return the SoC that stores `level` above the floor (inverse of `_level`)."""
        return FULL_SOC - pp_below_full(max(0.0, self._capacity - level))


@dataclass(frozen=True)
class VariantValue:
    """One variant's day until T2: value against the grid, deposit / cash."""

    key: HighRceDayVariant
    night_target: int
    value_zl: float
    deposit_zl: float
    cash_zl: float
    sold_kwh: float
    top_up_kwh: float
    wear_zl: float = 0.0
    sale_hours: tuple[int, ...] = ()
    # Short of full when T2 opens (charge-side kWh) and its value at T2.
    short_kwh: float = 0.0
    short_zl: float = 0.0
    # SoC when the afternoon top-up window opens (13:00): where T3 starts from.
    soc_at_t3: float = FULL_SOC

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VariantValue:
        return cls(
            key=HighRceDayVariant(data["key"]),
            night_target=int(data["night_target"]),
            value_zl=float(data["value_zl"]),
            deposit_zl=float(data["deposit_zl"]),
            cash_zl=float(data["cash_zl"]),
            sold_kwh=float(data["sold_kwh"]),
            top_up_kwh=float(data["top_up_kwh"]),
            wear_zl=float(data["wear_zl"]),
            sale_hours=tuple(int(h) for h in data["sale_hours"]),
            short_kwh=float(data["short_kwh"]),
            short_zl=float(data["short_zl"]),
            soc_at_t3=float(data["soc_at_t3"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key.value,
            "night_target": self.night_target,
            "value_zl": self.value_zl,
            "deposit_zl": self.deposit_zl,
            "cash_zl": self.cash_zl,
            "sold_kwh": self.sold_kwh,
            "top_up_kwh": self.top_up_kwh,
            "wear_zl": self.wear_zl,
            "sale_hours": list(self.sale_hours),
            "short_kwh": self.short_kwh,
            "short_zl": self.short_zl,
            "soc_at_t3": self.soc_at_t3,
        }
