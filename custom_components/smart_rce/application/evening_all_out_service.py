"""EveningAllOutService — gathers what the evening all-out valuation needs.

The evening planner (`EveningPlan`) decides between its ladder and emptying
the battery in the dearest pair of T2 hours (`EveningAllOutChoice`, user's
decision 14.12.2026). This service builds that decision's inputs for the
planned evening: the house's hourly draw (Live Soft profile, p60 consumption
of earlier days of the same kind), RCE and the zones' purchase prices, and
the battery level expected when T2 opens.

The level when T2 opens is a projection, not the 100% the afternoon charge
aims at: after a T3 sale the battery starts from the sale's floor, and a cold
battery charges at 7 A (~2 kWh an hour, `Ems.pace_charge_kwh_per_h`), which
CHARGE_AFTERNOON may not finish by 16:00. For tomorrow's evening the
afternoon starts from the floor (the T1 reserve is spent by then). The plan
is revisited at 15:55 (`EveningPlanScheduler`), when the projection is
nearly the reading itself.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, time
from typing import TYPE_CHECKING, Final

from ..domain.battery_schedule import SlotKind
from ..domain.charge_curve import kwh_per_pp, kwh_to_full, pp_below_full
from ..domain.evening_all_out import EveningAllOutInputs, EveningHour
from ..tariff.rates import VAT, Zone
from ..tariff.table import latest_rates
from ..tariff.zones import evening_peak, zone_for

if TYPE_CHECKING:
    from ..domain.pv_surplus import SurplusProfile
    from ..domain.rce import RceDayPrices
    from .ems import Ems
    from .pv_surplus_service import PvSurplusService

_FLOOR: Final[float] = 10.0
_FULL: Final[float] = 100.0
# Battery power without a BMS limit (`high_rce_day_choice.MAX_KWH_PER_H`).
_FULL_PACE_KWH_PER_H: Final[float] = 5.0


class EveningAllOutService:
    """Application service. HASS-unaware."""

    def __init__(
        self,
        ems: Ems,
        pv_surplus: PvSurplusService,
        now: Callable[[], datetime],
    ) -> None:
        self._ems = ems
        self._pv_surplus = pv_surplus
        self._now = now

    def inputs_for(
        self, prices: RceDayPrices, *, tomorrow: bool
    ) -> EveningAllOutInputs | None:
        """`prices.day`'s inputs, or None while the forecast or the SoC is missing."""
        day = prices.day
        if len(prices.hour_price) != 24:
            return None  # DST day: positional hours do not line up
        profile = self._pv_surplus.live_soft_profile(day, tomorrow=tomorrow)
        state = self._ems.last_input_state
        soc = state.battery_soc if state is not None else None
        if profile is None or soc is None:
            return None
        now = self._now()
        rates = latest_rates()
        hours = tuple(
            EveningHour(
                deficit_kwh=profile.deficit(h * 60, (h + 1) * 60),
                rce_gross=prices.gross_at(h) / 1000,
                buy_energy=rates.energy[zone] * VAT,
                buy_distribution=rates.distribution[zone] * VAT,
            )
            for h in range(24)
            for zone in (zone_for(datetime.combine(day, time(h), tzinfo=now.tzinfo)),)
        )
        return EveningAllOutInputs(
            hours=hours,
            soc=self._soc_at_t2(day, profile, soc, now, tomorrow=tomorrow),
            residual_value=(rates.energy[Zone.T3] + rates.distribution[Zone.T3]) * VAT,
        )

    def _soc_at_t2(
        self,
        day: date,
        profile: SurplusProfile,
        soc: float,
        now: datetime,
        *,
        tomorrow: bool,
    ) -> float:
        """Project the battery to the start of T2 (see the module doc)."""
        t2_start = evening_peak(day).start * 60
        schedule = self._ems.battery_schedule_service
        charge = schedule.slot("today", SlotKind.CHARGE_AFTERNOON)
        charge_start = charge.start.hour * 60 + charge.start.minute
        if tomorrow:
            level, start = _FLOOR, charge_start
        else:
            minute = now.hour * 60 + now.minute
            if minute >= t2_start:
                return soc
            level, start = soc, max(minute, charge_start)
            if minute < charge_start:
                level = max(
                    _FLOOR,
                    soc - profile.deficit(minute, charge_start) / kwh_per_pp(soc),
                )
        sale = schedule.t3_peak_for(day)
        if sale is not None and not sale.cut and (sale.sell_hour + 1) * 60 > start:
            level, start = float(sale.target), (sale.sell_hour + 1) * 60
        if not charge.enabled or level >= charge.target_soc:
            return level
        pace = self._ems.pace_charge_kwh_per_h or _FULL_PACE_KWH_PER_H
        bought = pace * max(0, t2_start - start) / 60
        left = kwh_to_full(level) - bought
        reached = _FULL if left <= 0 else _FULL - pp_below_full(left)
        return min(charge.target_soc, max(level, reached))
