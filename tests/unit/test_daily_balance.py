"""End-of-day deposit balance — the series behind the deposit history chart."""

import datetime

from custom_components.smart_rce.deposit import websocket_api
from custom_components.smart_rce.deposit.application.deposit_service import (
    DepositService,
)
from custom_components.smart_rce.deposit.application.refresh_service import (
    DepositRefreshService,
)
from custom_components.smart_rce.deposit.domain.billing_month import BillingMonth
from custom_components.smart_rce.deposit.domain.daily_balance import (
    DayFigures,
    MonthOfDays,
    end_of_day_balances,
)
from custom_components.smart_rce.deposit.domain.deposit_ledger import DepositLedger
from custom_components.smart_rce.deposit.domain.hourly_history import (
    MonthlyHours,
    PricedHour,
)
from custom_components.smart_rce.deposit.domain.meter_reading import HourReading
from custom_components.smart_rce.deposit.domain.reference_year import MonthRecord
from custom_components.smart_rce.deposit.domain.settlement_history import (
    DayRecord,
    SettlementHistory,
)
from custom_components.smart_rce.deposit.domain.tariff import Tariff
from custom_components.smart_rce.tariff import Zone, ZoneRates
import pytest

_D = datetime.date


def _month(year: int, month: int, earned: float, cost: float, *days) -> MonthOfDays:
    return MonthOfDays(BillingMonth(year, month), earned, cost, tuple(days))


def _day(year: int, month: int, day: int, earned: float, cost: float) -> DayFigures:
    return DayFigures(_D(year, month, day), earned, cost)


class TestEndOfDayBalances:
    def test_the_last_day_of_a_month_lands_on_its_settled_balance(self):
        """Even when the days miss the month — invoice volumes vs the meter."""
        months = [
            _month(2026, 1, 100.0, 0.0),
            _month(
                2026,
                2,
                60.0,
                30.0,
                _day(2026, 2, 1, 20.0, 10.0),
                _day(2026, 2, 2, 39.0, 19.0),
            ),
        ]
        ledger = DepositLedger()
        for month in months:
            settled = ledger.settle(month.month, month.earned, month.energy_cost)

        balances = end_of_day_balances(months, _D(2026, 1, 1))

        assert balances[-1].day == _D(2026, 2, 2)
        assert balances[-1].balance == pytest.approx(settled.balance)

    def test_the_balance_stops_at_zero_when_the_bill_outgrows_it(self):
        """Winter until March 2026: what the deposit cannot pay is paid in cash."""
        months = [
            _month(2026, 1, 50.0, 0.0),
            _month(
                2026,
                2,
                30.0,
                120.0,
                *(_day(2026, 2, d, 10.0, 40.0) for d in (1, 2, 3)),
            ),
        ]

        balances = end_of_day_balances(months, _D(2026, 2, 1))

        assert [b.balance for b in balances] == pytest.approx([20.0, 20.0, 30.0])

    def test_a_month_cannot_pay_its_own_bill(self):
        """The M+1 lag — adding earned minus cost would have said 50 - 80 + 20."""
        months = [
            _month(2026, 1, 50.0, 0.0),
            _month(
                2026,
                2,
                20.0,
                80.0,
                _day(2026, 2, 1, 10.0, 40.0),
                _day(2026, 2, 2, 10.0, 40.0),
            ),
        ]

        balances = end_of_day_balances(months, _D(2026, 2, 1))

        assert balances[-1].balance == pytest.approx(20.0)

    def test_expiry_is_a_step_on_the_first_day_of_the_month(self):
        months = [_month(2025, 1, 200.0, 0.0)]
        months += [_month(2025, m, 0.0, 0.0) for m in range(2, 12)]
        months += [
            _month(2025, 12, 0.0, 0.0, _day(2025, 12, 31, 0.0, 0.0)),
            _month(2026, 1, 0.0, 0.0, _day(2026, 1, 1, 0.0, 0.0)),
        ]

        balances = end_of_day_balances(months, _D(2025, 12, 1))

        assert [b.balance for b in balances] == pytest.approx([200.0, 0.0])

    def test_days_before_since_count_but_are_not_reported(self):
        months = [
            _month(2026, 1, 100.0, 0.0),
            _month(
                2026,
                2,
                30.0,
                0.0,
                _day(2026, 2, 1, 10.0, 0.0),
                _day(2026, 2, 2, 20.0, 0.0),
            ),
        ]

        balances = end_of_day_balances(months, _D(2026, 2, 2))

        assert [(b.day, b.balance) for b in balances] == [(_D(2026, 2, 2), 130.0)]

    def test_a_month_whose_days_measured_nothing_still_closes_on_its_total(self):
        months = [
            _month(
                2026,
                2,
                12.0,
                0.0,
                _day(2026, 2, 1, 0.0, 0.0),
                _day(2026, 2, 2, 0.0, 0.0),
            )
        ]

        balances = end_of_day_balances(months, _D(2026, 2, 1))

        assert [b.balance for b in balances] == pytest.approx([0.0, 12.0])


