"""Turning a metered day into a settled DayRecord.

Two rules meet here, both of which the bill applies hour by hour: exported energy
is worth `RCE[h] x coefficient`, and imported energy lands in the tariff zone of
the hour it arrived in. Doing it per hour is not an optimisation — a daily average
would misprice both sides, because export concentrates in the evening peak and
import in the cheap night.
"""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING, Final

from ...tariff import Zone, zone_for
from .billing_month import BillingMonth
from .meter_reading import HourReading
from .settlement_history import DayRecord
from .settlement_regime import deposit_coefficient

if TYPE_CHECKING:
    from collections.abc import Mapping

    from .hourly_history import PricedHour

_PLN_PER_MWH: Final = 1000.0


def value_day(
    day: datetime.date,
    readings: Mapping[int, HourReading],
    prices: Mapping[int, float],
) -> DayRecord:
    """Value one metered day. Hours without a price contribute no deposit."""
    coefficient = deposit_coefficient(BillingMonth(day.year, day.month))
    exported = 0.0
    earned = 0.0
    imported: dict[Zone, float] = dict.fromkeys(Zone, 0.0)
    for hour, reading in readings.items():
        exported += reading.exported_kwh
        price = prices.get(hour)
        if price is not None:
            earned += reading.exported_kwh * price / _PLN_PER_MWH * coefficient
        zone = zone_for(datetime.datetime.combine(day, datetime.time(hour=hour)))
        imported[zone] += reading.imported_kwh
    return DayRecord(
        day=day,
        exported_kwh=exported,
        deposit_earned=earned,
        import_kwh=imported,
    )


def value_archived_day(
    day: datetime.date, hours: Mapping[int, PricedHour]
) -> DayRecord:
    """Value a day from the hour archive, which keeps each hour's price alongside.

    `day` is the date the day is valued as — usually the date it was measured,
    but a reference day stands in for the same date a year later, and zones and
    the coefficient must come from that calendar.
    """
    readings = {
        hour: HourReading(
            exported_kwh=priced.exported_kwh, imported_kwh=priced.imported_kwh
        )
        for hour, priced in hours.items()
    }
    prices = {
        hour: priced.price_pln_mwh
        for hour, priced in hours.items()
        if priced.price_pln_mwh is not None
    }
    return value_day(day, readings, prices)
