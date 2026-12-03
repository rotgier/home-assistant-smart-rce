"""DepositService — rebuilds the settled ledger and everything derived from it.

Derives the whole picture from `SettlementHistory` on every recalculation, so
there is exactly one place where "what actually happened" lives and no chance of
the report drifting from it. `recalculate()` is what the daily refresh calls once
it has appended new days.
"""

from __future__ import annotations

import datetime
import logging
from typing import TYPE_CHECKING, Final

from ...tariff import Zone
from ..domain.billing_month import BillingMonth
from ..domain.daily_balance import (
    DayBalance,
    DayFigures,
    MonthOfDays,
    end_of_day_balances,
)
from ..domain.deposit_ledger import DepositLedger, MonthSettlement
from ..domain.market_price import MonthlyMarketPrices
from ..domain.projection import DepositProjection
from ..domain.reference_year import MonthRecord, ReferenceYear
from ..domain.savings import LegacyMonth, compute_savings
from ..domain.settlement_history import DayRecord, SettlementHistory, sum_days
from ..domain.tariff import Tariff
from .report import DepositReport, MonthlyVolumes, OpenMonth

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from ..domain.export_origin import ExportOrigin

_PLN_PER_MWH: Final = 1000.0

_LOGGER = logging.getLogger(__name__)


