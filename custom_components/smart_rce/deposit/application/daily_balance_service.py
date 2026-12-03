"""DailyBalanceService — the deposit balance, day by day, for the history chart.

The running-balance sensor is a state, updated when a refresh lands — at 12:15,
for data about yesterday, and a day later still whenever TAURON has not balanced
yesterday yet. A chart of that sensor puts every change on the day it was
computed and averages it into the day before as well. This publishes the same
balance against the day the data describes instead.

The whole series is rebuilt on every run rather than appended to: the refresh
re-reads a trailing week, months close a week late, and an invoice can replace a
month. Recomputing a year of days is cheap; tracking which days a change touched
is not.
"""

from __future__ import annotations

import datetime
import logging
from typing import TYPE_CHECKING, Final

from ..domain.billing_month import BillingMonth
from ..domain.day_valuation import value_archived_day

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from ..domain.daily_balance import DayBalance
    from ..domain.settlement_history import DayRecord
    from ..infrastructure.hour_archive import HourArchive
    from .deposit_service import DepositService

_LOGGER = logging.getLogger(__name__)


class DailyBalanceService:
    """Rebuilds and publishes the end-of-day deposit balance."""

    # The user asked for the year the chart starts being read in. Earlier is a
    # matter of moving this date: the archive reaches back to November 2023.
    _SINCE: Final = datetime.date(2026, 1, 1)

    def __init__(
        self,
        archive: HourArchive,
        deposit: DepositService,
        publish: Callable[[Iterable[DayBalance]], None],
    ) -> None:
        self._archive = archive
        self._deposit = deposit
        self._publish = publish

    async def async_publish(self, today: datetime.date) -> None:
        """Rebuild the series from `_SINCE` to the newest settled day and publish it."""
        closed_days = await self._archived_days(today)
        balances = self._deposit.end_of_day_balances(closed_days, self._SINCE)
        self._publish(balances)
        _LOGGER.debug(
            "DailyBalance: published %d day(s), %s",
            len(balances),
            f"last {balances[-1].day} = {balances[-1].balance:.2f}"
            if balances
            else "nothing to publish",
        )

    async def _archived_days(
        self, today: datetime.date
    ) -> dict[BillingMonth, list[DayRecord]]:
        """Value every archived day from `_SINCE` to this month, month by month.

        Open months are read too and simply not used — the deposit service takes
        their days from the history, which is where a re-read lands first.
        """
        month = BillingMonth(self._SINCE.year, self._SINCE.month)
        last = BillingMonth(today.year, today.month)
        days: dict[BillingMonth, list[DayRecord]] = {}
        while month <= last:
            stored = await self._archive.async_month(month)
            days[month] = [
                value_archived_day(day, hours) for day, hours in stored.days.items()
            ]
            month = month.next()
        return days