_RATES = ZoneRates(
    energy=dict.fromkeys(Zone, 0.5), distribution=dict.fromkeys(Zone, 0.1)
)
_TARIFF = Tariff({BillingMonth(2024, 1): _RATES})


def _record(month: BillingMonth, earned: float, kwh: float) -> MonthRecord:
    return MonthRecord(
        month=month,
        exported_kwh=10.0,
        deposit_earned=earned,
        import_kwh={Zone.T1: 0.0, Zone.T2: 0.0, Zone.T3: kwh},
    )


def _day_record(day: datetime.date, earned: float, kwh: float) -> DayRecord:
    return DayRecord(
        day=day,
        exported_kwh=1.0,
        deposit_earned=earned,
        import_kwh={Zone.T1: 0.0, Zone.T2: 0.0, Zone.T3: kwh},
    )


def _year_ending_with(*records: MonthRecord) -> list[MonthRecord]:
    """Pad with empty months to the twelve the projection needs."""
    newest = records[-1].month
    given = {record.month: record for record in records}
    return [
        given.get(newest.shifted(-back), _record(newest.shifted(-back), 0.0, 0.0))
        for back in range(11, -1, -1)
    ]


def _history_with_open_days(*days: DayRecord) -> SettlementHistory:
    history = SettlementHistory(
        _year_ending_with(
            _record(BillingMonth(2026, 9), 300.0, 100.0),
            _record(BillingMonth(2026, 10), 200.0, 100.0),
        ),
        last_data_day=_D(2026, 10, 31),
    )
    history.add_days(days)
    return history


class TestDepositServiceSeries:
    def test_the_last_point_is_the_running_balance(self):
        """Two open months at once — the first week of November."""
        history = _history_with_open_days(
            *(_day_record(_D(2026, 11, d), 5.0, 20.0) for d in range(1, 31)),
            *(_day_record(_D(2026, 12, d), 4.0, 15.0) for d in (1, 2, 3)),
        )
        service = DepositService(_TARIFF, history)

        balances = service.end_of_day_balances({}, _D(2026, 11, 1))

        assert len(service.report.open_months) == 2
        assert balances[-1].day == _D(2026, 12, 3)
        assert balances[-1].balance == pytest.approx(service.report.balance_running)

    def test_a_closed_month_ends_on_its_settlement(self):
        history = _history_with_open_days()
        october = BillingMonth(2026, 10)
        closed_days = {
            october: [
                _day_record(_D(2026, 10, d), 200.0 / 31, 100.0 / 31)
                for d in range(1, 32)
            ]
        }
        service = DepositService(_TARIFF, history)

        balances = service.end_of_day_balances(closed_days, _D(2026, 10, 1))

        assert balances[-1].day == _D(2026, 10, 31)
        assert balances[-1].balance == pytest.approx(service.report.history[-1].balance)

    def test_the_running_balance_never_goes_below_zero(self):
        """It used to add earned minus cost, which a winter bill drives negative."""
        history = SettlementHistory(
            _year_ending_with(_record(BillingMonth(2026, 10), 10.0, 0.0)),
            last_data_day=_D(2026, 10, 31),
        )
        history.add_days([_day_record(_D(2026, 11, 1), 3.0, 200.0)])

        report = DepositService(_TARIFF, history).report

        assert report.balance_running == pytest.approx(3.0)
        assert report.open_months[-1].balance == pytest.approx(3.0)


