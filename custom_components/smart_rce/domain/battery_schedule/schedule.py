"""BatterySchedule aggregate root.

Drives `ems_interventions_blocked` and produces `BatteryOperation` per tick.

Eight named slots — four per day (today / tomorrow):

- CHARGE_MORNING      (cheap night/early-morning RCE hours, ~02-06)
- DISCHARGE_MORNING   (secondary morning peak; PV+battery hybrid via DISCHARGE_PV)
- CHARGE_AFTERNOON    (cheap afternoon RCE — pre-fill battery before evening
                       peak if PV is insufficient. April-September: 13-19;
                       other months: 13-16. User sets window manually per season.)
- DISCHARGE_EVENING_EARLY  (primary RCE peak; voice-call notification OK)
- DISCHARGE_EVENING_LATE   (second evening window — a later expensive hour
                            after a hold, e.g. peak at 19 then 21-22)
- DISCHARGE_T3_PEAK  (winter workday afternoon: sell in the T3 peak at 13 or 14
                      and buy back before T2 — `T3PeakPlan`; on a plan day it
                      also splits the CHARGE_AFTERNOON window around the sale)
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Final

from .commands import OneShotParamsCommand, SlotCommand
from .direction import MIN_CREDIBLE_LIMIT_A, Direction
from .entry import (
    BatteryScheduleEntry,
    DisengageReason,
    SlotBehavior,
    SlotKind,
    is_day_off,
)
from .events import (
    BatteryScheduleEvent,
    DayRolled,
    OneShotEnded,
    OneShotStarted,
    SlotDisengaged,
    SlotEngaged,
    T3SaleChecked,
)
from .morning_charge import MorningChargeFloor
from .morning_discharge import MorningDischargeBranch, MorningDischargePlan
from .oneshot import OneShotDisengageReason, OneShotOperation, OneShotParams
from .operation import BatteryOperation
from .session import SlotSession, UpcomingRun
from .t1_reserve import T1SocReserve
from .t3_peak import T3PeakPlan

if TYPE_CHECKING:
    from ..high_rce_day_choice import HighRceDayChoice

# Default of the export bar — the planners' long-standing 750 gross.
DEFAULT_EXPORT_THRESHOLD: Final[float] = MorningDischargePlan.EXPORT_THRESHOLD

# Store key of the single evening slot that predates the EARLY/LATE split.
_LEGACY_EVENING_KEY = "DISCHARGE_EVENING"

# Slots the evening proposer owns — edits to these are what "hand-set" means.
# MID joined on 17.10.2026: it was added to the planner (02.10) after this set.
_EVENING_KINDS = frozenset(
    {
        SlotKind.DISCHARGE_EVENING_XXEARLY,
        SlotKind.DISCHARGE_EVENING_XEARLY,
        SlotKind.DISCHARGE_EVENING_EARLY,
        SlotKind.DISCHARGE_EVENING_MID,
        SlotKind.DISCHARGE_EVENING_LATE,
    }
)


class BatterySchedule:
    """Aggregate root — one entry per `SlotKind` × 2 days + optional one-shot.

    Plus two state fields that drive `ems_interventions_blocked`:
    - `_currently_engaging` (persisted): which slot is currently being executed
      by the orchestrator (set by `compute_operation`).
    - `_interventions_blocked_override` (persisted): user-driven manual override
      from `switch.ems_interventions_blocked`.

    Combined via OR with `_oneshot is not None`: any reason → interventions
    blocked → DodPolicy stays at DoD=90 and GridExportManager steps aside.

    Midnight roll: tomorrow_* → today_*, tomorrow_* reset to disabled defaults.
    Implemented in `roll_day()`; called by `compute_operation` on date change
    (currently disabled — today's slots persist across midnight).

    A plain class rather than a dataclass: an aggregate is compared by identity,
    and the constructor takes exactly what `from_dict` restores.
    """

    CHECKPOINT_EVERY: Final[timedelta] = timedelta(minutes=15)

    def __init__(
        self,
        *,
        today: dict[SlotKind, BatteryScheduleEntry] | None = None,
        tomorrow: dict[SlotKind, BatteryScheduleEntry] | None = None,
        last_seen_date: date | None = None,
        currently_engaging: SlotKind | None = None,
        interventions_blocked_override: bool = False,
        last_disengaged_at: datetime | None = None,
        oneshot: OneShotOperation | None = None,
        oneshot_params: dict[Direction, OneShotParams] | None = None,
        evening_hand_set_day: date | None = None,
        t1_reserve: T1SocReserve | None = None,
        sessions: list[SlotSession] | None = None,
        evening_day: date | None = None,
        export_threshold: float | None = None,
        high_rce_day_latch: tuple[date, str] | None = None,
        high_rce_day_valuation: dict[str, Any] | None = None,
        t3_peak_latch: T3PeakPlan | None = None,
        night_charge_limit: tuple[date, float] | None = None,
        evening_all_out: tuple[date, int] | None = None,
    ) -> None:
        self._today: dict[SlotKind, BatteryScheduleEntry] = (
            dict(today)
            if today is not None
            else BatteryScheduleEntry.defaults_for_all_kinds()
        )
        self._tomorrow: dict[SlotKind, BatteryScheduleEntry] = (
            dict(tomorrow)
            if tomorrow is not None
            else BatteryScheduleEntry.defaults_for_all_kinds()
        )
        self.last_seen_date = last_seen_date
        self._currently_engaging = currently_engaging
        self._interventions_blocked_override = interventions_blocked_override
        # When a slot or one-shot disengages, records the timestamp so consumers
        # can ask `is_active_this_hour(now)` — GridExportManager uses this to
        # step aside in the clock hour following any smart_rce intervention.
        self._last_disengaged_at = last_disengaged_at
        # One-shot operation state: when set, beats every scheduled slot. Auto-
        # clears in compute_operation on target_reached / expired, or via
        # cancel_oneshot() on user button.
        self._oneshot = oneshot
        self._oneshot_params: dict[Direction, OneShotParams] = (
            oneshot_params
            if oneshot_params is not None
            else OneShotParams.defaults_by_direction()
        )
        # Day on which the user last edited an evening slot by hand. The proposer
        # stands down while this equals today, so an automatic run never quietly
        # undoes a deliberate change. A date rather than a flag: it expires on its
        # own at midnight, with no clearing step that a restart could miss.
        self._evening_hand_set_day = evening_hand_set_day
        # Latest forecast-derived T1 reserve, kept with the day it is for. The
        # auto morning charge uses it as its target. Persisted so a restart in
        # the night — when the forecast has not been rebuilt yet — still charges
        # to the evening's figure rather than to the slot's fallback.
        self._t1_reserve = t1_reserve
        # What `to_dict` writes. Between 07:00 and 13:00 the reserve moves
        # nearly every minute; the night only needs the evening figure, so the
        # stored copy follows at most every CHECKPOINT_EVERY (immediately when
        # the day, variant or window changes).
        self._t1_reserve_checkpoint = t1_reserve
        self._t1_reserve_checkpoint_at: datetime | None = None
        # The automatic morning discharge plans by day — today's, and from the
        # afternoon tomorrow's (evening preview, hold rule). In memory only:
        # rebuilt within a minute of a restart from the forecast and prices.
        self._morning_discharge: dict[date, MorningDischargePlan] = {}
        self._morning_charge_floor: dict[date, MorningChargeFloor] = {}
        # A high-RCE workday's choice between a full battery and a normal day
        # (`HighRceDayChoice`), by day — in memory, rebuilt every minute.
        self._high_rce_day_choice: dict[date, HighRceDayChoice] = {}
        # The variant latched when the day's night charge started: from then
        # on the battery level reflects the choice itself, so recomputing
        # from it would flip a full night into a morning sale of what the
        # night bought. Persisted, so a restart in the morning keeps it.
        self._high_rce_day_latch = high_rce_day_latch
        # The valuation the latch was made on (`HighRceDayChoice.to_dict`),
        # kept as data: after 07:00 the profile covers only the hours still
        # ahead, so a recomputed valuation drifts. Persisted with the latch.
        self._high_rce_day_valuation = high_rce_day_valuation
        # Today's afternoon T3 sale. Recomputed every minute until its first
        # hour (13:00), then latched — persisted, so a restart in the middle of
        # the afternoon keeps the sale and the split charge window.
        self._t3_peak: dict[date, T3PeakPlan] = {}
        self._t3_peak_latch = t3_peak_latch
        # The lowest BMS charge limit the night charge ran at, below the plateau,
        # by day (user's decision 01.12.2026): the day only warms the battery,
        # so it is the cautious pace for a charge planned later on while the
        # reading itself says nothing (a full battery). Persisted.
        self._night_charge_limit = night_charge_limit
        # The evening the planner sent all out, and the first hour of its pair
        # (user's decision 14.12.2026): the T2 hours before the pair hold the
        # battery (`DodPolicy`). Cleared by a hand edit of an evening slot — the
        # user then owns the evening. Persisted: a restart at 16:30 must still
        # hold the battery for a 17:00 pair.
        self._evening_all_out = evening_all_out
        # Today's slot engagements, for the dashboard. Persisted so a restart
        # in the middle of the day — or of a session — keeps what already ran.
        self._sessions: list[SlotSession] = list(sessions or [])
        # The evening the evening slots describe (plan or hand edit). The slots
        # are one set for every day, and tomorrow's plan may be written while
        # today still has evening hours left; a later evening's slots stay
        # still until their day. None (before 17.10.2026): any day.
        self._evening_day = evening_day
        # The user's bar (gross PLN/MWh) above which selling stored energy beats
        # keeping it — both planners and the hold rule read it. One knob,
        # `number.ems_export_threshold` (17.10.2026; was 750 in code twice).
        self._export_threshold = (
            export_threshold
            if export_threshold is not None
            else DEFAULT_EXPORT_THRESHOLD
        )

    @property
    def ems_interventions_blocked(self) -> bool:
        """True when smart_rce's internal interventions should step aside.

        Any of: user manually flipped the override, orchestrator engaged a
        scheduled slot, or a one-shot operation is active. All three make
        DodPolicy stay at DoD=90 and GridExportManager step aside.
        """
        return (
            self._interventions_blocked_override
            or self._currently_engaging is not None
            or self._oneshot is not None
        )

    @property
    def ems_interventions_blocked_override(self) -> bool:
        """User-controlled override flag (independent of slot engagement).

        The combined `ems_interventions_blocked` property is True when EITHER
        the user flipped this override OR a slot is currently engaging. This
        accessor exposes only the user-driven half.
        """
        return self._interventions_blocked_override

    @property
    def currently_engaging(self) -> SlotKind | None:
        """Slot currently being executed by the orchestrator (None when idle)."""
        return self._currently_engaging

    @property
    def oneshot(self) -> OneShotOperation | None:
        """Active one-shot operation, or None when idle."""
        return self._oneshot

    def oneshot_params(self, direction: Direction) -> OneShotParams:
        """User-editable one-shot defaults for the given direction."""
        return self._oneshot_params[direction]

    def current_operation(self) -> BatteryOperation:
        """Read-only snapshot of the BatteryOperation implied by current state.

        Precedence mirrors `compute_operation`: one-shot > scheduled engaging
        slot > idle. Pure read — no mutation. Use case: post-reload
        reconstruction of `BatteryScheduleService._last_op` (before first
        `compute_operation` tick has a chance to set it). compute_operation
        keeps its own inline branches because it also mutates aggregate state
        on engage/disengage transitions.
        """
        if self._oneshot is not None:
            return self._oneshot.to_battery_operation()
        if self._currently_engaging is not None:
            entry = self._today[self._currently_engaging]
            return entry.to_battery_operation()
        return BatteryOperation.idle()

    def set_ems_interventions_blocked_override(self, value: bool) -> bool:
        """Idempotent mutator for the user-controlled override flag — True if changed."""
        if self._interventions_blocked_override == value:
            return False
        self._interventions_blocked_override = value
        return True

    def is_active_this_hour(self, now: datetime) -> bool:
        """Return True if a slot/one-shot is engaging OR disengaged within current clock hour.

        Used by `GridExportManager.update` to step aside in the post-intervention
        cleanup window (rest of the clock hour after a smart_rce slot disengaged
        — avoids racing the inverter back to intervention state immediately
        after we cleaned up).
        """
        if self._currently_engaging is not None or self._oneshot is not None:
            return True
        if self._last_disengaged_at is None:
            return False
        return self._last_disengaged_at.replace(
            minute=0, second=0, microsecond=0
        ) == now.replace(minute=0, second=0, microsecond=0)

    # ─── Slot accessors ───

    def today_entries(self) -> dict[SlotKind, BatteryScheduleEntry]:
        return dict(self._today)

    def tomorrow_entries(self) -> dict[SlotKind, BatteryScheduleEntry]:
        return dict(self._tomorrow)

    def today_entry_for(self, kind: SlotKind) -> BatteryScheduleEntry:
        return self._today[kind]

    def tomorrow_entry_for(self, kind: SlotKind) -> BatteryScheduleEntry:
        return self._tomorrow[kind]

    def apply_manual_slot_command(self, cmd: SlotCommand, *, today: date) -> bool:
        """Apply a command the USER issued, marking evening slots as hand-set.

        Separate entry point from `apply_slot_command` so provenance follows
        from which method was called, rather than from a flag that a caller
        could forget to pass.
        """
        changed = self.apply_slot_command(cmd)
        if changed and cmd.scope == "today" and cmd.kind in _EVENING_KINDS:
            self._evening_hand_set_day = today
            self.stamp_evening(today)
            self._evening_all_out = None
        return changed

    @property
    def export_threshold(self) -> float:
        return self._export_threshold

    def set_export_threshold(self, value: float) -> bool:
        """Set the export bar (gross PLN/MWh). True if changed."""
        if self._export_threshold == value:
            return False
        self._export_threshold = value
        return True

    def stamp_evening(self, day: date) -> bool:
        """Date the evening slots to the evening they now describe. True if changed."""
        if self._evening_day == day:
            return False
        self._evening_day = day
        return True

    def evening_end_on(self, day: date) -> time | None:
        """End of the last enabled evening slot set for `day`, None if none.

        Slots dated to a later evening do not count — they are tomorrow's.
        """
        if self._evening_day is not None and self._evening_day > day:
            return None
        ends = [
            entry.end
            for kind, entry in self._today.items()
            if kind in _EVENING_KINDS and entry.enabled
        ]
        return max(ends, default=None)

    def evening_windows_on(self, day: date) -> list[BatteryScheduleEntry]:
        """Evening slots that run on `day` as the orchestrator would, in window order.

        The slots are one set for every day: a later-dated evening stands until
        its day, otherwise tonight's hours repeat.
        """
        entries = (self._effective_entry(kind, day) for kind in _EVENING_KINDS)
        return sorted((e for e in entries if e.enabled), key=lambda e: e.start)

    def set_evening_all_out(self, day: date, start: int | None) -> bool:
        """Record (or with None drop) the all-out pair of `day`'s evening. True if changed."""
        record = (day, start) if start is not None else None
        if self._evening_all_out == record:
            return False
        self._evening_all_out = record
        return True

    def evening_all_out_start_on(self, day: date) -> int | None:
        """First hour of `day`'s all-out pair while its slot still holds it, else None.

        The slot check guards against the pair's window having moved since
        (an edit that bypassed the hand-set path, a later plan): the hold must
        never keep the battery for a sale that is no longer set.
        """
        if self._evening_all_out is None or self._evening_all_out[0] != day:
            return None
        start = self._evening_all_out[1]
        entry = self._effective_entry(SlotKind.DISCHARGE_EVENING_EARLY, day)
        if not entry.enabled or entry.start != time(start):
            return None
        return start

    def evening_all_out_hours_on(self, day: date) -> tuple[int, ...]:
        """Return the hours of `day`'s all-out sale while its slot holds it, else ()."""
        start = self.evening_all_out_start_on(day)
        if start is None:
            return ()
        entry = self._effective_entry(SlotKind.DISCHARGE_EVENING_EARLY, day)
        return tuple(range(start, entry.end.hour))

    def evening_is_hand_set_on(self, day: date) -> bool:
        """Tell whether the user edited an evening slot by hand on `day`."""
        return self._evening_hand_set_day == day

    def release_evening_to_proposer(self) -> bool:
        """Drop the hand-set mark so automatic runs own the evening again."""
        if self._evening_hand_set_day is None:
            return False
        self._evening_hand_set_day = None
        return True

    def set_t1_reserve(self, reserve: T1SocReserve, now: datetime) -> bool:
        """Remember the latest T1 reserve. True if it changed.

        The stored checkpoint moves along only when the reserve switches day,
        variant or window, or once CHECKPOINT_EVERY has passed since the last.
        """
        if self._t1_reserve == reserve:
            return False
        self._t1_reserve = reserve
        if (
            not reserve.same_slot_as(self._t1_reserve_checkpoint)
            or self._t1_reserve_checkpoint_at is None
            or now - self._t1_reserve_checkpoint_at >= self.CHECKPOINT_EVERY
        ):
            self._t1_reserve_checkpoint = reserve
            self._t1_reserve_checkpoint_at = now
        return True

    def t1_reserve_for(self, day: date) -> T1SocReserve | None:
        """Return the remembered reserve when it is for `day`, else None."""
        reserve = self._t1_reserve
        return reserve if reserve is not None and reserve.day == day else None

    @property
    def t1_reserve(self) -> T1SocReserve | None:
        """Latest remembered reserve, whatever day it is for."""
        return self._t1_reserve

    def set_morning_discharge(
        self, plan: MorningDischargePlan | None, *, day: date | None = None
    ) -> bool:
        """Remember the plan for its day (None + `day`: no plan). True if changed.

        Plans older than the day before are dropped.
        """
        key = plan.day if plan is not None else day
        if key is None:
            return False
        if self._morning_discharge.get(key) == plan:
            return False
        if plan is None:
            del self._morning_discharge[key]
        else:
            self._morning_discharge[key] = plan
        horizon = key - timedelta(days=1)
        for old in [d for d in self._morning_discharge if d < horizon]:
            del self._morning_discharge[old]
        return True

    def morning_discharge_for(self, day: date) -> MorningDischargePlan | None:
        """Return the plan for `day`, None when there is none."""
        return self._morning_discharge.get(day)

    def set_morning_charge_floor(
        self, day: date, floor: MorningChargeFloor | None
    ) -> bool:
        """Remember `day`'s weak-sun floor (None: none). True if changed.

        Floors older than the day before are dropped.
        """
        if self._morning_charge_floor.get(day) == floor:
            return False
        if floor is None:
            del self._morning_charge_floor[day]
        else:
            self._morning_charge_floor[day] = floor
        horizon = day - timedelta(days=1)
        for old in [d for d in self._morning_charge_floor if d < horizon]:
            del self._morning_charge_floor[old]
        return True

    def morning_charge_floor_for(self, day: date) -> MorningChargeFloor | None:
        """Return `day`'s weak-sun floor, None when there is none."""
        return self._morning_charge_floor.get(day)

    def night_floor_for(self, day: date) -> MorningChargeFloor | None:
        """Return the night charge's floor: none on a high-RCE day run as a normal one.

        A high-RCE day's floor lifts the night to 100 (`MorningChargeFloor`);
        when `HighRceDayChoice` picked the normal day, the night charges to the
        T1 reserve alone and the morning sale runs.
        """
        floor = self._morning_charge_floor.get(day)
        if (
            floor is not None
            and floor.high_rce_day
            and self.high_rce_day_runs_normal(day)
        ):
            return None
        return floor

    def set_high_rce_day_choice(
        self, day: date, choice: HighRceDayChoice | None
    ) -> bool:
        """Remember `day`'s high-RCE-day choice (None: not a high-RCE day). True if changed."""
        if self._high_rce_day_choice.get(day) == choice:
            return False
        if choice is None:
            del self._high_rce_day_choice[day]
        else:
            self._high_rce_day_choice[day] = choice
        horizon = day - timedelta(days=1)
        for old in [d for d in self._high_rce_day_choice if d < horizon]:
            del self._high_rce_day_choice[old]
        return True

    def high_rce_day_choice_for(self, day: date) -> HighRceDayChoice | None:
        return self._high_rce_day_choice.get(day)

    def high_rce_day_runs_normal(self, day: date) -> bool:
        """Tell whether `day` is a high-RCE day run as a normal one."""
        choice = self._high_rce_day_choice.get(day)
        return choice is not None and choice.chosen == "normal"

    def high_rce_day_latched(self, day: date) -> str | None:
        """Return the variant latched for `day` at its night charge's start, if any."""
        if self._high_rce_day_latch is None or self._high_rce_day_latch[0] != day:
            return None
        return self._high_rce_day_latch[1]

    def latch_high_rce_day(
        self,
        day: date,
        variant: str | None,
        valuation: dict[str, Any] | None = None,
    ) -> bool:
        """Latch `day`'s variant and its valuation (None: clear). True if changed."""
        latch = (day, variant) if variant is not None else None
        if latch is None and self.high_rce_day_latched(day) is None:
            return False
        if latch == self._high_rce_day_latch:
            return False
        self._high_rce_day_latch = latch
        self._high_rce_day_valuation = valuation if latch is not None else None
        return True

    def high_rce_day_valuation(self, day: date) -> dict[str, Any] | None:
        """Return the valuation `day`'s latch was made on, None when not kept."""
        if self.high_rce_day_latched(day) is None:
            return None
        return self._high_rce_day_valuation

    def set_t3_peak(self, day: date, plan: T3PeakPlan | None) -> bool:
        """Remember `day`'s afternoon T3 sale (None: none). True if changed."""
        if self._t3_peak.get(day) == plan:
            return False
        if plan is None:
            del self._t3_peak[day]
        else:
            self._t3_peak[day] = plan
        for old in [d for d in self._t3_peak if d < day - timedelta(days=1)]:
            del self._t3_peak[old]
        return True

    def t3_peak_for(self, day: date) -> T3PeakPlan | None:
        """Return `day`'s afternoon T3 sale: the latched one first."""
        if self._t3_peak_latch is not None and self._t3_peak_latch.day == day:
            return self._t3_peak_latch
        return self._t3_peak.get(day)

    def t3_peak_latched(self, day: date) -> bool:
        return self._t3_peak_latch is not None and self._t3_peak_latch.day == day

    def latch_t3_peak(self, plan: T3PeakPlan | None) -> bool:
        """Freeze today's T3 sale at its first hour (None: clear). True if changed."""
        if plan == self._t3_peak_latch:
            return False
        self._t3_peak_latch = plan
        return True

    # ─── Read models for the dashboard ───

    def sessions_on(self, day: date) -> list[SlotSession]:
        """Sessions started on `day`, plus one still open from before.

        An open session reports the target in force now: auto slots recompute
        theirs every minute.
        """
        return [
            session.with_target(self._effective_entry(session.slot, day).target_soc)
            if session.is_open
            else session
            for session in self._sessions
            if session.is_open or session.started_at.date() == day
        ]

    def upcoming_runs(
        self,
        now: datetime,
        soc: float,
        *,
        is_workday: bool | None,
        day: date | None = None,
        charge_limit_a: float | None = None,
    ) -> list[UpcomingRun]:
        """List the auto-slot runs still ahead on `day` (default today), in window order.

        Each run starts from the level the previous one heads for — the night
        charge decides where the morning discharge starts from. A slot engaged
        right now is a session, not a run, but its target still carries over.
        `is_workday` is `day`'s calendar. For tomorrow (the evening preview)
        the first run starts from the SoC now.
        """
        day = now.date() if day is None else day
        entries = sorted(
            (
                entry
                for kind in SlotKind
                if (
                    kind.profile.auto_target
                    or kind.profile.planned
                    or kind.profile.t3_peak
                    or kind is SlotKind.CHARGE_AFTERNOON
                )
                and self._takes_part(kind, day, is_workday)
                for entry in self._upcoming_entries(kind, day, now)
            ),
            key=lambda entry: entry.start,
        )
        runs: list[UpcomingRun] = []
        for entry in entries:
            if (
                day == now.date()
                and entry.kind is self._currently_engaging
                and entry.start <= now.time() < entry.end
            ):
                soc = entry.target_soc
                continue
            run = self._upcoming_run(
                entry,
                now,
                day,
                soc,
                always=self._is_t3_pre_charge(entry, day),
                charge_limit_a=charge_limit_a,
            )
            if run is not None:
                runs.append(run)
                soc = run.target_soc
        return runs

    def _upcoming_entries(
        self, kind: SlotKind, day: date, now: datetime
    ) -> list[BatteryScheduleEntry]:
        """`kind`'s windows on `day` as the read model shows them.

        The afternoon charge around a 14:00 T3 sale runs twice — before the
        sale and after it — and both stand on the chart until the first is
        over (user, 25.11.2026: the plan visible ahead, as the night charge is).
        """
        entry = self._effective_entry(kind, day)
        if kind is not SlotKind.CHARGE_AFTERNOON:
            return [entry]
        t3 = self.t3_peak_for(day)
        own = self._today[kind]
        if (
            t3 is None
            or t3.day_off
            or not t3.pre_charge
            or not own.enabled
            or not self._today[SlotKind.DISCHARGE_T3_PEAK].enabled
            or own.start >= t3.start
            or (day == now.date() and now.time() >= t3.start)
        ):
            return [entry]
        before = (
            own.with_window(own.start, t3.start)
            .with_target_soc(100.0)
            .with_behavior(SlotBehavior.IMMEDIATE)
        )
        return [before, entry]

    def _is_t3_pre_charge(self, entry: BatteryScheduleEntry, day: date) -> bool:
        """Tell whether `entry` is the charge right before a T3 sale.

        The runs chain each target into the next start, blind to what the house
        draws in between: after a night charge to 100% the charge before a
        13:00-14:00 sale would look needless, though the house has taken the
        battery down through T1 by then.
        """
        t3 = self.t3_peak_for(day)
        return (
            t3 is not None
            and t3.pre_charge
            and entry.kind is SlotKind.CHARGE_AFTERNOON
            and entry.end == t3.start
        )

    @staticmethod
    def _upcoming_run(
        entry: BatteryScheduleEntry,
        now: datetime,
        day: date,
        soc: float,
        *,
        always: bool = False,
        charge_limit_a: float | None = None,
    ) -> UpcomingRun | None:
        if not entry.enabled or not (always or entry.needs_run_from(soc)):
            return None
        end = datetime.combine(day, entry.end, tzinfo=now.tzinfo)
        if now >= end:
            return None
        window_start = datetime.combine(day, entry.start, tzinfo=now.tzinfo)
        start = window_start
        if entry.behavior == SlotBehavior.DELAYED_TO_END:
            lead = (
                entry.time_to_complete_at(soc, charge_limit_a)
                + entry.kind.profile.delayed_lead_sec
            )
            start = max(window_start, end - timedelta(seconds=lead))
        return UpcomingRun(
            slot=entry.kind,
            window_start=window_start,
            start=start,
            end=end,
            start_soc=soc,
            target_soc=entry.target_soc,
        )

    def apply_slot_command(self, cmd: SlotCommand) -> bool:
        """Apply a slot Command to the targeted entry. True if entry changed.

        Aggregate owns the read-modify-write lifecycle and dict storage;
        Command owns the transformation (`apply_to_entry`). New editable
        field = new Command class (no changes here). Caller is responsible
        for persisting via repo.save_if_changed().

        `BatteryScheduleEntry.__post_init__` validates invariants (target_soc
        range, start < end when enabled) and raises ValueError on bad input.
        """
        target = self._today if cmd.scope == "today" else self._tomorrow
        current = target[cmd.kind]
        new_entry = cmd.apply_to_entry(current)
        if new_entry == current:
            return False
        target[cmd.kind] = new_entry
        return True

    # ─── One-shot lifecycle ───

    def start_oneshot(
        self, direction: Direction, now: datetime
    ) -> list[BatteryScheduleEvent]:
        """Start one-shot using stored params for given direction. Emits OneShotStarted.

        No-op if a one-shot is already active (returns empty events list).
        Builds end_at by combining stored `end_time` (time-of-day) with
        `now.date()`. If end_time <= now.time(), rolls to next day — handles
        cross-midnight ("discharge until 06:00" started at 22:00 → tomorrow
        06:00).
        """
        if self._oneshot is not None:
            return []
        params = self._oneshot_params[direction]
        end_at = datetime.combine(now.date(), params.end_time, tzinfo=now.tzinfo)
        if end_at <= now:
            end_at = end_at + timedelta(days=1)
        op = OneShotOperation(
            direction=direction,
            target_soc=params.target_soc,
            end_at=end_at,
            started_at=now,
        )
        self._oneshot = op
        return [OneShotStarted(operation=op, at=now)]

    def cancel_oneshot(self, now: datetime) -> list[BatteryScheduleEvent]:
        """Cancel active one-shot. Emits OneShotEnded(reason='cancelled') if was active."""
        if self._oneshot is None:
            return []
        cancelled = self._oneshot
        self._oneshot = None
        self._last_disengaged_at = now
        return [
            OneShotEnded(
                operation=cancelled,
                reason=OneShotDisengageReason.CANCELLED,
                at=now,
            )
        ]

    def apply_oneshot_command(self, cmd: OneShotParamsCommand) -> bool:
        """Update stored one-shot params via Command. True if changed.

        Aggregate owns the dict storage; Command owns the transformation
        (`apply_to_params`). New editable param field = new Command class
        with no change here (Open/Closed).
        """
        current = self._oneshot_params[cmd.direction]
        new = cmd.apply_to_params(current)
        if new == current:
            return False
        self._oneshot_params[cmd.direction] = new
        return True

    # ─── compute_operation — pure decision function w/ aggregate state mutations ───

    def compute_operation(
        self,
        now: datetime,
        current_soc: float,
        *,
        is_workday: bool | None = None,
        charge_limit_a: float | None = None,
    ) -> tuple[BatteryOperation, list[BatteryScheduleEvent]]:
        """Decide BatteryOperation + emit domain events for what changed.

        Mutates aggregate state:
        - `last_seen_date` set to `now.date()` (rolls tomorrow→today on date change)
        - `_currently_engaging` flipped on engage/disengage

        Hysteresis: once `_currently_engaging` is set, keep engaging that slot
        until target_reached OR out-of-window OR slot disabled. Prevents
        flicker when SoC change rate diverges from the rate estimate.

        Precedence (when no current engagement, multiple slots in window):
        DISCHARGE_EVENING_EARLY > DISCHARGE_MORNING > CHARGE_AFTERNOON > CHARGE_MORNING
        > CHARGE_MORNING_AUTO (see `SlotKind.by_precedence()` — last wins).

        Auto-target slots run on an effective entry whose target is the
        remembered morning target (see `_effective_entry`), and stay out on a
        day `is_workday` reports as off. Unknown (None) counts as a workday:
        a needless charge costs only round-trip losses, a missed one a T1 hour.
        `charge_limit_a` (the BMS charge current limit) paces DELAYED_TO_END
        charges.
        """
        events: list[BatteryScheduleEvent] = []

        # 1. Day roll detection
        # TODO: temporarily disabled — today's slots persist across midnight so
        # user's customizations apply every day until explicit edit. Tomorrow
        # tab in UI is currently vestigial. Switch to Option B (tomorrow =
        # deepcopy(today) on roll) when we want tomorrow-overrides back.
        if self.last_seen_date is not None and self.last_seen_date != now.date():
            events.append(DayRolled(from_date=self.last_seen_date, to_date=now.date()))
            # self.roll_day()  # disabled — see TODO above
        self.last_seen_date = now.date()
        self._drop_sessions_before(now.date())

        # 2. One-shot — precedence #0 (beats every scheduled slot).
        # Auto-clears on target_reached/expired; falls through to scheduled
        # logic after clearing so a scheduled slot can immediately take over
        # if it's in-window.
        if self._oneshot is not None:
            reason = self._oneshot_disengage_reason(now, current_soc)
            if reason is None:
                return self._oneshot.to_battery_operation(), events
            events.append(OneShotEnded(operation=self._oneshot, reason=reason, at=now))
            self._oneshot = None
            self._last_disengaged_at = now

        # 3. Already engaging? Stick until target_reached / window_ended / disabled.
        self._note_night_charge_limit(now.date(), charge_limit_a)
        if self._currently_engaging is not None:
            cut = self._check_t3_sale(now, current_soc, charge_limit_a, events)
            entry = self._effective_entry(self._currently_engaging, now.date(), now)
            disengage_reason = (
                DisengageReason.CHARGE_LIMIT
                if cut
                else entry.disengage_reason(now, current_soc)
            )
            if disengage_reason is None:
                # Stay engaged — sticky hysteresis trumps DELAYED_TO_END flicker.
                return entry.to_battery_operation(), events
            events.append(
                SlotDisengaged(
                    slot=self._currently_engaging,
                    soc=current_soc,
                    at=now,
                    reason=disengage_reason,
                    target_soc=entry.target_soc,
                    target_source=self._target_source(entry.kind, now.date()),
                    day_off=is_day_off(now.date(), is_workday),
                )
            )
            self._close_session(
                self._currently_engaging,
                now,
                current_soc,
                entry.target_soc,
                disengage_reason,
            )
            self._currently_engaging = None
            self._last_disengaged_at = now
            # Fall through — another slot might be ready to engage immediately.

        # 4. Find highest-precedence slot that should engage NOW.
        engaging_entry = self._find_engaging_entry(
            now, current_soc, is_workday, charge_limit_a
        )
        if engaging_entry is not None:
            events.append(
                SlotEngaged(
                    slot=engaging_entry.kind,
                    soc=current_soc,
                    at=now,
                    target_soc=engaging_entry.target_soc,
                    target_source=self._target_source(engaging_entry.kind, now.date()),
                    day_off=is_day_off(now.date(), is_workday),
                )
            )
            self._currently_engaging = engaging_entry.kind
            self._sessions.append(
                SlotSession(
                    slot=engaging_entry.kind,
                    started_at=now,
                    start_soc=current_soc,
                    target_soc=engaging_entry.target_soc,
                )
            )
            return engaging_entry.to_battery_operation(), events

        return BatteryOperation.idle(), events

    def _note_night_charge_limit(self, day: date, charge_limit_a: float | None) -> None:
        """Keep the lowest limit the running night charge reads below the plateau."""
        if (
            self._currently_engaging is not SlotKind.CHARGE_MORNING_AUTO
            or charge_limit_a is None
            or charge_limit_a < MIN_CREDIBLE_LIMIT_A
        ):
            return
        noted = self.night_charge_limit_for(day)
        if noted is None or charge_limit_a < noted:
            self._night_charge_limit = (day, charge_limit_a)

    def night_charge_limit_for(self, day: date) -> float | None:
        """Return the lowest BMS limit `day`'s night charge ran at; None: none."""
        if self._night_charge_limit is None or self._night_charge_limit[0] != day:
            return None
        return self._night_charge_limit[1]

    def _check_t3_sale(
        self,
        now: datetime,
        soc: float,
        charge_limit_a: float | None,
        events: list[BatteryScheduleEvent],
    ) -> bool:
        """Check the running T3 sale once at its level; True when it stops there.

        It stops when the charge after it would not refill (a cold battery).
        The checked plan stays for the rest of the day: a cut sale does not
        come back. The refill still waits for the hour after the sale (user's
        decision 30.11.2026): the hour is settled as a whole, so charging in
        it would buy back what it exported at the sale's price, while from
        the next hour the import is a T3 purchase.
        """
        if self._currently_engaging is not SlotKind.DISCHARGE_T3_PEAK:
            return False
        day = now.date()
        t3 = self.t3_peak_for(day)
        if t3 is None or not t3.due_check(soc):
            return False
        checked = t3.checked_at(charge_limit_a)
        if self.t3_peak_latched(day):
            self._t3_peak_latch = checked
        else:
            self._t3_peak[day] = checked
        events.append(
            T3SaleChecked(
                soc=soc, at=now, charge_limit_a=charge_limit_a, cut=checked.cut
            )
        )
        return checked.cut

    def _drop_sessions_before(self, day: date) -> None:
        """Forget sessions from earlier days; an open one stays until it closes."""
        kept = [s for s in self._sessions if s.is_open or s.started_at.date() >= day]
        if len(kept) != len(self._sessions):
            self._sessions = kept

    def _oneshot_disengage_reason(
        self, now: datetime, current_soc: float
    ) -> OneShotDisengageReason | None:
        if self._oneshot is None:
            return None
        if self._oneshot.is_expired(now):
            return OneShotDisengageReason.EXPIRED
        if self._oneshot.target_reached(current_soc):
            return OneShotDisengageReason.TARGET_REACHED
        return None

    def _close_session(
        self,
        slot: SlotKind,
        at: datetime,
        soc: float,
        target_soc: float,
        reason: DisengageReason,
    ) -> None:
        """Close the open session of `slot`; none open (pre-upgrade) = nothing."""
        for i in range(len(self._sessions) - 1, -1, -1):
            session = self._sessions[i]
            if session.slot is slot and session.is_open:
                self._sessions[i] = session.closed(at, soc, target_soc, reason)
                return

    def _find_engaging_entry(
        self,
        now: datetime,
        current_soc: float,
        is_workday: bool | None,
        charge_limit_a: float | None,
    ) -> BatteryScheduleEntry | None:
        candidates = [
            self._effective_entry(k, now.date(), now)
            for k in SlotKind.by_precedence()
            if self._takes_part(k, now.date(), is_workday)
        ]
        engaging = [
            e
            for e in candidates
            if e.should_apply_now(now, current_soc, charge_limit_a)
        ]
        return engaging[-1] if engaging else None

    def _takes_part(self, kind: SlotKind, day: date, is_workday: bool | None) -> bool:
        """Whether `kind` runs on `day`: its calendar, or a day-off T3 sale's charge.

        CHARGE_AFTERNOON stays out on a day off (user, 17.10.2026) except as
        the charge before a day-off sale (user, 25.11.2026).
        """
        if kind.profile.runs_on(day, is_workday):
            return True
        t3 = self.t3_peak_for(day)
        return kind is SlotKind.CHARGE_AFTERNOON and t3 is not None and t3.day_off

    def _effective_entry(
        self, kind: SlotKind, day: date, now: datetime | None = None
    ) -> BatteryScheduleEntry:
        """Today's entry as the orchestrator runs it.

        Auto-target kinds swap in the remembered T1 reserve for `day`;
        without one their own `target_soc` (the fallback) stands. Every other
        predicate — window, DELAYED_TO_END, target reached — is the entry's own.
        """
        entry = self._today[kind]
        if (
            kind in _EVENING_KINDS
            and self._evening_day is not None
            and self._evening_day > day
        ):
            # Tomorrow's evening, written after tonight's last slot ended.
            return entry.with_enabled(False)
        if kind in _EVENING_KINDS and self._yields_to_day_off_sale(entry, day):
            return entry.with_enabled(False)
        if kind.profile.planned:
            plan = self.morning_discharge_for(day)
            if plan is None or not entry.enabled:
                return entry.with_enabled(False)
            planned = entry.with_plan(plan.start, plan.end, float(plan.target))
            if plan.branch is MorningDischargeBranch.HIGH_RCE_DAY_SALE:
                # Full power from the pair's start, as the T3 sale: the hours
                # settle as a whole and the floor is out of reach anyway.
                return planned.with_behavior(SlotBehavior.IMMEDIATE)
            return planned
        if kind.profile.t3_peak:
            t3 = self.t3_peak_for(day)
            if t3 is None or t3.cut or not entry.enabled:
                return entry.with_enabled(False)
            # IMMEDIATE: the target is out of reach within the hour anyway, and
            # the hour settles as a whole.
            return (
                entry.with_window(t3.start, t3.end)
                .with_target_soc(float(t3.target))
                .with_behavior(SlotBehavior.IMMEDIATE)
            )
        if kind is SlotKind.CHARGE_AFTERNOON and entry.enabled:
            split = self._split_afternoon_charge(entry, day, now)
            if split is not None:
                return split
        if not kind.profile.auto_target:
            return entry
        reserve = self.t1_reserve_for(day)
        # Without a reserve the slot's own target (60%) stands — no margin on
        # it: the fallback is already the generous guess the margin stands in for.
        if reserve is None:
            return entry
        floor = self.night_floor_for(day)
        target = reserve.value if floor is None else floor.lifts(reserve.value)
        return entry.with_target_soc(float(target))

    def _yields_to_day_off_sale(self, entry: BatteryScheduleEntry, day: date) -> bool:
        """Tell whether an evening slot overlaps a day-off sale or its charge.

        The pair of a day off gives way to the sale in the day's dearest hour
        (user, 25.11.2026); one that does not overlap still sells what is left.
        """
        t3 = self.t3_peak_for(day)
        if t3 is None or not t3.day_off or not entry.enabled:
            return False
        if not self._today[SlotKind.DISCHARGE_T3_PEAK].enabled:
            return False
        return entry.start < t3.end and t3.latch_at < entry.end

    def _split_afternoon_charge(
        self, entry: BatteryScheduleEntry, day: date, now: datetime | None
    ) -> BatteryScheduleEntry | None:
        """CHARGE_AFTERNOON around a T3 sale: full power before it and after it.

        The windows must not overlap the sale: an engaged slot sticks until its
        window ends, whatever outranks it. Before the 14:00 sale the charge runs
        from the window's start until the sale; afterwards (and in read models,
        `now` None) from the hour after the sale until the window's end.
        """
        t3 = self.t3_peak_for(day)
        sale = self._today[SlotKind.DISCHARGE_T3_PEAK]
        if t3 is None or not sale.enabled:
            return None
        if t3.day_off:
            # The hour before the day-off sale, up to its own level; nothing after.
            if t3.charge_to is None:
                return entry.with_enabled(False)
            return (
                entry.with_window(t3.charge_start, t3.start)
                .with_target_soc(float(t3.charge_to))
                .with_behavior(SlotBehavior.IMMEDIATE)
            )
        full = entry.with_target_soc(100.0).with_behavior(SlotBehavior.IMMEDIATE)
        if t3.pre_charge and now is not None and now.time() < t3.start:
            if entry.start >= t3.start:
                # Started by hand at or after the sale: no room before it.
                return full.with_enabled(False)
            return full.with_window(entry.start, t3.start)
        if t3.charge_from >= entry.end:
            return full.with_enabled(False)
        return full.with_window(t3.charge_from, entry.end)

    def _target_source(self, kind: SlotKind, day: date) -> str | None:
        """Where an auto-target slot's target came from; None for fixed slots."""
        if kind.profile.t3_peak or kind is SlotKind.CHARGE_AFTERNOON:
            t3 = self.t3_peak_for(day)
            if t3 is not None and self._today[SlotKind.DISCHARGE_T3_PEAK].enabled:
                return t3.describe()
            if kind.profile.t3_peak:
                return "no plan"
            return None
        if kind.profile.planned:
            plan = self.morning_discharge_for(day)
            return plan.describe() if plan is not None else "no plan"
        if not kind.profile.auto_target:
            return None
        reserve = self.t1_reserve_for(day)
        if reserve is None:
            return "fallback"
        floor = self.night_floor_for(day)
        source = (
            reserve.source if floor is None else f"{reserve.source}, {floor.describe()}"
        )
        if self.high_rce_day_runs_normal(day):
            source += ", high-RCE day run as a normal one"
        return source

    def roll_day(self) -> None:
        """Shift tomorrow_* → today_*, reset tomorrow_* to disabled defaults.

        Idempotent — orchestrator should compare `last_seen_date` and call
        once per midnight crossing.
        """
        self._today = self._tomorrow
        self._tomorrow = BatteryScheduleEntry.defaults_for_all_kinds()

    # ─── Persistence ───

    def to_dict(self) -> dict[str, Any]:
        return {
            "today": {k.name: e.to_dict() for k, e in self._today.items()},
            "tomorrow": {k.name: e.to_dict() for k, e in self._tomorrow.items()},
            "last_seen_date": (
                self.last_seen_date.isoformat() if self.last_seen_date else None
            ),
            "currently_engaging": (
                self._currently_engaging.name if self._currently_engaging else None
            ),
            "interventions_blocked_override": self._interventions_blocked_override,
            "last_disengaged_at": (
                self._last_disengaged_at.isoformat()
                if self._last_disengaged_at is not None
                else None
            ),
            "evening_hand_set_day": (
                self._evening_hand_set_day.isoformat()
                if self._evening_hand_set_day is not None
                else None
            ),
            "oneshot": self._oneshot.to_dict() if self._oneshot is not None else None,
            "t1_reserve": (
                self._t1_reserve_checkpoint.to_dict()
                if self._t1_reserve_checkpoint is not None
                else None
            ),
            "oneshot_params": {
                d.name: p.to_dict() for d, p in self._oneshot_params.items()
            },
            "sessions": [s.to_dict() for s in self._sessions],
            "evening_day": (
                self._evening_day.isoformat() if self._evening_day is not None else None
            ),
            "export_threshold": self._export_threshold,
            "high_rce_day_latch": (
                [self._high_rce_day_latch[0].isoformat(), self._high_rce_day_latch[1]]
                if self._high_rce_day_latch is not None
                else None
            ),
            "high_rce_day_valuation": self._high_rce_day_valuation,
            "t3_peak_latch": (
                self._t3_peak_latch.to_dict()
                if self._t3_peak_latch is not None
                else None
            ),
            "night_charge_limit": (
                [self._night_charge_limit[0].isoformat(), self._night_charge_limit[1]]
                if self._night_charge_limit is not None
                else None
            ),
            "evening_all_out": (
                [self._evening_all_out[0].isoformat(), self._evening_all_out[1]]
                if self._evening_all_out is not None
                else None
            ),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BatterySchedule:
        def _entry(scope: str, kind: SlotKind) -> BatteryScheduleEntry:
            stored = data.get(scope) or {}
            payload = stored.get(kind.name)
            if payload is None and kind is SlotKind.DISCHARGE_EVENING_EARLY:
                # Migration: the single evening slot was split into EARLY +
                # LATE. Its saved window is the one the user actually tuned,
                # so it becomes EARLY; LATE starts from defaults.
                payload = stored.get(_LEGACY_EVENING_KEY)
            if payload is None:
                return BatteryScheduleEntry.default_for(kind)
            return BatteryScheduleEntry.from_dict(payload, kind=kind)

        last_seen_date: date | None = None
        if raw := data.get("last_seen_date"):
            try:
                last_seen_date = date.fromisoformat(raw)
            except ValueError:
                last_seen_date = None

        currently_engaging: SlotKind | None = None
        if engaging_name := data.get("currently_engaging"):
            if engaging_name == _LEGACY_EVENING_KEY:
                engaging_name = SlotKind.DISCHARGE_EVENING_EARLY.name
            try:
                currently_engaging = SlotKind[engaging_name]
            except KeyError:
                currently_engaging = None

        last_disengaged_at: datetime | None = None
        if raw := data.get("last_disengaged_at"):
            try:
                last_disengaged_at = datetime.fromisoformat(raw)
            except (TypeError, ValueError):
                last_disengaged_at = None

        evening_hand_set_day: date | None = None
        if raw := data.get("evening_hand_set_day"):
            try:
                evening_hand_set_day = date.fromisoformat(raw)
            except (TypeError, ValueError):
                evening_hand_set_day = None

        t1_reserve: T1SocReserve | None = None
        # `morning_target` is the key the first release (2026-10-11) wrote.
        if raw_reserve := data.get("t1_reserve") or data.get("morning_target"):
            t1_reserve = T1SocReserve.from_dict(raw_reserve)

        oneshot: OneShotOperation | None = None
        if raw_oneshot := data.get("oneshot"):
            oneshot = OneShotOperation.from_dict(raw_oneshot)

        sessions = [
            session
            for raw in data.get("sessions") or []
            if (session := SlotSession.from_dict(raw)) is not None
        ]

        evening_day: date | None = None
        if raw := data.get("evening_day"):
            try:
                evening_day = date.fromisoformat(raw)
            except (TypeError, ValueError):
                evening_day = None

        high_rce_day_latch: tuple[date, str] | None = None
        # `dear_day_latch` until 15.12.2026.
        if raw := data.get("high_rce_day_latch") or data.get("dear_day_latch"):
            try:
                high_rce_day_latch = (date.fromisoformat(raw[0]), str(raw[1]))
            except (TypeError, ValueError, IndexError):
                high_rce_day_latch = None

        raw_valuation = data.get("high_rce_day_valuation")
        high_rce_day_valuation = (
            raw_valuation if isinstance(raw_valuation, dict) else None
        )

        t3_peak_latch: T3PeakPlan | None = None
        if raw := data.get("t3_peak_latch"):
            try:
                t3_peak_latch = T3PeakPlan.from_dict(raw)
            except (TypeError, ValueError, KeyError):
                t3_peak_latch = None

        night_charge_limit: tuple[date, float] | None = None
        if raw := data.get("night_charge_limit"):
            try:
                night_charge_limit = (date.fromisoformat(raw[0]), float(raw[1]))
            except (TypeError, ValueError, IndexError):
                night_charge_limit = None

        evening_all_out: tuple[date, int] | None = None
        if raw := data.get("evening_all_out"):
            try:
                evening_all_out = (date.fromisoformat(raw[0]), int(raw[1]))
            except (TypeError, ValueError, IndexError):
                evening_all_out = None

        return cls(
            today={k: _entry("today", k) for k in SlotKind},
            tomorrow={k: _entry("tomorrow", k) for k in SlotKind},
            last_seen_date=last_seen_date,
            currently_engaging=currently_engaging,
            interventions_blocked_override=bool(
                data.get("interventions_blocked_override", False)
            ),
            last_disengaged_at=last_disengaged_at,
            oneshot=oneshot,
            oneshot_params=OneShotParams.restore_by_direction(data),
            evening_hand_set_day=evening_hand_set_day,
            t1_reserve=t1_reserve,
            sessions=sessions,
            evening_day=evening_day,
            export_threshold=(
                float(raw_threshold)
                if (raw_threshold := data.get("export_threshold")) is not None
                else None
            ),
            high_rce_day_latch=high_rce_day_latch,
            high_rce_day_valuation=high_rce_day_valuation,
            t3_peak_latch=t3_peak_latch,
            night_charge_limit=night_charge_limit,
            evening_all_out=evening_all_out,
        )
