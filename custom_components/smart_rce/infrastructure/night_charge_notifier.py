"""Reports the workday night charge to Telegram: a preview and the latched decision.

21:06 (after the evening plan's 21:05 run) — tomorrow's morning, as planned so
far; 04:01 (the high-RCE-day choice latched at the night window's start) —
today's, as it will run. Text only, no call (user's decision 19.11.2026).

No line may begin with "start" — CallMeBot's firewall answers 403 (see
`charge_start_shift_notifier`).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback

from ..domain.battery_schedule import MorningDischargeBranch
from ..domain.high_rce_day_choice import (
    MIN_ADVANTAGE_ZL,
    HighRceDayChoice,
    HighRceDayVariant,
)
from .battery_schedule_notifier import NOTIFY_TEXT_SCRIPT

if TYPE_CHECKING:
    from ..application.night_charge_report import NightChargeReport

_LOGGER = logging.getLogger(__name__)

TITLE: Final = "EMS — noc i poranek"


class NightChargeNotifier:
    """Driven adapter — fire-and-forget Telegram message per report."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._hass = hass
        self._entry = entry

    @callback
    def notify(self, report: NightChargeReport) -> None:
        self._entry.async_create_background_task(
            self._hass, self._send(report), name="smart_rce_night_charge_notify"
        )

    async def _send(self, report: NightChargeReport) -> None:
        try:
            await self._hass.services.async_call(
                "script",
                "turn_on",
                {
                    "entity_id": NOTIFY_TEXT_SCRIPT,
                    "variables": {"title": TITLE, "message": render(report)},
                },
                blocking=False,
            )
        except Exception:  # noqa: BLE001 — reporting must never break the schedule
            _LOGGER.exception("NightChargeNotifier: notify failed")


def render(report: NightChargeReport) -> str:
    """Message text: the decision first, then why, then the morning sale."""
    start, end = report.window
    when = (
        f"Dziś {report.day:%d.%m} (zatrzaśnięte o {start:%H:%M})"
        if report.latched
        else f"Jutro {report.day:%d.%m} (zapowiedź)"
    )
    lines = [
        f"🔋 {when}: noc ładuje do {report.target}%",
        *_why(report),
        _morning(report),
        f"Okno nocnego ładowania {start:%H:%M}–{end:%H:%M}, rezerwa T1 {report.reserve}%.",
    ]
    return "\n".join(lines)


def _why(report: NightChargeReport) -> list[str]:
    floor = report.floor
    bar = f"{report.export_threshold:.0f} zł/MWh"
    if floor is not None and floor.high_rce_day:
        lines = [
            (
                f"Drogi dzień: każda godzina {report.first_hour:02d}–"
                f"{report.t2_hour:02d}:00 płaci co najmniej {bar}."
            )
        ]
        choice = report.high_rce_day_choice
        if choice is None:
            lines.append("Wybór pełna bateria / zwykły dzień jeszcze niepoliczony.")
        elif (
            choice.chosen is HighRceDayVariant.FULL_SALE
            and choice.full_sale is not None
        ):
            first, last = choice.sale_hours[0], choice.sale_hours[-1] + 1
            sale = choice.full_sale
            lines.append(
                f"Pełna bateria i sprzedaż {first:02d}–{last:02d} na maksa: "
                f"{_zl(choice.full_sale_advantage_zl or 0.0)} wobec pełnej baterii "
                f"(próg {_zl_plain(choice.full_sale_min_advantage_zl or 0.0)}; "
                f"depozyt {_zl(sale.deposit_zl)}, gotówka {_zl(sale.cash_zl)}, "
                f"zużycie baterii {_zl(sale.wear_zl)}, T3 po sprzedaży "
                f"{_zl(choice.sale_t3_gain_zl)} zamiast {_zl(choice.t3_gain_zl)}). "
                "Noc do 100%, rano sprzedaż na maksa, potem T1 z baterii i z sieci, "
                "doładowanie w T3."
            )
        elif choice.chosen is HighRceDayVariant.FULL:
            lines.append(
                f"Pełna bateria {_zl(choice.full.value_zl)} wobec zwykłego dnia "
                f"{_zl(choice.normal.value_zl)} (zwykły musiałby być lepszy o "
                f"{_zl_plain(MIN_ADVANTAGE_ZL)}): bateria pokrywa T1, rano bez sprzedaży."
            )
            lines.extend(_full_sale_rejected(choice))
        else:
            lines.append(
                f"Zwykły dzień {_zl(choice.normal.value_zl)} wobec pełnej baterii "
                f"{_zl(choice.full.value_zl)}: noc tylko do rezerwy T1, rano zwykła sprzedaż."
            )
        return lines
    cheap = _hours(report.cheap)
    if floor is None:
        return [
            f"Tanie godziny (poniżej {bar}): {cheap}. Prognoza PV jeszcze niepoliczona."
        ]
    sun = f"nadwyżka PV {_kwh(floor.surplus_kwh)} w tanich godzinach ({cheap})"
    if report.target > report.reserve:
        return [
            f"Słabe słońce: {sun} dopełni baterię dopiero od {floor.fill}%.",
            "Noc ładuje ponad rezerwę T1, żeby w T1 nie kupować z sieci.",
        ]
    return [
        f"Zwykły dzień: {sun} dopełni baterię.",
        (
            "Noc tylko do rezerwy T1, resztę miejsca zostawia słońcu "
            f"(eksport w tych godzinach płaci poniżej {bar})."
        ),
    ]


