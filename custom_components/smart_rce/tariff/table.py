"""Loads the shipped tariff table and answers what a kWh costs on a given day.

The planners need one thing from the tariff — the gross cost of drawing a kWh
in a given zone — and need it without knowing about billing months or
settlement. This is that view. A row applies from its month until the next
row, so a new tariff is entered once, ahead of time, and takes effect on its
own on the first of the month it names.
"""

from __future__ import annotations

from datetime import date
from functools import lru_cache
import json
from pathlib import Path
from typing import Any, Final

from .rates import Zone, ZoneRates

_TABLE: Final = Path(__file__).parent / "tariff_table.json"


def rates_for(day: date) -> ZoneRates:
    """Rates in force on `day`: the latest row not after its month.

    A day before the first row gets the first row — the table starts with the
    installation, nothing earlier is ever priced.
    """
    month = _month_key(day)
    rows = _rows()
    row = next((r for r in reversed(rows) if r["month"] <= month), rows[0])
    return ZoneRates(
        energy={zone: row["energy"][zone.value] for zone in Zone},
        distribution={zone: row["distribution"][zone.value] for zone in Zone},
    )


def latest_month() -> str:
    """`YYYY-MM` of the most recent row — the last tariff entered."""
    return str(_rows()[-1]["month"])


def covers(day: date) -> bool:
    """Tell whether the table has rates published for `day`'s month or later.

    False means the shipped table predates the day being priced, so the rates
    in use are stale — which happens every January until a new URE decision is
    entered.
    """
    return latest_month() >= _month_key(day)


def warm_cache() -> None:
    """Read the table into the cache. Blocking — call it from an executor."""
    _rows()


@lru_cache(maxsize=1)
def _rows() -> tuple[dict[str, Any], ...]:
    """Table rows sorted by month, read once — a tariff changes yearly at most."""
    rows = json.loads(_TABLE.read_text(encoding="utf-8"))["months"]
    return tuple(sorted(rows, key=lambda r: r["month"]))


def _month_key(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"
