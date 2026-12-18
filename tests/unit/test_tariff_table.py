"""The shipped tariff table is the single source of G13 rates.

Rates used to live twice: as a per-month table for settlement, and as three
hand-copied gross constants for the evening planner. Nothing checked that the
copies agreed, and a stale copy would be invisible — the dashboard would quote
one break-even while the planner acted on another. These tests hold the table
to being the only place a rate is written down.
"""

from datetime import date
import json
from pathlib import Path

from custom_components.smart_rce.deposit.domain.billing_month import BillingMonth
from custom_components.smart_rce.deposit.infrastructure.resources import load_tariff
from custom_components.smart_rce.tariff import VAT, Zone
from custom_components.smart_rce.tariff.table import covers, latest_month, rates_for

TABLE = Path("custom_components/smart_rce/tariff/tariff_table.json")


def _rows():
    return json.loads(TABLE.read_text(encoding="utf-8"))["months"]


def test_every_month_prices_all_three_zones():
    for row in _rows():
        for part in ("energy", "distribution"):
            missing = [z.value for z in Zone if z.value not in row[part]]
            assert not missing, f"{row['month']} {part} misses {missing}"


def test_months_are_unique_and_ordered_by_parsing():
    months = [row["month"] for row in _rows()]

    assert len(months) == len(set(months))
    assert all(len(m) == 7 and m[4] == "-" for m in months)


def test_marginal_cost_is_energy_plus_distribution_with_vat():
    row = max(_rows(), key=lambda r: r["month"])
    year, month = (int(part) for part in row["month"].split("-"))
    rates = rates_for(date(year, month, 1))

    for zone in Zone:
        expected = (row["energy"][zone.value] + row["distribution"][zone.value]) * VAT
        assert rates.marginal_cost(zone) == expected * 1000


def test_evening_peak_is_more_expensive_than_night():
    # The whole evening strategy rests on this ordering; a table that broke it
    # would quietly invert the planner's decisions rather than fail loudly.
    for row in _rows():
        year, month = (int(part) for part in row["month"].split("-"))
        rates = rates_for(date(year, month, 1))

        assert rates.marginal_cost(Zone.T2) > rates.marginal_cost(Zone.T1)
        assert rates.marginal_cost(Zone.T1) > rates.marginal_cost(Zone.T3)


def test_table_covers_a_month_it_has_rates_for():
    year, month = (int(part) for part in latest_month().split("-"))

    assert covers(date(year, month, 15))


def test_table_does_not_claim_to_cover_the_future():
    year, month = (int(part) for part in latest_month().split("-"))

    assert not covers(date(year + 1, month, 15))


def test_a_row_applies_until_the_next_one():
    # The table holds one row per tariff change: December 2026 is priced by the
    # 2026 tariff even though the 2027 row is already entered.
    december = rates_for(date(2026, 12, 31))
    january = rates_for(date(2027, 1, 1))

    assert december.distribution[Zone.T3] == 0.0827
    assert january.distribution[Zone.T3] == 0.0842


def test_a_day_before_the_table_gets_the_first_row():
    first = min(_rows(), key=lambda r: r["month"])

    assert rates_for(date(2020, 1, 1)).energy[Zone.T1] == first["energy"]["T1"]


def test_settlement_prices_every_month_including_gaps_between_rows():
    # Settlement asks for each month it replays. A month between two rows must
    # take the earlier row, not fail — and the G11 comparison must not vanish.
    tariff = load_tariff()
    first = BillingMonth.parse(min(r["month"] for r in _rows()))
    month = first
    while month <= BillingMonth(2027, 12):
        assert tariff.for_month(month) is not None
        assert tariff.flat_for_month(month) is not None
        month = month.next()


def test_settlement_takes_the_earlier_row_inside_a_gap():
    tariff = load_tariff()

    assert tariff.for_month(BillingMonth(2026, 12)).distribution[Zone.T1] == 0.2638
    assert tariff.for_month(BillingMonth(2027, 1)).distribution[Zone.T1] == 0.2539