def _full_sale_rejected(choice: HighRceDayChoice) -> list[str]:
    """Why the morning sale lost (user, 15.12.2026: the 04:01 report did not say)."""
    sale = choice.full_sale
    advantage = choice.full_sale_advantage_zl
    if sale is None or not sale.sale_hours or advantage is None:
        return []
    first, last = sale.sale_hours[0], sale.sale_hours[-1] + 1
    return [
        (
            f"Sprzedaż rano {first:02d}–{last:02d} na maksa: {_zl(advantage)} "
            f"wobec pełnej baterii z T3 ({_zl(choice.t3_gain_zl)}), "
            f"próg {_zl_plain(choice.full_sale_min_advantage_zl or 0.0)} — bez sprzedaży."
        )
    ]


def _morning(report: NightChargeReport) -> str:
    plan = report.morning_plan
    if plan is not None and plan.branch is MorningDischargeBranch.HIGH_RCE_DAY_SALE:
        first = plan.hours[0]
        return (
            f"Poranna sprzedaż: {first:02d}–{plan.hours[-1] + 1:02d} na maksa do "
            f"{plan.target}% ({_zl_kwh(plan.gross_price / 1000)} w {plan.hour:02d}:00)."
        )
    if plan is not None:
        return (
            f"Poranna sprzedaż: {plan.hour:02d}:00 do {plan.target}% "
            f"({_zl_kwh(plan.gross_price / 1000)})."
        )
    if _full_battery_chosen(report):
        # The planner's why_none repeats the high-RCE-day choice in raw form.
        return "Poranna sprzedaż: brak — pełna bateria pokrywa T1."
    why = report.morning_why_none or "brak planu"
    return f"Poranna sprzedaż: brak — {why}."


def _full_battery_chosen(report: NightChargeReport) -> bool:
    floor = report.floor
    choice = report.high_rce_day_choice
    return (
        floor is not None
        and floor.high_rce_day
        and choice is not None
        and choice.chosen is HighRceDayVariant.FULL
    )


def _hours(hours: tuple[int, ...]) -> str:
    """Hours as ranges: (9, 10, 11, 14) -> '09–11, 14'."""
    if not hours:
        return "brak"
    ranges: list[tuple[int, int]] = []
    for h in hours:
        if ranges and h == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], h)
        else:
            ranges.append((h, h))
    return ", ".join(f"{a:02d}" if a == b else f"{a:02d}–{b:02d}" for a, b in ranges)


def _zl(value: float) -> str:
    return f"{value:+.2f} zł".replace(".", ",").replace("-", "−")


def _zl_plain(value: float) -> str:
    return f"{value:.2f} zł".replace(".", ",")


def _kwh(value: float) -> str:
    return f"{value:.1f} kWh".replace(".", ",")


def _zl_kwh(value: float) -> str:
    return f"{value:.2f}".replace(".", ",") + " zł/kWh"
