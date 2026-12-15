"""The Smart RCE component."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from importlib import import_module, reload
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_time_change
from homeassistant.util import dt as dt_util

from .application.battery_day_service import BatteryDayService
from .application.charge_start_shift_service import ChargeStartShiftService
from .application.day_off_charge_service import (
    DECIDE_AT,
    VALIDATE_AT,
    DayOffChargeService,
)
from .application.ems import Ems
from .application.energy_balance_service import EnergyBalanceService
from .application.evening_all_out_service import EveningAllOutService
from .application.forecast_score_service import ForecastScoreService
from .application.morning_charge_service import MorningChargeService
from .application.morning_discharge_service import MorningDischargeService
from .application.night_charge_report import NightChargeReport
from .application.pv_charge_service import PvChargeService
from .application.pv_surplus_service import PvSurplusService
from .application.t3_peak_service import T3PeakService
from .application.target_soc_matrix_service import TargetSocMatrixService
from .application.weather_table_service import WeatherTableService
from .coordinator import SmartRceDataUpdateCoordinator
from .deposit.factory import Deposit, create_deposit
from .domain.weather_forecast_history import WeatherForecastHistory
from .ems_factory import create_ems
from .forecast_score_factory import create_forecast_score
from .garden.factory import Garden, create_garden
from .infrastructure.battery_day_history import BatteryDayHistory
from .infrastructure.charge_start_shift_notifier import ChargeStartShiftNotifier
from .infrastructure.day_off_charge_notifier import DayOffChargeNotifier
from .infrastructure.energy_archive_reader import EnergyArchiveReader
from .infrastructure.night_charge_notifier import NightChargeNotifier
from .infrastructure.pv_forecast.hourly_energy_loader import HourlyEnergyLoader
from .infrastructure.pv_forecast.realized_pv_loader import RealizedPvLoader
from .infrastructure.rce_api import RceApi
from .infrastructure.weather_history_loader import WeatherHistoryLoader
from .infrastructure.weather_listener import WeatherForecastListener
from .pv_forecast_factory import create_energy_balance_service

_LOGGER = logging.getLogger(__name__)

# Key used by an earlier code revision that created an HA system user
# for Context attribution. Logbook actually reads names from describers,
# not the auth store — so the user record is orphan now. Kept here as
# a constant for the one-shot cleanup in `_cleanup_orphan_system_user`.
CONF_USER_ID = "smart_rce_user_id"

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TIME,
]


@dataclass
class SmartRceData:
    """Smart Rce Data.

    `battery_schedule_service` + `battery_charge_service` are accessible via
    `ems.battery_schedule_service` / `ems.battery_charge_service` — Ems is
    their wiring point and exposes them publicly. Repositories stay
    encapsulated inside the services (Etap C cleanup).
    """

    ems: Ems
    rce_coordinator: SmartRceDataUpdateCoordinator
    weather_listener: WeatherForecastListener
    pv_forecast: EnergyBalanceService
    weather_forecast_history: WeatherForecastHistory
    weather_table_service: WeatherTableService
    target_soc_matrix_service: TargetSocMatrixService
    garden: Garden
    deposit: Deposit
    pv_surplus: PvSurplusService
    charge_start_shift: ChargeStartShiftService
    forecast_score: ForecastScoreService
    pv_charge: PvChargeService
    battery_day: BatteryDayService
    day_off_charge: DayOffChargeService


type SmartRceConfigEntry = ConfigEntry[SmartRceData]


async def async_setup_entry(hass: HomeAssistant, entry: SmartRceConfigEntry) -> bool:
    """Set up Smart RCE as config entry."""
    _LOGGER.debug("async_setup_entry")

    await _cleanup_orphan_system_user(hass, entry)

    websession = async_get_clientsession(hass)
    rceApi = RceApi(websession)
    ems: Ems = await create_ems(hass, entry)
    rce_coordinator = SmartRceDataUpdateCoordinator(hass, rceApi, ems, entry)
    weather_listener = WeatherForecastListener(hass, entry)

    weather_forecast_history = WeatherForecastHistory()
    pv_forecast = await create_energy_balance_service(
        hass,
        entry,
        weather_listener=weather_listener,
        weather_forecast_history=weather_forecast_history,
        ems=ems,
        rce_coordinator=rce_coordinator,
    )

    # The T1 reserve (target of the auto morning charge) comes from the energy
    # balance. Ems is built first (the energy balance depends on it), so the
    # reserve is pushed on every recalculation rather than pulled by the schedule.
    schedule_service = ems.battery_schedule_service

    def _push_t1_reserve() -> None:
        schedule_service.update_t1_reserve(pv_forecast.target_socs)

    entry.async_on_unload(pv_forecast.async_add_listener(_push_t1_reserve))
    _push_t1_reserve()

    # PV surplus (room for sun): recomputed on every energy-balance update;
    # consumption history reloads when the target day changes, today's measured
    # energy every 5 minutes.
    pv_surplus = PvSurplusService(
        pv_forecast, HourlyEnergyLoader(hass, EnergyArchiveReader.in_config(hass))
    )
    entry.async_on_unload(pv_forecast.async_add_listener(pv_surplus.recompute))
    await pv_surplus.async_refresh()

    # A coroutine function runs on the event loop; a plain function would be
    # run in a worker thread, where creating tasks is not allowed.
    async def _refresh_pv_surplus(_now: object) -> None:
        await pv_surplus.async_refresh()

    entry.async_on_unload(
        async_track_time_change(
            hass, _refresh_pv_surplus, minute=list(range(0, 60, 5)), second=20
        )
    )

    # "Still to come" shrinks by the minute even when no forecast changes.
    @callback
    def _tick_pv_surplus(_now: object) -> None:
        pv_surplus.recompute()

    entry.async_on_unload(async_track_time_change(hass, _tick_pv_surplus, second=5))

    # Charge start moved by the PV forecast: evaluated at :01, :06, :11 ... —
    # just after Solcast's :10/:40 refresh has landed.
    shift_notifier = ChargeStartShiftNotifier(hass, entry)
    charge_start_shift = ChargeStartShiftService(
        ems,
        pv_surplus,
        shift_notifier.notify,
        shift_notifier.alert_rewind,
        dt_util.now,
    )

    @callback
    def _evaluate_charge_start_shift(_now: object) -> None:
        charge_start_shift.evaluate()

    entry.async_on_unload(
        async_track_time_change(
            hass, _evaluate_charge_start_shift, minute=list(range(1, 60, 5)), second=0
        )
    )

    # Day off: store the PV or export it at once — decided at 06:41, checked at
    # 07:41, 30 s after the :40 Solcast refresh has landed in the forecast.
    day_off_notifier = DayOffChargeNotifier(hass, entry)
    day_off_charge = DayOffChargeService(
        ems, pv_surplus, day_off_notifier.notify, dt_util.now
    )

    @callback
    def _decide_day_off(_now: object) -> None:
        day_off_charge.evaluate(validation=False)

    @callback
    def _validate_day_off(_now: object) -> None:
        day_off_charge.evaluate(validation=True)

    for at, run in ((DECIDE_AT, _decide_day_off), (VALIDATE_AT, _validate_day_off)):
        entry.async_on_unload(
            async_track_time_change(
                hass, run, hour=at.hour, minute=at.minute, second=30
            )
        )

    @callback
    def _catch_up_day_off(_now: object) -> None:
        """HA was down at 06:41: decide once now, if still before 07:41."""
        moment = dt_util.now().time()
        if DECIDE_AT <= moment < VALIDATE_AT and day_off_charge.last is None:
            day_off_charge.evaluate(validation=False)

    # Two minutes for prices, forecast and SoC to load after a restart.
    entry.async_on_unload(async_call_later(hass, 120, _catch_up_day_off))

    # Workday night charge on Telegram (user's decision 19.11.2026): a preview of
    # tomorrow after the evening plan's 21:05 run, and today's decision once the
    # night charge has started and the high-RCE-day choice has latched (04:00).
    night_notifier = NightChargeNotifier(hass, entry)

    @callback
    def _report_night_charge(now: datetime) -> None:
        latched = now.hour < 12
        day = now.date() if latched else now.date() + timedelta(days=1)
        state = ems.last_input_state
        workday = (
            None
            if state is None
            else state.is_workday
            if latched
            else state.is_workday_tomorrow
        )
        if workday is False and not latched:
            # Before a day off: the preview of tomorrow's 06:41 decision
            # (user's decision 21.11.2026); the 04:01 run stays workday-only.
            preview = day_off_charge.preview(day)
            if preview is not None:
                day_off_notifier.notify(preview)
            else:
                day_off_notifier.notify_preview_unavailable(day)
            return
        if workday is not True:
            return
        report = NightChargeReport.build(ems, day, latched=latched)
        if report is not None:
            night_notifier.notify(report)

    for hour, minute in ((21, 6), (4, 1)):
        entry.async_on_unload(
            async_track_time_change(
                hass, _report_night_charge, hour=hour, minute=minute, second=30
            )
        )

    # Automatic morning discharge: plan rebuilt every minute, after the surplus
    # tick (second 5) has refreshed what is still to come.
    # Afternoon T3 sale (DISCHARGE_T3_PEAK), same tick; latched at 13:00.
    t3_peak = T3PeakService(ems, pv_surplus, dt_util.now)
    morning_discharge = MorningDischargeService(
        ems, pv_surplus, dt_util.now, t3_peak.workday_gain_at
    )
    # Weak-sun floor of the night charge (CHARGE_MORNING_AUTO), same tick.
    morning_charge = MorningChargeService(ems, pv_surplus, dt_util.now)

    # Evening all-out (user's decision 14.12.2026): the evening planner values
    # the ladder against emptying the battery in the dearest pair of T2 hours.
    ems.attach_evening_all_out_inputs(
        EveningAllOutService(ems, pv_surplus, dt_util.now).inputs_for
    )

    # T3 before the morning discharge: a FULL_SALE morning is valued against
    # the day's T3 sale (`HighRceDayChoice`), and the high-RCE-day choice latches at
    # 01:00 — a restart right before it must not latch on a tick without T3.
    @callback
    def _refresh_morning_discharge(_now: object) -> None:
        morning_charge.refresh()
        t3_peak.refresh()
        morning_discharge.refresh()

    entry.async_on_unload(
        async_track_time_change(hass, _refresh_morning_discharge, second=10)
    )
    morning_charge.refresh()
    t3_peak.refresh()
    morning_discharge.refresh()

    # PV charge on the price chart: today's run recorded and the plan day's
    # forecast rebuilt every minute, after the morning plan (second 10).
    pv_charge = PvChargeService(ems, pv_surplus, dt_util.now)

    @callback
    def _refresh_pv_charge(_now: object) -> None:
        pv_charge.refresh()

    entry.async_on_unload(async_track_time_change(hass, _refresh_pv_charge, second=15))
    pv_charge.refresh()

    # The battery bands of the day picked on the dashboard (past days from the
    # recorder) — refreshed by the day sensor itself.
    battery_day = BatteryDayService(
        ems, pv_charge, BatteryDayHistory(hass), dt_util.now
    )

    weather_history_loader = WeatherHistoryLoader(hass)
    weather_table_service = WeatherTableService(
        hass, weather_history_loader, weather_listener
    )

    realized_pv_loader = RealizedPvLoader(hass)
    target_soc_matrix_service = TargetSocMatrixService(
        hass, pv_forecast, realized_pv_loader
    )

    # Cross-context port (factory-level integration): ems's listener satisfies
    # the application HourlyForecastProvider Protocol consumed by garden.
    garden = await create_garden(hass, entry, weather_listener)

    # Deposit context (ADR-025). Cross-context port: the PSE client ems already
    # owns satisfies the deposit context's HourlyPriceProvider — its endpoint
    # takes any business_date, so historical days come from the same adapter.
    deposit = await create_deposit(hass, entry, rceApi)

    # Forecast scoreboard: each day's forecast decisions scored, 30-day ranking.
    forecast_score = await create_forecast_score(hass, entry, ems, rceApi)

    await rce_coordinator.async_config_entry_first_refresh()

    entry.runtime_data = SmartRceData(
        ems,
        rce_coordinator,
        weather_listener,
        pv_forecast,
        weather_forecast_history,
        weather_table_service,
        target_soc_matrix_service,
        garden,
        deposit,
        pv_surplus,
        charge_start_shift,
        forecast_score,
        pv_charge,
        battery_day,
        day_off_charge,
    )

    # Credentials for the deposit fetch live in options; picking them up needs a
    # rebuild of the context, and reloading the entry is the cheap way to get one.
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))

    _register_services(hass, weather_table_service, target_soc_matrix_service)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def _async_reload_entry(hass: HomeAssistant, entry: SmartRceConfigEntry) -> None:
    """Rebuild the integration after its options changed."""
    await hass.config_entries.async_reload(entry.entry_id)


async def _cleanup_orphan_system_user(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the "Smart RCE" system user created by an earlier code version.

    Earlier commits created an auth user to pass `Context(user_id=...)` to
    scene.apply, assuming HA logbook needed the user record to render
    attribution. It does not — `logbook.processor.ContextAugmenter` reads
    `LOGBOOK_ENTRY_NAME` directly from our describer for `smart_rce_action`
    events. The system user was dead weight; remove it on first reload.

    Idempotent: drops the user_id from entry.data and deletes the orphan
    user record from .storage/auth. No-op if both were already cleaned.
    """
    stored_id = entry.data.get(CONF_USER_ID)
    if not stored_id:
        return
    user = await hass.auth.async_get_user(stored_id)
    if user is not None:
        await hass.auth.async_remove_user(user)
        _LOGGER.info("Removed orphan system user 'Smart RCE' (id=%s)", stored_id)
    new_data = {k: v for k, v in entry.data.items() if k != CONF_USER_ID}
    hass.config_entries.async_update_entry(entry, data=new_data)