class _Repository:
    def __init__(self, history: SettlementHistory) -> None:
        self.history = history

    async def persist(self) -> None:
        pass


class _Archive:
    def __init__(self, days: dict) -> None:
        self.days = dict(days)

    async def async_record(self, days) -> None:
        self.days.update(days)

    async def async_month(self, month: BillingMonth) -> MonthlyHours:
        return MonthlyHours(
            month,
            {
                day: hours
                for day, hours in self.days.items()
                if (day.year, day.month) == (month.year, month.month)
            },
        )


class _Meter:
    def __init__(self) -> None:
        self.calls: list = []

    async def async_readings_for(self, start, end):
        self.calls.append((start, end))
        return {
            start + datetime.timedelta(days=offset): {
                12: HourReading(exported_kwh=2.0, imported_kwh=0.0),
                3: HourReading(exported_kwh=0.0, imported_kwh=1.0),
            }
            for offset in range((end - start).days + 1)
        }


class _Prices:
    async def async_prices_for(self, day):
        return {12: 500.0}


_ARCHIVED_HOURS = {
    12: PricedHour(exported_kwh=2.0, imported_kwh=0.0, price_pln_mwh=500.0),
    3: PricedHour(exported_kwh=0.0, imported_kwh=1.0, price_pln_mwh=500.0),
}


def _refresh(archive: _Archive, history: SettlementHistory) -> DepositRefreshService:
    return DepositRefreshService(
        _Repository(history), _Prices(), _Meter(), archive, on_updated=lambda: None
    )


def _june_history() -> SettlementHistory:
    return SettlementHistory(
        [_record(BillingMonth(2026, 6), 1.0, 1.0)], last_data_day=_D(2026, 11, 30)
    )


class TestRefetchDays:
    async def test_a_missing_day_completes_the_archive_and_re_sums_its_month(self):
        """30.06.2026: missing from the archive and from the closed June alike."""
        archive = _Archive({_D(2026, 6, d): _ARCHIVED_HOURS for d in range(1, 30)})
        history = _june_history()
        refresh = _refresh(archive, history)

        outcome = await refresh.async_refetch_days([_D(2026, 6, 30)])

        assert _D(2026, 6, 30) in archive.days
        june = history.months[0]
        assert june.exported_kwh == pytest.approx(60.0)
        assert "month re-summed" in outcome[_D(2026, 6, 30)]
        assert history.last_meter_call is None  # the daily run must still read

    async def test_a_month_with_other_gaps_is_left_alone(self):
        archive = _Archive({_D(2026, 6, d): _ARCHIVED_HOURS for d in range(1, 20)})
        history = _june_history()

        outcome = await _refresh(archive, history).async_refetch_days([_D(2026, 6, 30)])

        assert history.months[0].exported_kwh == pytest.approx(10.0)
        assert "20/30 days" in outcome[_D(2026, 6, 30)]


def test_the_refetch_command_hands_the_service_real_dates():
    """vol.Date() validated the text and passed it on as text; the meter failed."""
    msg = websocket_api._handle_refetch._ws_schema(
        {"id": 1, "type": websocket_api.REFETCH_COMMAND, "days": ["2026-06-30"]}
    )

    assert msg["days"] == [_D(2026, 6, 30)]
