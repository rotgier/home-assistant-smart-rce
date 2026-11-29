"""Battery flow direction + SoC-zone rate model (leaf foundation types)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Final

from ..ems_operation import EmsMode

# The CHARGE zones below the BMS plateau were measured at the BMS's full
# charge current limit (18 A). A cold battery (below ~22 °C) gets 7 A instead
# (I-II 2025, I-II 2026, 28-29.11.2026), and below the plateau the pace then
# follows the current: 29.11.2026 at 7 A, with PV at 5-6.5 kW and the battery
# steady at -2.08 kW (11:30-13:24), 17->50% took 114 min - 207 s/pp against 75
# at 18 A (before 11:30 the sun, not the BMS, held the charge back). Scaled
# inversely with the limit, rounded up to 210 s/pp at 7 A as the zones are: a
# charge that starts early still finishes. Above the plateau the BMS tapers
# the current by itself at any limit, and the zones already hold that pace.
# home-assistant-ops plans/handoff-forecast-improvements-8.md.
FULL_CHARGE_LIMIT_A: Final[float] = 18.0
_LIMITED_PACE_AMP_SEC_PER_PP: Final[float] = 7.0 * 210.0
_LIMITED_BELOW_SOC: Final[float] = 89.0
# The limit reads 0 A for a moment at times (29.11.2026 06:13) and goes
# unavailable on an inverter trip: neither is a pace.
_MIN_CREDIBLE_LIMIT_A: Final[float] = 2.0
# Energy per pp below the plateau (`charge_curve`, 0.110-0.118).
_KWH_PER_PP_BELOW_PLATEAU: Final[float] = 0.115


@dataclass(frozen=True)
class RateZone:
    """SoC range with associated rate (seconds to traverse 1 pp).

    Zone covers `[soc_from, soc_to)` (half-open — `soc_to` exclusive).
    Used to model non-linear inverter behavior: BMS-compressed mid-range
    (25→16% discharges fast as pp represent less energy), calibration
    pauses (16→14%), and post-calibration fast end (14→10%). See
    `research/2026-05-04-battery-discharge-per-pp.csv` for empirical
    data.
    """

    soc_from: float
    soc_to: float
    sec_per_pp: float

    def overlap_seconds(self, low: float, high: float) -> float:
        """Seconds contributed by this zone for SoC traversal `[low, high)`.

        Returns 0 when the zone doesn't overlap the requested range.
        """
        ol = max(low, self.soc_from)
        oh = min(high, self.soc_to)
        return (oh - ol) * self.sec_per_pp if oh > ol else 0.0


class Direction(Enum):
    """Battery flow direction (DISCHARGE / CHARGE) + per-direction settings.

    Enum with bound metadata: EMS mode, power limit, charge-toggle requirement,
    SoC-zone rate model. Every `SlotKind` references one via `SlotProfile`.

    DISCHARGE rate zones — empirical from 2026-05-04 morning discharge session
    (DISCHARGE_BATTERY @ 6kW, BMS ~5kW effective). FAST ZONE 25-100 covers
    normal evening discharge 100→30; below 25 we hit BMS quirks (compressed
    mid-range, calibration pause 14-16, fast end below 14).

    CHARGE rate zones — empirical from nine slot-driven sessions 22.09-02.10
    2026 (`research/2026-10-02-battery-charge-per-pp.csv`). Flat 75 sec/pp
    holds remarkably well up to 89%, then the BMS plateaus across 89-91 and
    runs a compressed, uneven top. Modelling the top as one zone rather than
    per-pp is deliberate: the plateau's exact position wanders between
    sessions while the time to cross it does not.

    Comparison: NEVER use `is` across `live_reload()` boundary (re-imported
    enum class gives new member identity). Use `direction.is_discharge` /
    `direction.is_charge` (name-based) for live_reload safety. Within a
    single import lifetime, `direction is Direction.DISCHARGE` is fine.
    """

    DISCHARGE = (
        # PV+battery hybrid. Morning: PV covers load, battery supplies overflow.
        # Evening: PV is zero, mode degrades to battery-only — same effect as
        # DISCHARGE_BATTERY without needing a second EMS mode in the matrix.
        EmsMode.DISCHARGE_PV,
        6000,
        False,
        (
            RateZone(soc_from=25.0, soc_to=100.01, sec_per_pp=75.0),
            RateZone(soc_from=16.0, soc_to=25.0, sec_per_pp=36.0),
            RateZone(soc_from=14.0, soc_to=16.0, sec_per_pp=97.0),
            RateZone(soc_from=0.0, soc_to=14.0, sec_per_pp=34.0),
        ),
    )
    CHARGE = (
        EmsMode.CHARGE_BATTERY,
        6000,
        True,
        (
            # Flat and tight: median 75 s/pp with every bucket inside 72-80,
            # over 59 consecutive points in the longest session.
            RateZone(soc_from=0.0, soc_to=89.0, sec_per_pp=75.0),
            # BMS plateau. Which of the two points stalls varies wildly
            # (37-685 s on a single pp), but crossing both takes 630-820 s
            # in every session, so the pair is modelled as one zone.
            RateZone(soc_from=89.0, soc_to=91.0, sec_per_pp=390.0),
            # Compressed top, split because one rate cannot hold it: the
            # three points above the plateau run at a third of the flat rate,
            # the next four at roughly the flat rate, and the last two cost
            # more than the whole 91-98 stretch put together. Medians of
            # 38 / 77 s/pp, rounded up — a charge that starts early still
            # finishes, one that starts late does not. 98-100: 304 s/pp in the
            # first fit; PV and grid (CHARGE_AFTERNOON) runs 09-18.10 take
            # 13-16 min for the two points, the BMS down to ~1 kW (18.10.2026,
            # home-assistant-ops `research/2026-10-18-tempo-ladowania-pv/`).
            RateZone(soc_from=91.0, soc_to=94.0, sec_per_pp=40.0),
            RateZone(soc_from=94.0, soc_to=98.0, sec_per_pp=80.0),
            RateZone(soc_from=98.0, soc_to=100.01, sec_per_pp=450.0),
        ),
    )

    def __init__(
        self,
        ems_mode: EmsMode,
        power_limit_w: int,
        needs_charge_toggle: bool,
        rate_zones: tuple[RateZone, ...],
    ) -> None:
        self.ems_mode = ems_mode
        self.power_limit_w = power_limit_w
        self.needs_charge_toggle = needs_charge_toggle
        self.rate_zones = rate_zones

    @property
    def is_discharge(self) -> bool:
        return self.name == "DISCHARGE"

    @property
    def is_charge(self) -> bool:
        return self.name == "CHARGE"

    def seconds_for_soc_traversal(
        self, start_soc: float, end_soc: float, charge_limit_a: float | None = None
    ) -> float:
        """Sum sec_per_pp across rate zones covering the SoC traversal start→end.

        Direction-agnostic — internally normalizes to [low, high] so callers
        can pass `(current_soc, target_soc)` regardless of charge/discharge.
        Returns 0 when start == end. SoC outside zone coverage contributes 0.
        `charge_limit_a`: the BMS charge current limit now (see
        `rate_zones_at`).
        """
        return traversal_seconds(self.rate_zones_at(charge_limit_a), start_soc, end_soc)

    def rate_zones_at(
        self, charge_limit_a: float | None = None
    ) -> tuple[RateZone, ...]:
        """Return the zones at the BMS charge current limit `charge_limit_a`.

        CHARGE below the plateau slows down under a limit lower than the one
        the zones were measured at; everything else (DISCHARGE, the top, an
        unknown or full limit) is `rate_zones` unchanged.
        """
        if (
            not self.is_charge
            or charge_limit_a is None
            or charge_limit_a < _MIN_CREDIBLE_LIMIT_A
            or charge_limit_a >= FULL_CHARGE_LIMIT_A
        ):
            return self.rate_zones
        limited = _LIMITED_PACE_AMP_SEC_PER_PP / charge_limit_a
        zones: list[RateZone] = []
        for zone in self.rate_zones:
            if zone.soc_from >= _LIMITED_BELOW_SOC:
                zones.append(zone)
                continue
            split = min(zone.soc_to, _LIMITED_BELOW_SOC)
            zones.append(RateZone(zone.soc_from, split, max(zone.sec_per_pp, limited)))
            if split < zone.soc_to:
                zones.append(RateZone(split, zone.soc_to, zone.sec_per_pp))
        return tuple(zones)


def pace_charge_limit(limit_a: float | None, soc: float | None) -> float | None:
    """Return the BMS limit reading to pace charges by; None = the measured zones.

    Near full the BMS tapers the limit by itself (7 -> 2 -> 1 -> 0 A): a
    reading taken at the top says nothing about a charge from lower down,
    which a plan (the T3 sale at 13:00) or the chart may simulate after a
    discharge. Below the plateau the reading is how the battery charges now,
    whatever the cause (user's decision 29.11.2026 — not gated on the
    battery temperature, though after a full charge the BMS may hold 7 A
    for 1.5-3 h even warm, 25-27.11.2026).
    """
    if limit_a is None or soc is None or soc >= _LIMITED_BELOW_SOC:
        return None
    return limit_a


def limited_charge_kwh_per_h(charge_limit_a: float | None) -> float | None:
    """Return the most the battery takes per hour below the plateau at the limit.

    None when the limit does not slow the charge (`rate_zones_at`): the
    callers then keep their full-pace figures. 7 A: ~1.97 kWh/h.
    """
    zones = Direction.CHARGE.rate_zones_at(charge_limit_a)
    if zones is Direction.CHARGE.rate_zones:
        return None
    return _KWH_PER_PP_BELOW_PLATEAU * 3600 / zones[0].sec_per_pp


def traversal_seconds(
    zones: tuple[RateZone, ...], start_soc: float, end_soc: float
) -> float:
    """Seconds to move SoC start→end through `zones`, either direction."""
    low, high = min(start_soc, end_soc), max(start_soc, end_soc)
    if low >= high:
        return 0.0
    return sum(z.overlap_seconds(low, high) for z in zones)