def _register_services(
    hass: HomeAssistant,
    weather_table_service: WeatherTableService,
    target_soc_matrix_service: TargetSocMatrixService,
) -> None:
    """Register smart_rce response-only services (idempotent)."""
    from datetime import date as date_type

    import voluptuous as vol

    from homeassistant.core import ServiceCall, ServiceResponse, SupportsResponse
    from homeassistant.exceptions import ServiceValidationError

    schema = vol.Schema({vol.Required("date"): str})

    def _parse_date(raw: str) -> date_type:
        try:
            return date_type.fromisoformat(raw)
        except ValueError as err:
            raise ServiceValidationError(
                f"Invalid date '{raw}', expected ISO YYYY-MM-DD"
            ) from err

    if not hass.services.has_service("smart_rce", "get_weather_table"):

        async def _handle_weather_table(call: ServiceCall) -> ServiceResponse:
            return await weather_table_service.async_get_table(
                _parse_date(call.data["date"])
            )

        hass.services.async_register(
            "smart_rce",
            "get_weather_table",
            _handle_weather_table,
            schema=schema,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service("smart_rce", "get_target_soc_matrix"):

        async def _handle_target_soc_matrix(call: ServiceCall) -> ServiceResponse:
            return await target_soc_matrix_service.async_get_matrix(
                _parse_date(call.data["date"])
            )

        hass.services.async_register(
            "smart_rce",
            "get_target_soc_matrix",
            _handle_target_soc_matrix,
            schema=schema,
            supports_response=SupportsResponse.ONLY,
        )


def live_reload() -> None:
    reload(import_module("custom_components.smart_rce.const"))
    reload(import_module("custom_components.smart_rce.infrastructure.rce_api"))
    reload(import_module("custom_components.smart_rce.infrastructure"))
    reload(import_module("custom_components.smart_rce.domain.rce"))
    reload(import_module("custom_components.smart_rce.domain.input_state"))
    reload(import_module("custom_components.smart_rce.domain.block_discharge"))
    # grid_export PRZED water_heater — water_heater importuje InterventionDirection
    # z grid_export. Reload water_heater pre-grid_export → top-level import
    # zwraca OLD class → cross-module `is`/`==` identity break (`is` fail bo
    # różny class object; `==` OK bo StrEnum value-based).
    # Order in package: intervention (Protocol/VOs base) → positive/negative
    # → manager → __init__ (re-exports).
    reload(import_module("custom_components.smart_rce.domain.grid_export.intervention"))
    reload(import_module("custom_components.smart_rce.domain.grid_export.positive"))
    reload(import_module("custom_components.smart_rce.domain.grid_export.negative"))
    reload(import_module("custom_components.smart_rce.domain.grid_export.manager"))
    reload(import_module("custom_components.smart_rce.domain.grid_export"))
    reload(import_module("custom_components.smart_rce.domain.water_heater"))
    reload(import_module("custom_components.smart_rce.domain.charge_slots"))
    reload(import_module("custom_components.smart_rce.domain.discharge_slots"))
    reload(import_module("custom_components.smart_rce.domain.ems_rce_prices"))
    # battery_schedule: domain BEFORE application service (service imports domain).
    # Submodules first, in dependency order — reloading only the package would
    # re-run its __init__ while `from .entry import ...` hands back the modules
    # already in sys.modules, so edits inside the package would silently not
    # take effect (the same trap garden hit before it was itemised here).
    # Order: direction -> operation -> entry -> oneshot -> commands -> events
    # -> session -> t1_reserve -> morning_charge -> morning_discharge -> t3_peak
    # -> schedule
    # -> package re-exports.
    reload(
        import_module("custom_components.smart_rce.domain.battery_schedule.direction")
    )
    reload(
        import_module("custom_components.smart_rce.domain.battery_schedule.operation")
    )
    reload(import_module("custom_components.smart_rce.domain.battery_schedule.entry"))
    reload(import_module("custom_components.smart_rce.domain.battery_schedule.oneshot"))
    reload(
        import_module("custom_components.smart_rce.domain.battery_schedule.commands")
    )
    reload(import_module("custom_components.smart_rce.domain.battery_schedule.events"))
    reload(import_module("custom_components.smart_rce.domain.battery_schedule.session"))
    reload(
        import_module("custom_components.smart_rce.domain.battery_schedule.t1_reserve")
    )
    reload(
        import_module(
            "custom_components.smart_rce.domain.battery_schedule.morning_charge"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.domain.battery_schedule.morning_discharge"
        )
    )
    reload(import_module("custom_components.smart_rce.domain.battery_schedule.t3_peak"))
    reload(
        import_module("custom_components.smart_rce.domain.battery_schedule.schedule")
    )
    reload(import_module("custom_components.smart_rce.domain.battery_schedule"))
    # dod_policy imports battery_schedule (T1SocReserve) — after it.
    reload(import_module("custom_components.smart_rce.domain.dod_policy"))
    # evening_plan keeps SlotKind members in class-level tables (_SLOT_ORDER,
    # _RUNGS), so it MUST come after battery_schedule. Reloading it
    # first binds the outgoing SlotKind class while the aggregate is rebuilt
    # with the incoming one; enum members hash by identity, so every
    # `target[cmd.kind]` in apply_slot_command then raises KeyError and the
    # evening planner stops applying plans. Cost us the 21:05 and 22:05 runs
    # on 02.10 and three more hours of the afternoon sweep on 03.10.
    reload(import_module("custom_components.smart_rce.domain.evening_all_out"))
    reload(import_module("custom_components.smart_rce.domain.evening_plan"))
    # battery_charge_policy imports ChargeStartShift — reload the shift first.
    reload(import_module("custom_components.smart_rce.domain.charge_start_shift"))
    # pv_charge imports from charge_start_shift; battery_charge_policy imports it.
    reload(import_module("custom_components.smart_rce.domain.pv_charge"))
    # battery_charge_policy imports BatteryOperation from battery_schedule —
    # reload AFTER battery_schedule.
    reload(import_module("custom_components.smart_rce.domain.battery_charge_policy"))
    reload(
        import_module("custom_components.smart_rce.domain.water_heater_reserved_policy")
    )
    reload(
        import_module("custom_components.smart_rce.infrastructure.async_task_runner")
    )
    # apply_guard BEFORE actuators (dod_policy_actuator + goodwe_ems_actuator
    # import ApplyGuard from it).
    reload(import_module("custom_components.smart_rce.infrastructure.apply_guard"))
    # context_provider BEFORE actuators (both import fire_action_event_for_ctx).
    reload(import_module("custom_components.smart_rce.infrastructure.context_provider"))
    # repository base BEFORE concrete repositories (they extend Repository[T]).
    reload(import_module("custom_components.smart_rce.infrastructure.repository"))
    reload(
        import_module(
            "custom_components.smart_rce.infrastructure.battery_schedule_repository"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.infrastructure.battery_charge_repository"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.infrastructure.water_heater_reserved_repository"
        )
    )
    # battery_schedule_notifier BEFORE battery_schedule_service (service
    # constructor takes notifier as optional kwarg).
    reload(
        import_module(
            "custom_components.smart_rce.infrastructure.battery_schedule_notifier"
        )
    )
    # service base BEFORE concrete services (they extend Service[TRepo]).
    reload(import_module("custom_components.smart_rce.application.service"))
    reload(
        import_module(
            "custom_components.smart_rce.application.battery_schedule_service"
        )
    )
    # morning_charge_service builds MorningChargeFloor for the aggregate — after
    # battery_schedule, so its floors are of the class the schedule holds.
    reload(
        import_module("custom_components.smart_rce.application.morning_charge_service")
    )
    # t3_peak_service builds T3PeakPlan for the aggregate — after battery_schedule.
    reload(import_module("custom_components.smart_rce.application.t3_peak_service"))
    reload(
        import_module("custom_components.smart_rce.application.evening_all_out_service")
    )
    # night_charge_report compares SlotKind / HighRceDayVariant — after battery_schedule.
    reload(import_module("custom_components.smart_rce.application.night_charge_report"))
    reload(
        import_module(
            "custom_components.smart_rce.infrastructure.night_charge_notifier"
        )
    )
    reload(
        import_module("custom_components.smart_rce.application.battery_charge_service")
    )
    reload(
        import_module(
            "custom_components.smart_rce.application.water_heater_reserved_service"
        )
    )
    reload(import_module("custom_components.smart_rce.application.ems"))
    reload(import_module("custom_components.smart_rce.application"))
    reload(import_module("custom_components.smart_rce.domain"))
    # infrastructure modules PRZED ems_factory — composition root importuje
    # wszystkie 3 driven adapters + state_mapper driving adapter.
    reload(import_module("custom_components.smart_rce.infrastructure.state_mapper"))
    reload(
        import_module(
            "custom_components.smart_rce.infrastructure.dod_policy_repository"
        )
    )
    reload(
        import_module("custom_components.smart_rce.infrastructure.dod_policy_logger")
    )
    reload(
        import_module("custom_components.smart_rce.infrastructure.dod_policy_actuator")
    )
    reload(
        import_module("custom_components.smart_rce.infrastructure.goodwe_ems_actuator")
    )
    reload(
        import_module(
            "custom_components.smart_rce.infrastructure.battery_charge_current_actuator"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.infrastructure.evening_plan_notifier"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.infrastructure.evening_plan_scheduler"
        )
    )
    reload(import_module("custom_components.smart_rce.infrastructure.tariff_reminder"))
    reload(import_module("custom_components.smart_rce.ems_factory"))
    reload(import_module("custom_components.smart_rce.domain.target_soc"))
    reload(import_module("custom_components.smart_rce.domain.pv_forecast"))
    reload(import_module("custom_components.smart_rce.domain.target_soc_matrix"))
    reload(
        import_module(
            "custom_components.smart_rce.infrastructure.workday_calendar_reader"
        )
    )
    reload(import_module("custom_components.smart_rce.domain.weather_forecast_history"))
    reload(import_module("custom_components.smart_rce.domain.weather_multiplier"))
    reload(import_module("custom_components.smart_rce.domain.weather_table"))
    reload(import_module("custom_components.smart_rce.infrastructure.weather_listener"))
    reload(
        import_module(
            "custom_components.smart_rce.infrastructure.weather_history_loader"
        )
    )
    reload(
        import_module("custom_components.smart_rce.infrastructure.weather_diff_writer")
    )
    reload(
        import_module(
            "custom_components.smart_rce.infrastructure.pv_forecast.solcast_reader"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.infrastructure.pv_forecast.consumption_profile_loader"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.infrastructure.pv_forecast.live_rate_reader"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.infrastructure.pv_forecast.realized_pv_loader"
        )
    )
    reload(import_module("custom_components.smart_rce.infrastructure.pv_forecast"))
    reload(
        import_module("custom_components.smart_rce.application.energy_balance_service")
    )
    reload(
        import_module("custom_components.smart_rce.application.weather_table_service")
    )
    reload(
        import_module(
            "custom_components.smart_rce.application.target_soc_matrix_service"
        )
    )
    reload(import_module("custom_components.smart_rce.pv_forecast_factory"))
    # --- garden (own bounded context) — reload BEFORE the platform files
    # (sensor/binary_sensor/button/number/time) which import garden entity
    # modules. Topological: const + domain → infrastructure → application →
    # factory → entity modules → package re-exports. Garden was historically
    # OUT of live_reload, so every garden change forced a Core restart — and a
    # restart re-logins Aliyun + bursts the 5 Mammotion coordinators (#629),
    # eating the cloud send budget. Reloadable now → no restart for garden edits.
    reload(import_module("custom_components.smart_rce.garden.const"))
    reload(import_module("custom_components.smart_rce.garden.garden_device"))
    reload(import_module("custom_components.smart_rce.garden.domain.forecast_window"))
    reload(import_module("custom_components.smart_rce.garden.domain.non_work"))
    reload(import_module("custom_components.smart_rce.garden.domain.rain"))
    reload(import_module("custom_components.smart_rce.garden.domain.mowing_hold"))
    reload(import_module("custom_components.smart_rce.garden.domain.mowing_planner"))
    reload(import_module("custom_components.smart_rce.garden.domain"))
    reload(
        import_module("custom_components.smart_rce.garden.infrastructure.rain_reader")
    )
    reload(
        import_module(
            "custom_components.smart_rce.garden.infrastructure.rain_repository"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.garden.infrastructure.forecast_reader"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.garden.infrastructure.luba_state_reader"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.garden.infrastructure.non_work_actuator"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.garden.infrastructure.non_work_reader"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.garden.infrastructure.non_work_repository"
        )
    )
    reload(import_module("custom_components.smart_rce.garden.infrastructure"))
    reload(import_module("custom_components.smart_rce.garden.application.rain_service"))
    reload(
        import_module("custom_components.smart_rce.garden.application.non_work_service")
    )
    reload(
        import_module(
            "custom_components.smart_rce.garden.application.mowing_planner_service"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.garden.application.mowing_hold_service"
        )
    )
    reload(import_module("custom_components.smart_rce.garden.application"))
    reload(import_module("custom_components.smart_rce.garden.factory"))
    reload(import_module("custom_components.smart_rce.garden.sensor_entities"))
    reload(import_module("custom_components.smart_rce.garden.binary_sensor_entities"))
    reload(import_module("custom_components.smart_rce.garden.button_entities"))
    reload(import_module("custom_components.smart_rce.garden.number_entities"))
    reload(import_module("custom_components.smart_rce.garden.time_entities"))
    reload(import_module("custom_components.smart_rce.garden"))
    # --- deposit (own bounded context, ADR-025) — same rule as garden: reload
    # BEFORE the platform files that import its entity modules, otherwise a
    # reload silently keeps stale code.
    reload(import_module("custom_components.smart_rce.deposit.const"))
    reload(import_module("custom_components.smart_rce.deposit.deposit_device"))
    reload(import_module("custom_components.smart_rce.deposit.domain.billing_month"))
    # Shared tariff package first — both contexts read it. Order inside:
    # rates (Zone/ZoneRates) -> zones + table (both import rates) -> package.
    reload(import_module("custom_components.smart_rce.tariff.rates"))
    reload(import_module("custom_components.smart_rce.tariff.zones"))
    reload(import_module("custom_components.smart_rce.tariff.table"))
    reload(import_module("custom_components.smart_rce.tariff"))
    reload(import_module("custom_components.smart_rce.deposit.domain.tariff"))
    reload(import_module("custom_components.smart_rce.deposit.domain.deposit_ledger"))
    reload(import_module("custom_components.smart_rce.deposit.domain.daily_balance"))
    reload(import_module("custom_components.smart_rce.deposit.domain.reference_year"))
    reload(import_module("custom_components.smart_rce.deposit.domain.capacity"))
    reload(
        import_module("custom_components.smart_rce.deposit.domain.settlement_regime")
    )
    reload(import_module("custom_components.smart_rce.deposit.domain.meter_reading"))
    reload(
        import_module("custom_components.smart_rce.deposit.domain.settlement_history")
    )
    reload(import_module("custom_components.smart_rce.deposit.domain.day_valuation"))
    reload(import_module("custom_components.smart_rce.deposit.domain.self_consumption"))
    reload(import_module("custom_components.smart_rce.deposit.domain.savings"))
    reload(import_module("custom_components.smart_rce.deposit.domain.hourly_history"))
    reload(import_module("custom_components.smart_rce.deposit.domain.export_origin"))
    reload(import_module("custom_components.smart_rce.deposit.domain.market_price"))
    reload(import_module("custom_components.smart_rce.deposit.domain.projection"))
    reload(import_module("custom_components.smart_rce.deposit.domain"))
    reload(
        import_module("custom_components.smart_rce.deposit.infrastructure.resources")
    )
    reload(
        import_module(
            "custom_components.smart_rce.deposit.infrastructure.history_repository"
        )
    )
    reload(
        import_module("custom_components.smart_rce.deposit.infrastructure.hour_archive")
    )
    reload(
        import_module(
            "custom_components.smart_rce.deposit.infrastructure.market_price_repository"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.deposit.infrastructure.household_energy_reader"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.deposit.infrastructure.elicznik_reader"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.deposit.infrastructure.rce_price_reader"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.deposit.infrastructure.report_writer"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.deposit.infrastructure.pv_production_reader"
        )
    )
    reload(
        import_module("custom_components.smart_rce.deposit.infrastructure.rcem_reader")
    )
    # battery_discharge_reader imports a helper from household_energy_reader.
    reload(
        import_module(
            "custom_components.smart_rce.deposit.infrastructure.battery_discharge_reader"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.deposit.infrastructure.balance_statistics"
        )
    )
    reload(import_module("custom_components.smart_rce.deposit.infrastructure"))
    reload(import_module("custom_components.smart_rce.deposit.application.ports"))
    reload(import_module("custom_components.smart_rce.deposit.application.report"))
    reload(
        import_module("custom_components.smart_rce.deposit.application.refresh_service")
    )
    reload(
        import_module("custom_components.smart_rce.deposit.application.savings_service")
    )
    reload(
        import_module(
            "custom_components.smart_rce.deposit.application.export_origin_service"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.deposit.application.production_service"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.deposit.application.reference_days_service"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.deposit.application.market_price_service"
        )
    )
    reload(
        import_module(
            "custom_components.smart_rce.deposit.application.daily_balance_service"
        )
    )
    reload(
        import_module("custom_components.smart_rce.deposit.application.deposit_service")
    )
    reload(import_module("custom_components.smart_rce.deposit.application"))
    reload(import_module("custom_components.smart_rce.deposit.websocket_api"))
    reload(import_module("custom_components.smart_rce.deposit.factory"))
    reload(import_module("custom_components.smart_rce.deposit.sensor_entities"))
    reload(import_module("custom_components.smart_rce.deposit"))
    reload(import_module("custom_components.smart_rce.coordinator"))
    reload(import_module("custom_components.smart_rce.sensor._state_writer_mixin"))
    reload(import_module("custom_components.smart_rce.sensor.rce_sensor"))
    reload(import_module("custom_components.smart_rce.sensor.energy_balance_sensor"))
    reload(import_module("custom_components.smart_rce.sensor.weather_history_sensor"))
    reload(import_module("custom_components.smart_rce.sensor.weather_table_sensor"))
    reload(import_module("custom_components.smart_rce.sensor.target_soc_matrix_sensor"))
    reload(import_module("custom_components.smart_rce.sensor.ems_sensor"))
    reload(import_module("custom_components.smart_rce.sensor"))
    reload(import_module("custom_components.smart_rce.ems_device"))
    reload(import_module("custom_components.smart_rce.binary_sensor"))
    reload(import_module("custom_components.smart_rce.button"))
    reload(import_module("custom_components.smart_rce.switch"))
    reload(import_module("custom_components.smart_rce.select"))
    reload(import_module("custom_components.smart_rce.time"))
    reload(import_module("custom_components.smart_rce.number"))
    reload(import_module("custom_components.smart_rce"))


async def async_unload_entry(hass: HomeAssistant, entry: SmartRceConfigEntry) -> bool:
    """Unload a config entry."""
    live_reload()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
