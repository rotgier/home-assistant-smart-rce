"""Energy Management System — orchestrator + per-domain dispatch.

After Etap 0:
- Source of truth for `ems_interventions_blocked` lives in `BatterySchedule`
  (domain aggregate persisted via `BatteryScheduleRepository`), read at start
  of `update_state` and passed explicitly as keyword argument to
  `GridExportManager.update` and `DodPolicy.update`.
- All driven adapters (repositories, loggers, actuators) are now wired via
  the Ems constructor and dispatched explicitly within `update_state` body,
  not via the listener mechanism. Flow is fully visible in the IDE
  (Ctrl+Click `update_state` shows every step in order).

The `async_add_listener` mechanism is preserved for external HA consumers
(binary_sensor + future sensors that subscribe to ems state changes). Driven
adapters that smart_rce owns moved to explicit dispatch.

Dispatch order in `update_state` body — per-domain blocks (manager update +
its associated driven adapters immediately after):
  1. BatteryScheduleService.update (may flip ems_interventions_blocked)
  2. GridExportManager.update + GoodweEmsActuator.apply_if_changed
  3. WaterHeaterManager.update (no driven adapter)
  4. DodPolicy.update + DodPolicyRepository.save_if_changed
     + DodPolicyLogger.log_if_changed + DodPolicyActuator.apply_if_changed
  5. _async_update_listeners() (sensors, external subscribers)
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time
import logging
from typing import TYPE_CHECKING

from custom_components.smart_rce.application.battery_charge_service import (
    BatteryChargeService,
)
from custom_components.smart_rce.application.battery_schedule_service import (
    BatteryScheduleService,
)
from custom_components.smart_rce.application.plan_application import PlanApplication
from custom_components.smart_rce.application.water_heater_reserved_service import (
    WaterHeaterReservedService,
)
from custom_components.smart_rce.domain.battery_schedule import (
    BatteryOperation,
    BatteryScheduleInput,
    limited_charge_kwh_per_h,
    pace_charge_limit,
)
from custom_components.smart_rce.domain.charge_slots import (
    DEFAULT_HEATER_RCE_THRESHOLD,
    ChargeSlots,
)
from custom_components.smart_rce.domain.cheap_hours import is_high_rce_day
from custom_components.smart_rce.domain.discharge_slots import DischargeSlots
from custom_components.smart_rce.domain.dod_policy import DodPolicy
from custom_components.smart_rce.domain.ems_operation import EmsOperation
from custom_components.smart_rce.domain.ems_rce_prices import EmsRcePrices
from custom_components.smart_rce.domain.evening_plan import EveningPlan
from custom_components.smart_rce.domain.grid_export import GridExportManager
from custom_components.smart_rce.domain.high_rce_day_choice import HighRceDayVariant
from custom_components.smart_rce.domain.input_state import InputState
from custom_components.smart_rce.domain.rce import RceDayPrices, RcePrices
from custom_components.smart_rce.domain.water_heater import WaterHeaterManager
from custom_components.smart_rce.domain.water_heater_reserved_policy import (
    WaterHeaterReservedInput,
)
from custom_components.smart_rce.tariff.zones import evening_peak, is_winter

if TYPE_CHECKING:
    from custom_components.smart_rce.domain.evening_all_out import EveningAllOutInputs
    from custom_components.smart_rce.infrastructure.dod_policy_actuator import (
        DodPolicyActuator,
    )
    from custom_components.smart_rce.infrastructure.dod_policy_logger import (
        DodPolicyLogger,
    )
    from custom_components.smart_rce.infrastructure.dod_policy_repository import (
        DodPolicyRepository,
    )
    from custom_components.smart_rce.infrastructure.goodwe_ems_actuator import (
        GoodweEmsActuator,
    )

type CALLBACK_TYPE = Callable[[], None]

_LOGGER = logging.getLogger(__name__)


class Ems:
    def __init__(
        self,
        *,
        # Domain managers — passed in (factory owns construction order).
        dod_policy: DodPolicy,
        grid_export: GridExportManager,
        water_heater: WaterHeaterManager,
        # Application services.
        battery_schedule_service: BatteryScheduleService,
        battery_charge_service: BatteryChargeService,
        water_heater_reserved_service: WaterHeaterReservedService,
        # Driven adapters (narrow domain refs — no Ems back-reference).
        dod_repository: DodPolicyRepository,
        dod_logger: DodPolicyLogger,
        dod_actuator: DodPolicyActuator,
        goodwe_ems_actuator: GoodweEmsActuator,
    ) -> None:
        self._listeners: dict[CALLBACK_TYPE, CALLBACK_TYPE] = {}
        self.last_input_state: InputState | None = None
        # Ems-internal RCE state (no driven adapter, no external owner).
        self.rce_prices: EmsRcePrices = EmsRcePrices()
        self.charge_slots: ChargeSlots = ChargeSlots()
        self.discharge_slots: DischargeSlots = DischargeSlots()
        # Domain managers + adapters — constructor-injected (single-phase
        # init; no more attach_driven_adapters since ea381d9 dropped Ems
        # back-reference from adapters).
        self.water_heater = water_heater
        self.grid_export = grid_export
        self.dod_policy = dod_policy
        self.battery_schedule_service = battery_schedule_service
        self.battery_charge_service = battery_charge_service
        self.water_heater_reserved_service = water_heater_reserved_service
        self._dod_repository = dod_repository
        self._dod_logger = dod_logger
        self._dod_actuator = dod_actuator
        self._goodwe_ems_actuator = goodwe_ems_actuator
        # The evening all-out's inputs (`EveningAllOutService.inputs_for`):
        # built from the PV surplus profile, which Ems does not own — attached
        # once the service exists. None: the planner keeps to its ladder.
        self._evening_all_out_inputs: (
            Callable[..., EveningAllOutInputs | None] | None
        ) = None

    def attach_evening_all_out_inputs(
        self, provider: Callable[..., EveningAllOutInputs | None]
    ) -> None:
        """Attach `EveningAllOutService.inputs_for` (wired in `__init__`)."""
        self._evening_all_out_inputs = provider

    def update_state(self, state: InputState) -> None:
        self.last_input_state = state

        # ─── 1. BatteryScheduleService — atomic snapshot of schedule decisions ───
        schedule_result = self.battery_schedule_service.update(
            BatteryScheduleInput(
                battery_soc=state.battery_soc,
                is_workday=state.is_workday,
                is_workday_tomorrow=state.is_workday_tomorrow,
                battery_charge_limit=self.pace_charge_limit,
            )
        )

        # ─── 2. BatteryChargeService — apply charge policy + atomic snapshot ───
        charge_result = self.battery_charge_service.update(schedule_result.operation)

        # ─── 3. GridExportManager + GoodweEmsActuator (Goodwe scene.apply) ───
        # grid_export PRZED water_heater — water_heater dostaje aktualny
        # `get_active_intervention()` (POSITIVE → reserved=3500W, NEGATIVE →
        # większy reserved by wymusić grzałki off).
        grid_op = self.grid_export.update(
            state,
            ems_interventions_blocked=schedule_result.ems_interventions_blocked,
            battery_charge_allowed=charge_result.charge_allowed,
            ems_schedule_active_this_hour=schedule_result.schedule_active_this_hour,
            start_charge_hour_override=charge_result.start_charge_hour_override,
        )
        # Resolve final EmsOperation — schedule slot takes precedence over
        # grid intervention. Active CHARGE_*/DISCHARGE_* slot preempts
        # POSITIVE/NEGATIVE intervention for the slot's duration.
        #
        # Skip apply when user flipped `switch.ems_interventions_blocked` ON
        # (explicit "smart_rce hands off") — lets user manually drive Goodwe
        # via UI without smart_rce overwriting the change next tick.
        # **User-only** override flag, NOT combined `ems_interventions_blocked`
        # (which includes schedule engagement — skipping on that would deadlock:
        # schedule engaging would prevent applier from writing the engagement's
        # ems_mode to Goodwe, leaving inverter on stale state).
        if not schedule_result.ems_interventions_blocked_override:
            final_op = self._resolve_ems_operation(schedule_result.operation, grid_op)
            self._goodwe_ems_actuator.apply_if_changed(final_op)

        # ─── 4. WaterHeaterManager (no driven adapter — pure recommendation) ───
        # WaterHeaterReservedService computes reserved-power value per tick
        # from current collaborator state (RCE / PV forecast / weather);
        # passed as kwarg to keep WaterHeaterManager HASS-unaware.
        reserved_balanced_full = (
            self.water_heater_reserved_service.compute_current_value(
                WaterHeaterReservedInput(
                    rce_today=None,  # TODO: wire from self.rce_prices
                    pv_forecast_today=None,  # TODO: wire from energy_balance_service
                    weather_summary=None,  # TODO: wire from weather_listener
                )
            )
        )
        self.water_heater.update(
            state,
            self.grid_export.get_active_intervention(),
            battery_charge_allowed=charge_result.charge_allowed,
            reserved_balanced_full=reserved_balanced_full,
            prefer_battery_first=self.water_heater_reserved_service.prefer_battery_first,
            bonus_gate_on_w=self.water_heater_reserved_service.bonus_gate_on_w,
            bonus_gate_off_w=self.water_heater_reserved_service.bonus_gate_off_w,
        )

        # ─── 5. DodPolicy + persistence + logger + actuator ───
        # Order matters: save before apply (state persisted even if apply fails),
        # log after compute (debug log captures intent), actuator last
        # (Modbus write to inverter).
        self.dod_policy.update(
            state,
            ems_interventions_blocked=schedule_result.ems_interventions_blocked,
            start_charge_hour_override=charge_result.start_charge_hour_override,
            sale_planned=(
                self.battery_schedule_service.sale_planned_ahead(state.now)
                if state.now is not None
                else None
            ),
            reserve_floor=(
                self.battery_schedule_service.reserve_floor(state.now)
                if state.now is not None
                else None
            ),
            evening_sale_start=(
                self.battery_schedule_service.evening_all_out_start(state.now)
                if state.now is not None
                else None
            ),
        )
        self._dod_repository.save_if_changed()
        self._dod_logger.log_if_changed(state)
        self._dod_actuator.apply_if_changed()

        # ─── 6. External listeners (sensors subscribing to ems state) ───
        # Kept for HA consumers like binary_sensor + future sensors that
        # observe ems state through `async_add_listener`. Note: the
        # BatteryChargeCurrentActuator (Modbus write for charge_current) is
        # owned by BatteryChargeService and dispatched inside its update()
        # above — no Ems-level reference (encapsulation per bounded context).
        self._async_update_listeners()

    async def async_on_stop(self) -> None:
        """Lifecycle hook — drop GridExport intervention before shutdown.

        Application-layer cleanup: Ems is HASS-unaware (no `hass` import),
        so the method name avoids referencing HA. The driving adapter
        (ems_factory) wires this to EVENT_HOMEASSISTANT_STOP — Ems itself
        only knows "we're stopping, finalize state".

        GridExportManager._active is NOT persisted (per-hour decision; utility
        meter resets hourly anyway). If the process dies mid-intervention,
        the next start would have to re-establish from scratch — meanwhile
        the inverter sits in whatever mode/xset was last applied. We bail
        out cleanly here: reset_intervention() + apply neutral via
        GoodweEmsActuator so the inverter goes back to auto. Next start
        recomputes from fresh state.

        BatterySchedule + DodPolicy + BatteryCharge persist their state via
        Store and resume cleanly on reload — we don't touch them here. Future
        BatterySchedule slots (Etap 2A/2D long-running discharge / charge
        windows) MUST stay engaged across restart, so reset is GridExport-
        specific.

        Awaits scene.apply directly (not via run_background which auto-cancels
        on unload).
        """
        if not self.grid_export.intervention_active:
            return  # inverter already in auto — nothing to drop
        _LOGGER.info("Ems.async_on_stop — dropping GridExport intervention")
        self.grid_export.reset_intervention("stopping")
        await self._goodwe_ems_actuator.apply_now(
            EmsOperation.neutral(reason="stopping")
        )

    def update_rce(self, now: datetime, data: RcePrices) -> None:
        if not data:
            return
        self.rce_prices.update(now, data)
        self._refresh_charge_slots(now, data)
        self.update_hourly(now)

    def update_hourly(self, now: datetime) -> None:
        self.rce_prices.update_hourly(now)
        self.charge_slots.rotate_if_day_changed(now)
        self.battery_charge_service.refresh_start_charge(
            self.charge_slots.today_start, now
        )
        self.discharge_slots.update(self.rce_prices.rce_prices, now)
        if self.rce_prices.current_price is not None:
            self._async_update_listeners()

    def restore_rce_today(self, prices_attr: list[dict], now: datetime) -> None:
        """Restore today's RCE prices from sensor attributes."""
        self.rce_prices.restore_today(prices_attr, now)
        self._refresh_charge_slots(now, self.rce_prices.rce_prices)
        self.update_hourly(now)

    def restore_rce_tomorrow(self, prices_attr: list[dict], now: datetime) -> None:
        """Restore tomorrow's RCE prices from sensor attributes.

        `now` is required (caller passes `dt_util.now()`) so
        `BatteryChargeService.refresh_start_charge` compares plan dates
        against HA-aware local time. Ems stays HASS-unaware — caller
        injects the time source.
        """
        self.rce_prices.restore_tomorrow(prices_attr, now)
        self._refresh_charge_slots(now, self.rce_prices.rce_prices)

    def _refresh_charge_slots(self, now: datetime, rce_data: RcePrices | None) -> None:
        """Recompute charge_slots from RCE, then reconcile the charge-start override.

        Etap B'-2: replaces legacy YAML automation
        `copy-rce-start-charge-override-midnight`. The recompute itself is
        consequence-free; `refresh_start_charge` decides what reaches the
        policy — promoting a due tomorrow-plan first, then syncing unless the
        override was hand-set for today.
        """
        self.charge_slots.update(
            rce_data,
            self._heater_threshold(),
            self.battery_charge_service.charge_window_params,
        )
        self.battery_charge_service.refresh_start_charge(
            self.charge_slots.today_start, now
        )

    def build_evening_plan(self, *, for_tomorrow: bool) -> EveningPlan | None:
        """Plan an evening's discharge, or None when the inputs are not there.

        The two runs of the day plan the SAME evening from different vantage
        points, so they read different days:

        - the 22:05 run plans tomorrow evening, whose prices are today's
          `tomorrow`; the morning after it is unpublished, so no veto applies;
        - the afternoon run replans this evening from `today`, and now has
          tomorrow's morning available to veto it — when that morning sells
          at all (`_morning_may_sell`); None until that is known.

        Slots carry over midnight untouched (`roll_day` is disabled), which is
        what lets the earlier run write into the same `today` slots.
        """
        prices = self.rce_prices.rce_prices
        if prices is None:
            return None
        day_prices = prices.tomorrow if for_tomorrow else prices.today
        if day_prices is None:
            return None
        is_workday = self._is_workday(for_tomorrow=for_tomorrow)
        if is_workday is None:
            _LOGGER.warning("Evening plan skipped — workday calendar unavailable")
            return None
        morning = None if for_tomorrow else prices.tomorrow
        if morning is not None:
            may_sell = self._morning_may_sell(morning)
            if may_sell is None:
                return None  # tomorrow's high-RCE-day choice not made yet; retry
            if not may_sell:
                morning = None
        all_out_inputs, latched = self._evening_all_out_for(
            day_prices, is_workday=is_workday, for_tomorrow=for_tomorrow
        )
        return EveningPlan.for_day(
            day_prices.day,
            day_prices,
            is_workday=is_workday,
            tomorrow=morning,
            export_threshold=self.battery_schedule_service.export_threshold,
            all_out_inputs=all_out_inputs,
            latched_all_out=latched,
        )

    def _evening_all_out_for(
        self, prices: RceDayPrices, *, is_workday: bool, for_tomorrow: bool
    ) -> tuple[EveningAllOutInputs | None, tuple[int, ...]]:
        """Return the all-out valuation inputs, or the pair latched once T2 began.

        Winter workdays only: the summer T2 (19-22) has the sun's charge in
        the battery, which the T2 projection does not model. From the start of
        T2 the evening is not valued again (`EveningPlan.for_day`).
        """
        if not is_workday or not is_winter(prices.day):
            return None, ()
        now = self.last_input_state.now if self.last_input_state is not None else None
        if (
            not for_tomorrow
            and now is not None
            and now.hour >= evening_peak(prices.day).start
        ):
            return None, self.battery_schedule_service.evening_all_out_hours(now)
        if self._evening_all_out_inputs is None:
            return None, ()
        return self._evening_all_out_inputs(prices, tomorrow=for_tomorrow), ()

    def _morning_may_sell(self, tomorrow: RceDayPrices) -> bool | None:
        """Tell whether tomorrow morning may sell, so it may veto tonight.

        A high-RCE workday run as FULL (or FULL_SALE) charges the night to 100% and sells nothing of tonight's
        in the morning (`MorningDischargeService`): energy kept for it only
        replaces a T3 night purchase, so tonight's T2 hours stand on their own
        (user's decision 17.11.2026; on 16.11 the 08:00 price of 1536 vetoed
        the whole evening of a FULL day). None while the high-RCE-day choice for
        tomorrow is not made yet (it needs tomorrow's T1 reserve, from 14:00).
        """
        if not self._is_workday(for_tomorrow=True):
            return True
        schedule = self.battery_schedule_service
        if not is_high_rce_day(tomorrow.day, tomorrow, schedule.export_threshold):
            return True
        choice = schedule.high_rce_day_choice_for(tomorrow.day)
        if choice is None:
            return None
        # FULL_SALE (14.12.2026) sells in the morning what the night bought,
        # not what tonight keeps: no veto either.
        return choice.chosen is HighRceDayVariant.NORMAL

    async def replan_nearest_evening(self, now: datetime) -> EveningReplan | None:
        """Recompute and apply the plan for whichever evening comes next.

        Entry point for the dashboard button. Which evening that is follows
        `EveningPlan.plans_tomorrow_at`, the same rule the scheduled runs use
        — pressing the button mid-evening must not write tomorrow's windows
        into hours that are open right now.
        """
        for_tomorrow = self.battery_schedule_service.plans_tomorrow_at(now)
        plan = self.build_evening_plan(for_tomorrow=for_tomorrow)
        if plan is None:
            return None
        # Pressing the button is an explicit request, so it overrides a
        # hand-set evening — otherwise "recalculate" would do nothing exactly
        # when the user has most reason to press it.
        application = await self.battery_schedule_service.adopt_evening_plan(
            plan, now, force=True
        )
        self._async_update_listeners()
        return EveningReplan(
            plan=plan, application=application, for_tomorrow=for_tomorrow
        )

    @property
    def pace_charge_limit(self) -> float | None:
        """BMS charge current limit to pace charges by (A); None: the full pace.

        A cold battery gets 7 A instead of 18 (`pace_charge_limit`): the
        charge slots, the T3 plan, the PV charge start and the day-off rule
        all count with the slower charge. While the reading says nothing (a
        full battery) the night charge's limit stands in (user's decision
        01.12.2026): the day only warms the battery.
        """
        state = self.last_input_state
        if state is None:
            return None
        now = pace_charge_limit(state.battery_charge_limit, state.battery_soc)
        if now is not None:
            return now
        return self.battery_schedule_service.night_charge_limit_today

    @property
    def pace_charge_kwh_per_h(self) -> float | None:
        """Most the battery takes per hour at `pace_charge_limit`; None: unlimited."""
        return limited_charge_kwh_per_h(self.pace_charge_limit)

    @property
    def is_workday_today(self) -> bool:
        """Today's calendar; assumes workday when the sensor is unavailable.

        A workday's evening ends earlier, so assuming one moves the day
        switchover earlier — erring toward planning tomorrow a little sooner
        rather than writing into hours that are still open.
        """
        return self._is_workday(for_tomorrow=False) is not False

    @property
    def is_workday_tomorrow(self) -> bool:
        """Tomorrow's calendar; assumes workday when the sensor is unavailable."""
        return self._is_workday(for_tomorrow=True) is not False

    def _is_workday(self, *, for_tomorrow: bool) -> bool | None:
        """Workday flag for the planned day, None when the calendar is missing."""
        state = self.last_input_state
        if state is None:
            return None
        return state.is_workday_tomorrow if for_tomorrow else state.is_workday

    @property
    def charge_start_tomorrow(self) -> time | None:
        """Effective charge start for tomorrow — manual plan wins over the computed window.

        Joins the two aggregates the way the dashboard reads them: a plan the
        user pinned, or the window computed from tomorrow's RCE prices (None
        until those are published, around 14:00). A plan is always in the
        future here — `refresh_start_charge` promotes or drops it as soon as
        its day arrives.
        """
        plan = self.battery_charge_service.tomorrow_plan
        if plan is not None:
            return plan.value
        return self.charge_slots.tomorrow_start

    @property
    def charge_start_tomorrow_is_manual(self) -> bool:
        """True when tomorrow's start comes from a pinned plan, not from RCE."""
        return self.battery_charge_service.tomorrow_plan is not None

    async def set_charge_start_tomorrow(self, value: time) -> None:
        """Cross-aggregate command from `time.ems_battery_charge_start_hour_tomorrow`."""
        await self.battery_charge_service.set_tomorrow_plan(value)
        self._async_update_listeners()

    async def set_initial_charge_hours(self, value: int) -> None:
        """Cross-aggregate command from `select.ems_battery_initial_charge_hours`."""
        await self.battery_charge_service.set_initial_charge_hours(value)
        await self._apply_charge_param_change()

    async def set_charge_extend_threshold(self, value: float) -> None:
        """Cross-aggregate command from `number.ems_battery_charge_extend_threshold`."""
        await self.battery_charge_service.set_charge_extend_threshold(value)
        await self._apply_charge_param_change()

    async def set_charge_absolute_cheap_price(self, value: float) -> None:
        """Cross-aggregate command from `number.ems_battery_charge_absolute_cheap_price`."""
        await self.battery_charge_service.set_charge_absolute_cheap_price(value)
        await self._apply_charge_param_change()

    async def set_charge_base_window_shift_minutes(self, value: int) -> None:
        """Cross-aggregate command from `number.ems_battery_charge_base_window_shift`."""
        await self.battery_charge_service.set_charge_base_window_shift_minutes(value)
        await self._apply_charge_param_change()

    async def _apply_charge_param_change(self) -> None:
        """Recompute charge_slots + force-sync start after a user param change.

        Force-syncs `start_charge_hour_override` to the fresh today-window start
        AND clears every manual mark — today's, plus any plan pinned for
        tomorrow — because turning a knob is an explicit "recompute this for
        me" and a surviving plan would mask the result. This is also what
        makes the params actually effective today:
        the real charge decisions (charge_allowed time-gate, dod_policy +
        grid_export positive pre-charge windows) read start_charge_hour_override,
        NOT charge_slots directly. The automatic path (`_refresh_charge_slots`)
        stays deferential — it never clobbers a value the user set by hand.
        """
        self.charge_slots.update(
            self.rce_prices.rce_prices,
            self._heater_threshold(),
            self.battery_charge_service.charge_window_params,
        )
        await self.battery_charge_service.force_sync_start_charge(
            self.charge_slots.today_start
        )
        self._async_update_listeners()

    def _resolve_ems_operation(
        self, schedule_op: BatteryOperation, grid_op: EmsOperation
    ) -> EmsOperation:
        """Pick final inverter target — schedule beats grid intervention.

        Precedence (highest first):
        1. Schedule engaged (`schedule_op` not idle: scheduled slot or
           one-shot) → schedule wins. BatterySchedule engagements are
           explicit user/proposer intent (e.g. peak hour evening discharge
           to target_soc=33%); they preempt the per-hour intervention
           machinery to avoid mid-engagement races between POSITIVE/NEGATIVE
           and the engagement's own ems_mode.
        2. Grid intervention (`grid_op`) — POSITIVE/NEGATIVE recommendation
           from `GridExportManager` for the current hour.
        3. Neutral (auto) — implicit when grid_op is also neutral.

        `BatteryOperation` HAS-A `EmsOperation` (composition) — the schedule
        branch extracts `.ems_op` (pure inverter target). The
        `needs_charge_toggle` metadata in BatteryOperation is consumed
        separately by `BatteryChargePolicy` (not by GoodweEmsActuator).
        """
        if not schedule_op.is_idle:
            return schedule_op.ems_op
        return grid_op

    def _heater_threshold(self) -> float:
        """Read input_number.heater_rce_threshold from last InputState (with fallback).

        Used by `charge_slots.update` callsites. None when state hasn't been
        received yet (early startup) → DEFAULT_HEATER_RCE_THRESHOLD.
        """
        if (
            self.last_input_state is not None
            and self.last_input_state.heater_rce_threshold is not None
        ):
            return self.last_input_state.heater_rce_threshold
        return DEFAULT_HEATER_RCE_THRESHOLD

    def async_add_listener(self, update_callback: CALLBACK_TYPE) -> Callable[[], None]:
        def remove_listener() -> None:
            self._listeners.pop(remove_listener)

        self._listeners[remove_listener] = update_callback
        return remove_listener

    def _async_update_listeners(self) -> None:
        for update_callback in self._listeners.values():
            update_callback()


@dataclass(frozen=True)
class EveningReplan:
    """Outcome of an on-demand replan — what was decided and whether it landed.

    `outcome` distinguishes a plan that changed the slots from one that
    matched them already, and from one that stood down before a hand edit —
    the report says something different in each case.
    """

    plan: EveningPlan
    application: PlanApplication
    for_tomorrow: bool
