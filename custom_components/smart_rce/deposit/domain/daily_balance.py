"""The deposit balance at the end of each measured day.

The ledger settles whole months, so the only balance it knows is a month-end one.
A day's balance answers "what would the account hold if the month were closed
right after this day": the month is settled on a copy of the ledger with what
the month earned and cost up to that day. Using `settle` itself rather than a
formula of its own means every rule of the account applies by construction —
the M+1 lag (a month's own deposit cannot pay its own bill), FIFO consumption,
the floor at zero with the rest paid in cash (every winter until March 2026),
and expiry, which shows up as a step on the month's first day.

The last day of a month therefore lands exactly on that month's settled
balance, and the series is continuous across month boundaries.

Day figures are measured by the meter; the month figures the ledger settles
are sometimes not — the months seeded from invoices carry invoice volumes,
which differ from the hourly meter data by a few tens of groszy. Each month's
days are scaled by one factor per side (`month / sum of days`) so they add up
to what the ledger settled. Scaling keeps the shape of the month; putting the
whole difference on the last day would draw a step that never happened.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from .deposit_ledger import DepositLedger

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence
    import datetime

    from .billing_month import BillingMonth


def end_of_day_balances(
    months: Iterable[MonthOfDays], since: datetime.date
) -> tuple[DayBalance, ...]:
    """Replay the account month by month, reporting each day from `since` on.

    `months` must be every month the ledger knows, oldest first — the closed
    ones and then the open ones — because the balance on any day depends on
    everything settled before it. Months before `since` only advance the ledger.
    """
    ledger = DepositLedger()
    balances: list[DayBalance] = []
    for month in months:
        balances.extend(_days_of(ledger, month, since))
        ledger.settle(month.month, month.earned, month.energy_cost)
    return tuple(balances)


def _days_of(
    ledger: DepositLedger, month: MonthOfDays, since: datetime.date
) -> Iterator[DayBalance]:
    """Settle the month on a copy after each of its days."""
    earned = _scaled([day.earned for day in month.days], month.earned)
    cost = _scaled([day.energy_cost for day in month.days], month.energy_cost)
    earned_so_far = cost_so_far = 0.0
    for day, day_earned, day_cost in zip(month.days, earned, cost, strict=True):
        earned_so_far += day_earned
        cost_so_far += day_cost
        if day.day < since:
            continue
        settled = ledger.copy().settle(month.month, earned_so_far, cost_so_far)
        yield DayBalance(day=day.day, balance=settled.balance)


def _scaled(values: Sequence[float], total: float) -> list[float]:
    """Make `values` add up to `total`, keeping their proportions.

    Days that measured nothing cannot be scaled, so the whole total goes to the
    last day — the month still closes on the settled figure.
    """
    measured = sum(values)
    if measured > 0:
        return [value * total / measured for value in values]
    return [0.0] * (len(values) - 1) + [total] if values else []


@dataclass(frozen=True)
class MonthOfDays:
    """One month as the ledger settles it, with the days it is made of.

    `days` may be empty for a month nobody needs day by day; it is then only
    settled, to carry the balance forward.
    """

    month: BillingMonth
    earned: float
    energy_cost: float
    days: tuple[DayFigures, ...] = ()


@dataclass(frozen=True)
class DayFigures:
    """What one day added to its month's settlement."""

    day: datetime.date
    earned: float
    energy_cost: float


@dataclass(frozen=True)
class DayBalance:
    """The deposit balance at the end of one day."""

    day: datetime.date
    balance: float
