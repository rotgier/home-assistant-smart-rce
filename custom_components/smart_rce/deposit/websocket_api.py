"""WebSocket command exposing the deposit report to the dashboard.

Driving adapter. The month-by-month tables travel this way rather than as sensor
attributes: the recorder rewrites the full attribute set on every state change,
so a thirty-row table would grow the database for no benefit (ADR-025 #7). The
scalars worth graphing stay as sensors.

The report is read-only, so no admin requirement — any authenticated frontend
session may ask. The refetch logs in to TAURON and rewrites closed months, so it
is admin-only and meant to be called by hand.
"""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING, Any, Final

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from ..const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.components.websocket_api import ActiveConnection

REPORT_COMMAND: Final = "smart_rce/deposit/report"
REFETCH_COMMAND: Final = "smart_rce/deposit/refetch_days"


@callback
def async_register(hass: HomeAssistant) -> None:
    """Register the deposit WebSocket commands."""
    websocket_api.async_register_command(hass, _handle_report)
    websocket_api.async_register_command(hass, _handle_refetch)


@websocket_api.websocket_command({vol.Required("type"): REPORT_COMMAND})
@callback
def _handle_report(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> None:
    """Return the current deposit report as a plain dict."""
    entries = hass.config_entries.async_entries(DOMAIN)
    if not entries or not hasattr(entries[0], "runtime_data"):
        connection.send_error(msg["id"], "not_loaded", "smart_rce is not loaded")
        return
    connection.send_result(
        msg["id"], entries[0].runtime_data.deposit.service.report.to_dict()
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): REFETCH_COMMAND,
        # cv.date, not vol.Date(): the latter only validates and hands the string
        # on, which the meter client then fails to format (04.12.2026).
        vol.Required("days"): [cv.date],
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _handle_refetch(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> None:
    """Read the given past days from the meter again and republish what they feed.

    One login for the whole range between the first and the last day, so ask for
    days that are close together, and not around 12:15 or 17:15 when the daily
    run logs in too.
    """
    entries = hass.config_entries.async_entries(DOMAIN)
    if not entries or not hasattr(entries[0], "runtime_data"):
        connection.send_error(msg["id"], "not_loaded", "smart_rce is not loaded")
        return
    deposit = entries[0].runtime_data.deposit
    if deposit.refresh is None:
        connection.send_error(msg["id"], "no_meter", "no TAURON credentials")
        return
    days: list[datetime.date] = msg["days"]
    outcome = await deposit.refresh.async_refetch_days(days)
    deposit.service.recalculate()
    await deposit.daily_balance.async_publish(dt_util.now().date())
    connection.send_result(
        msg["id"], {day.isoformat(): text for day, text in outcome.items()}
    )