class DepositService:
    """Owns the current `DepositReport`."""

    # Consumption is assumed slightly above the realised year — the projection
    # should not read as optimistic. Prices are held flat: guessing a tariff is
    # worse than showing what today's tariff implies, and a rise works in our
    # favour anyway (it enlarges the capacity that absorbs the deposit).
    _CONSUMPTION_FACTOR: Final = 1.04
    _PRICE_FACTOR: Final = 1.00
    # How far a month's days may miss the month before it is worth a warning.
    _DRIFT_WARNING_PLN: Final = 1.0

    def __init__(
        self,
        tariff: Tariff,
        history: SettlementHistory,
        *,
        legacy: Mapping[BillingMonth, LegacyMonth] | None = None,
        monthly_prices: MonthlyMarketPrices | None = None,
        seed_production: Mapping[BillingMonth, float] | None = None,
        consumption_factor: float = _CONSUMPTION_FACTOR,
        price_factor: float = _PRICE_FACTOR,
    ) -> None:
        self._tariff = tariff
        self._history = history
        self._legacy = dict(legacy or {})
        self._shipped_prices = monthly_prices or MonthlyMarketPrices()
        self._monthly_prices = self._shipped_prices
        self._seed_production = dict(seed_production or {})
        self._measured_production: dict[BillingMonth, float] = {}
        self._last_year_days: dict[datetime.date, DayRecord] = {}
        self._self_consumption: dict[BillingMonth, Mapping[Zone, float]] = {}
        self._export_origin: dict[BillingMonth, ExportOrigin] = {}
        self._consumption_factor = consumption_factor
        self._price_factor = price_factor
        self._report = self._build()
        self._listeners: list[Callable[[], None]] = []

    @property
    def report(self) -> DepositReport:
        return self._report

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Subscribe to recalculations. Returns an unsubscribe callable."""
        self._listeners.append(listener)

        def _unsubscribe() -> None:
            self._listeners.remove(listener)

        return _unsubscribe

    def update_market_prices(self, prices: Mapping[BillingMonth, float]) -> None:
        """Layer prices published since the table was shipped, and rebuild."""
        self._monthly_prices = self._shipped_prices.merged_with(prices)
        self.recalculate()

    def update_last_year_days(self, days: Mapping[datetime.date, DayRecord]) -> None:
        """Supply last year's days, re-dated to this year, and rebuild.

        They fill the part of the current month that has not happened yet, so the
        reference year stops inventing it. Keyed by the date they stand in for.
        """
        self._last_year_days = dict(days)
        self.recalculate()

    def update_production(self, by_month: Mapping[BillingMonth, float]) -> None:
        """Replace the measured PV production and rebuild.

        Measured months win over the seed, which only covers the era before the
        recorder existed.
        """
        self._measured_production = dict(by_month)
        self.recalculate()

    def update_self_consumption(
        self, by_month: Mapping[BillingMonth, Mapping[Zone, float]]
    ) -> None:
        """Replace the measured self-consumption volumes and rebuild."""
        self._self_consumption = dict(by_month)
        self.recalculate()

    def update_export_origin(
        self, by_month: Mapping[BillingMonth, ExportOrigin]
    ) -> None:
        """Replace the PV / battery split of recent months and rebuild."""
        self._export_origin = dict(by_month)
        self.recalculate()

    def recalculate(self) -> None:
        """Rebuild the snapshot and wake the entities reading it."""
        self._report = self._build()
        for listener in list(self._listeners):
            listener()

    def end_of_day_balances(
        self,
        closed_days: Mapping[BillingMonth, Sequence[DayRecord]],
        since: datetime.date,
    ) -> tuple[DayBalance, ...]:
        """Return the deposit balance at the end of every measured day from `since`.

        Open months bring their own days; closed months have rolled theirs up, so
        those come in from outside — the hour archive. A closed month handed in
        without days is only settled, which is all a month before `since` needs.
        """
        months = [
            self._month_of_days(record, closed_days.get(record.month, ()))
            for record in self._history.months
        ] + [
            self._month_of_days(record, self._history.days_in(record.month))
            for record in self._history.open_months
        ]
        return end_of_day_balances(months, since)

    def _month_of_days(
        self, record: MonthRecord, days: Sequence[DayRecord]
    ) -> MonthOfDays:
        rates = self._tariff.for_month(record.month)
        figures = tuple(
            DayFigures(
                day=day.day,
                earned=day.deposit_earned,
                energy_cost=rates.energy_cost(day.import_kwh),
            )
            for day in sorted(days, key=lambda day: day.day)
        )
        month = MonthOfDays(
            month=record.month,
            earned=record.deposit_earned,
            energy_cost=self._energy_cost(record),
            days=figures,
        )
        if figures:
            self._warn_when_days_drift(month)
        return month

    @staticmethod
    def _warn_when_days_drift(month: MonthOfDays) -> None:
        """Say so when the days miss their month by more than invoice rounding.

        Months seeded from invoices differ from the meter by tens of groszy, and
        the daily series scales that away. A złoty or more means a day is missing
        or was re-read differently — the series still closes on the month, but
        the shape inside it is off.
        """
        earned = sum(day.earned for day in month.days)
        cost = sum(day.energy_cost for day in month.days)
        if (
            abs(earned - month.earned) > DepositService._DRIFT_WARNING_PLN
            or abs(cost - month.energy_cost) > DepositService._DRIFT_WARNING_PLN
        ):
            _LOGGER.warning(
                "Deposit: days of %s add up to earned %.2f / cost %.2f, the month "
                "settled %.2f / %.2f — %d day(s) measured",
                month.month,
                earned,
                cost,
                month.earned,
                month.energy_cost,
                len(month.days),
            )

    def _build(self) -> DepositReport:
        ledger, settled = self._replay()
        projection = DepositProjection(
            ReferenceYear.from_history(
                self._measured_year(), partial=self._reference_partial()
            ),
            self._tariff.latest,
            consumption_factor=self._consumption_factor,
            price_factor=self._price_factor,
        )
        last_settled = settled[-1].month
        open_months = self._open_months(ledger)
        return DepositReport(
            last_settled=last_settled,
            balance=ledger.balance,
            balance_running=open_months[-1].balance if open_months else ledger.balance,
            last_data_day=self._history.last_data_day,
            elapsed_days=self._history.elapsed_days,
            unsettled_days=len(self._history.unsettled_days),
            capacity=projection.capacity,
            oldest_tranche_age=ledger.oldest_tranche_age(last_settled),
            break_even_rce_net=self._tariff.latest.night_marginal_cost * _PLN_PER_MWH,
            history=settled,
            open_months=open_months,
            volumes=self._volumes(),
            winter=projection.winter(ledger, after=last_settled),
            expiry=projection.expiry(ledger, after=last_settled),
            savings=compute_savings(
                settled,
                {record.month: record.import_kwh for record in self._history.months},
                self._self_consumption,
                self._tariff,
                self._legacy,
            ),
            export_origin=dict(self._export_origin),
        )

    def _open_months(self, ledger: DepositLedger) -> tuple[OpenMonth, ...]:
        """Describe every month measured but not settled, balance running through.

        More than one whenever a month has ended but not yet finalised — the week
        in which its days can still come back from the meter. Every open month
        counts, not just the newest: counting only the newest dropped all of
        September from the running balance on 2026-10-02.

        Each is settled on a copy of the ledger, so the balance follows the
        account's own rules. Adding earned minus cost instead went below zero
        whenever a month's bill outgrew the balance, as it did every winter
        until March 2026 — the account stops at zero and the rest is cash.
        """
        running = ledger.copy()
        months: list[OpenMonth] = []
        for record in self._history.open_months:
            energy_cost = self._energy_cost(record)
            running.settle(record.month, record.deposit_earned, energy_cost)
            months.append(
                OpenMonth(
                    month=record.month,
                    elapsed_days=self._history.measured_days(record.month),
                    exported_kwh=record.exported_kwh,
                    earned=record.deposit_earned,
                    energy_cost=energy_cost,
                    balance=running.balance,
                )
            )
        return tuple(months)

    def _volumes(self) -> dict[BillingMonth, MonthlyVolumes]:
        """Join measured energy with the RCEm counterfactual, month by month."""
        production = {**self._seed_production, **self._measured_production}
        return {
            record.month: MonthlyVolumes(
                exported_kwh=record.exported_kwh,
                import_kwh=record.total_import_kwh,
                production_kwh=production.get(record.month),
                deposit_at_monthly_price=self._monthly_prices.deposit_for(
                    record.month, record.exported_kwh
                ),
            )
            for record in self._history.months
        }

    def _measured_year(self) -> list[MonthRecord]:
        """Return closed months plus those that ended but have not settled yet.

        A month settles a week after it ends, and for that week the projection
        used to fall back to its counterpart a year earlier — forecasting a month
        that had already happened, from worse data, while the real one sat in the
        store. On 2026-10-03 September was projected at 355,5 kWh (September 2025)
        with the measured September 2026 at 551,6 kWh.

        The newest open month is left out: it is still being written, and
        `_reference_partial` composes it day by day instead.
        """
        return self._history.months + list(self._history.open_months[:-1])

    def _reference_partial(self) -> MonthRecord | None:
        """Build the current month whole: days that happened, plus days that have not.

        The reference year needs full months, and the current one is half-written.
        Days already measured come from this year; the rest are the very same dates
        a year ago, taken as they were — not a month total spread evenly over them.

        Spreading was the first idea and the measurements killed it: within one
        month the shape is set by weather, not by the calendar. October 2024 put
        63% of its export in the second half, November 2025 put 76% in the first.
        No scaling reproduces that; the actual days do.

        Scaling the whole month up from the days so far — what this did until
        2026-10-03 — was worse still. Two sunny days of October became 676 kWh,
        three times the real October before it, and the winter trough jumped with it.
        """
        partial = self._history.partial
        if partial is None:
            return None
        month = partial.month
        measured = {record.day.day: record for record in self._history.days_in(month)}
        composed = [
            measured.get(number)
            or self._last_year_days.get(datetime.date(month.year, month.month, number))
            for number in range(1, month.days + 1)
        ]
        present = [record for record in composed if record is not None]
        return sum_days(month, present) if present else None

    def _replay(self) -> tuple[DepositLedger, tuple[MonthSettlement, ...]]:
        """Settle every closed month in order — reproduces the invoiced history."""
        ledger = DepositLedger()
        settled = [
            ledger.settle(
                record.month, record.deposit_earned, self._energy_cost(record)
            )
            for record in self._history.months
        ]
        return ledger, tuple(settled)

    def _energy_cost(self, record: MonthRecord) -> float:
        return self._tariff.for_month(record.month).energy_cost(record.import_kwh)
