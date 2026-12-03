"""DepositBalanceStatistics — the end-of-day balance as an external statistic.

One statistic, `smart_rce:deposit_balance_by_day`, one row per day: start = the
day's local midnight, state = mean = min = max = the balance at the END of that
day. `statistics-graph` with `period: day` reduces a day to the mean of its rows,
so a single row is the day's value, DST days included.

Importing rewrites a row with the same start but never deletes one, so the row
layout is fixed for good: one row per day at midnight. A day that later drops
out of the series (it never has so far) would keep its last value.
"""

from __future__ import annotations

from datetime import datetime, time
from typing import TYPE_CHECKING, Final

from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.core import callback

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from datetime import tzinfo

    from homeassistant.core import HomeAssistant

    from ..domain.daily_balance import DayBalance

SOURCE: Final = "smart_rce"
STATISTIC_ID: Final = f"{SOURCE}:deposit_balance_by_day"


class DepositBalanceStatistics:
    """Writes the end-of-day deposit balance as a daily external statistic."""

    def __init__(self, hass: HomeAssistant, tz: Callable[[], tzinfo]) -> None:
        self._hass = hass
        self._tz = tz

    @callback
    def publish(self, balances: Iterable[DayBalance]) -> None:
        """Write (or rewrite) one row per day."""
        tz = self._tz()
        rows = [
            self._row(datetime.combine(balance.day, time(0), tz), balance.balance)
            for balance in balances
        ]
        if not rows:
            return
        async_add_external_statistics(
            self._hass,
            StatisticMetaData(
                source=SOURCE,
                statistic_id=STATISTIC_ID,
                name="Deposit balance at end of day",
                unit_of_measurement="PLN",
                unit_class=None,
                mean_type=StatisticMeanType.ARITHMETIC,
                has_sum=False,
            ),
            rows,
        )

    @staticmethod
    def _row(start: datetime, value: float) -> StatisticData:
        number = round(value, 2)
        return StatisticData(
            start=start, state=number, mean=number, min=number, max=number
        )
