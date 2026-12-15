"""Production setup over time — which forecast, consumption model and buffer steered a day.

The "what production did" panel shows facts, so a day is scored with the setup
it really ran on, not today's. A day belongs to the setup in force at 06:11
(the main reserve moment). The variant ranking keeps today's setup — it asks
"what would the rule choose with this forecast".

Add a row here whenever production changes (deploy time, not commit time).
Sources: home-assistant-ops `plans/live-soft.md`, smart_rce commits 2321beb,
1db8b50, 20ada58, 1f87ed6 (margin), a5b711a (08-09 step capped by Live),
43d266b (07-08 step capped by max(Live, Extrap Proportional, Extrap Blend)),
0f65863 (hour credit from the grid balance), 17.10 (both steps capped by
max(Live, Extrap Blend), Blend from two scored buckets), 28.10 (072b970 a
cheaper later charge start, also past S0; f9245b3 the dear day), 01.11 (f786d68
the day-off rule: charge from PV or export at once).

The charge start of a day counts by the setup in force at its first
evaluation (07:41, `start_setup_on`): 28.10 switched at 07:32, between 06:11
and the first start evaluation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, tzinfo
from enum import Enum
from typing import TYPE_CHECKING, Final
from zoneinfo import ZoneInfo

from ..pv_forecast import PvForecast
from .consumption_models import ConsumptionModel

if TYPE_CHECKING:
    from ..battery_schedule.t1_reserve import MarginSteps

_WARSAW: Final = ZoneInfo("Europe/Warsaw")
# The moment a day is assigned to a setup.
ASSIGNED_AT: Final = time(6, 11)
# The moment a day's charge start is assigned to a setup (its first evaluation).
START_ASSIGNED_AT: Final = time(7, 41)


class StartRule(Enum):
    """How production picked the charge start from the PV surplus."""

    # `find_candidate`: the latest start up to S0 that still fills the battery.
    UP_TO_S0 = "up_to_s0"
    # Then `cheaper_later_start`: a later whole hour (also past S0) where the
    # battery takes cheaper PV, the start in force held (072b970, 78f409f).
    CHEAPER_LATER = "cheaper_later"


class MarginRule(Enum):
    """How a setup's time-of-day margin was computed (`T1SocReserve`).

    Every rule but NONE goes through production's `margin_pp_for`, the earlier
    ones with the step table they ran (`steps`), so a day keeps its margin
    after production moves on.
    """

    NONE = "none"
    STEPS = "steps"  # 15/10/5, uncapped (1f87ed6)
    LIVE_CAPS_0809 = "live_caps_0809"  # 08-09 capped by Live only (a5b711a)
    CAPPED = "capped"  # 07-08 by max(Live, Prop, Blend), 08-09 by Live (43d266b)
    # 07-08 and 08-09 by max(Live, Blend), Blend from two scored buckets (17.10).
    BLEND_CAPS = "blend_caps"

    @property
    def steps(self) -> MarginSteps | None:
        """Step table the rule ran; None = production's current one."""
        return _STEPS_OF.get(self)

    @property
    def gates_extrap(self) -> bool:
        """Tell whether an Extrap caps only once it may (`can_cap_margin`)."""
        return self is MarginRule.BLEND_CAPS


_NO_CAPS: Final = ()
_LIVE: Final = (PvForecast.LIVE.key,)
# Superseded step tables, as each commit had `T1SocReserve._MARGIN_STEPS`.
_STEPS_OF: Final[dict[MarginRule, MarginSteps]] = {
    MarginRule.STEPS: (
        (time(7), 15, _NO_CAPS),
        (time(8), 10, _NO_CAPS),
        (time(9), 5, _NO_CAPS),
    ),
    MarginRule.LIVE_CAPS_0809: (
        (time(7), 15, _NO_CAPS),
        (time(8), 10, _NO_CAPS),
        (time(9), 5, _LIVE),
    ),
    MarginRule.CAPPED: (
        (time(7), 15, _NO_CAPS),
        (
            time(8),
            10,
            (
                PvForecast.LIVE.key,
                PvForecast.EXTRAP_PROPORTIONAL.key,
                PvForecast.EXTRAP_BLEND.key,
            ),
        ),
        (time(9), 5, _LIVE),
    ),
}


@dataclass(frozen=True)
class ProductionSetup:
    """One production configuration and when it took over."""

    since: datetime
    label: str
    pv_variant: str  # a key of `variant_results.SCORED_VARIANTS`
    reserve_model: ConsumptionModel  # T1 reserve (P60, P50 or OLD_RULE)
    start_model: ConsumptionModel  # charge start (P60, P50 or FLAT)
    buffer_percent: int
    pv_label: str  # dashboard wording
    model_label: str
    # The time-of-day margin on top of the reserve and how it was capped.
    margin: MarginRule = field(default_factory=lambda: MarginRule.NONE)
    # This hour's net grid export counts toward the hour's points (0f65863).
    hour_credit: bool = False
    start_rule: StartRule = StartRule.UP_TO_S0
    # A dear day (no hour 07-T2 below the export bar) charges to 100 at night
    # and sells nothing in the morning (f9245b3): its reserve does not steer.
    dear_day_mode: bool = False
    # From 4667859 a dear day only does so when `HighRceDayChoice` chose FULL;
    # NORMAL runs it as any day (night to the reserve, the morning sale).
    dear_day_choice: bool = False

    @property
    def has_margin(self) -> bool:
        return self.margin is not MarginRule.NONE


SETUPS: Final[tuple[ProductionSetup, ...]] = (
    ProductionSetup(
        datetime(2026, 1, 1, tzinfo=_WARSAW),
        "Live + max(flat, bez najgorszego), bufor 12",
        PvForecast.LIVE.key,
        ConsumptionModel.OLD_RULE,
        ConsumptionModel.FLAT,
        12,
        "Live",
        "max(flat, poprz. dni bez najgorszego)",
    ),
    ProductionSetup(
        datetime(2026, 10, 14, 0, 22, tzinfo=_WARSAW),
        "Live Soft 0,5 + max(flat, bez najgorszego), bufor 12",
        "live_soft_0.5",
        ConsumptionModel.OLD_RULE,
        ConsumptionModel.FLAT,
        12,
        "Live Soft 0,5",
        "max(flat, poprz. dni bez najgorszego)",
    ),
    ProductionSetup(
        datetime(2026, 10, 15, 0, 3, tzinfo=_WARSAW),
        "Live Soft 0,4 + mediana, bufor 10",
        PvForecast.LIVE_SOFT.key,
        ConsumptionModel.P50,
        ConsumptionModel.P50,
        10,
        "Live Soft 0,4",
        "mediana",
    ),
    ProductionSetup(
        datetime(2026, 10, 15, 19, 31, tzinfo=_WARSAW),
        "Live Soft 0,4 + p60, bufor 10",
        PvForecast.LIVE_SOFT.key,
        ConsumptionModel.P60,
        ConsumptionModel.P60,
        10,
        "Live Soft 0,4",
        "p60",
    ),
    ProductionSetup(
        datetime(2026, 10, 15, 22, 53, tzinfo=_WARSAW),
        "Live Soft 0,4 + p60, bufor 10 + margines 15/10/5",
        PvForecast.LIVE_SOFT.key,
        ConsumptionModel.P60,
        ConsumptionModel.P60,
        10,
        "Live Soft 0,4",
        "p60",
        margin=MarginRule.STEPS,
    ),
    ProductionSetup(
        datetime(2026, 10, 15, 23, 40, tzinfo=_WARSAW),
        "Live Soft 0,4 + p60, bufor 10 + margines 15/10/min(5, Live − Soft)",
        PvForecast.LIVE_SOFT.key,
        ConsumptionModel.P60,
        ConsumptionModel.P60,
        10,
        "Live Soft 0,4",
        "p60",
        margin=MarginRule.LIVE_CAPS_0809,
    ),
    ProductionSetup(
        datetime(2026, 10, 16, 8, 30, tzinfo=_WARSAW),
        "Live Soft 0,4 + p60, bufor 10 + margines 15 / min(10, max(Live, Extrap) − Soft)"
        " / min(5, Live − Soft)",
        PvForecast.LIVE_SOFT.key,
        ConsumptionModel.P60,
        ConsumptionModel.P60,
        10,
        "Live Soft 0,4",
        "p60",
        margin=MarginRule.CAPPED,
    ),
    ProductionSetup(
        datetime(2026, 10, 17, 0, 45, tzinfo=_WARSAW),
        "Live Soft 0,4 + p60, bufor 10 + margines 15 / min(10, max(Live, Extrap) − Soft)"
        " / min(5, Live − Soft) + kredyt godzinowy",
        PvForecast.LIVE_SOFT.key,
        ConsumptionModel.P60,
        ConsumptionModel.P60,
        10,
        "Live Soft 0,4",
        "p60",
        margin=MarginRule.CAPPED,
        hour_credit=True,
    ),
    ProductionSetup(
        datetime(2026, 10, 17, 9, 45, tzinfo=_WARSAW),
        "Live Soft 0,4 + p60, bufor 10 + margines 15 / min(10, max(Live, Blend) − Soft)"
        " / min(5, max(Live, Blend) − Soft), Blend od 2 przedziałów + kredyt godzinowy",
        PvForecast.LIVE_SOFT.key,
        ConsumptionModel.P60,
        ConsumptionModel.P60,
        10,
        "Live Soft 0,4",
        "p60",
        margin=MarginRule.BLEND_CAPS,
        hour_credit=True,
    ),
    ProductionSetup(
        datetime(2026, 10, 28, 7, 32, tzinfo=_WARSAW),
        "Live Soft 0,4 + p60, bufor 10 + margines 15 / min(10, max(Live, Blend) − Soft)"
        " / min(5, max(Live, Blend) − Soft), Blend od 2 przedziałów + kredyt godzinowy"
        " + tańszy późniejszy start (także po S0) + drogi dzień",
        PvForecast.LIVE_SOFT.key,
        ConsumptionModel.P60,
        ConsumptionModel.P60,
        10,
        "Live Soft 0,4",
        "p60",
        margin=MarginRule.BLEND_CAPS,
        hour_credit=True,
        start_rule=StartRule.CHEAPER_LATER,
        dear_day_mode=True,
    ),
    # f786d68 + c5280e8: on a day off the day-off rule may stop or delay the
    # PV charge (06:41 / 07:41); the scoreboard reads its choice from
    # `sensor.ems_day_off_charge` (`DayScore.day_off_choice`).
    ProductionSetup(
        datetime(2026, 11, 1, 12, 49, tzinfo=_WARSAW),
        "Live Soft 0,4 + p60, bufor 10 + margines 15 / min(10, max(Live, Blend) − Soft)"
        " / min(5, max(Live, Blend) − Soft), Blend od 2 przedziałów + kredyt godzinowy"
        " + tańszy późniejszy start (także po S0) + drogi dzień"
        " + dzień wolny: ładowanie z PV wg symulacji dnia",
        PvForecast.LIVE_SOFT.key,
        ConsumptionModel.P60,
        ConsumptionModel.P60,
        10,
        "Live Soft 0,4",
        "p60",
        margin=MarginRule.BLEND_CAPS,
        hour_credit=True,
        start_rule=StartRule.CHEAPER_LATER,
        dear_day_mode=True,
    ),
    # 4667859 (08.11 restart, `forecast-improvements-6`): a dear day picks FULL
    # or NORMAL (`HighRceDayChoice`, latched at 04:00); the scoreboard reads the
    # choice from the plan sensor's `dear_day` attribute (`dear_day_choice`).
    ProductionSetup(
        datetime(2026, 11, 8, 23, 25, tzinfo=_WARSAW),
        "Live Soft 0,4 + p60, bufor 10 + margines 15 / min(10, max(Live, Blend) − Soft)"
        " / min(5, max(Live, Blend) − Soft), Blend od 2 przedziałów + kredyt godzinowy"
        " + tańszy późniejszy start (także po S0) + drogi dzień: pełna bateria albo"
        " zwykły dzień wg symulacji + dzień wolny: ładowanie z PV wg symulacji dnia",
        PvForecast.LIVE_SOFT.key,
        ConsumptionModel.P60,
        ConsumptionModel.P60,
        10,
        "Live Soft 0,4",
        "p60",
        margin=MarginRule.BLEND_CAPS,
        hour_credit=True,
        start_rule=StartRule.CHEAPER_LATER,
        dear_day_mode=True,
        dear_day_choice=True,
    ),
    # 6adb47d + aca2233 (10.11 restart 09:22, slot enabled 09:24:01,
    # `forecast-improvements-6`): a winter workday may sell in the afternoon T3
    # peak (DISCHARGE_T3_PEAK). The scoreboard follows the day's latched sale
    # (`ProductionOutcome.t3_peak`), not this row — 10.11 runs on the row before
    # at 06:11; the row is the label and the history.
    ProductionSetup(
        datetime(2026, 11, 10, 9, 24, 1, tzinfo=_WARSAW),
        "Live Soft 0,4 + p60, bufor 10 + margines 15 / min(10, max(Live, Blend) − Soft)"
        " / min(5, max(Live, Blend) − Soft), Blend od 2 przedziałów + kredyt godzinowy"
        " + tańszy późniejszy start (także po S0) + drogi dzień: pełna bateria albo"
        " zwykły dzień wg symulacji + dzień wolny: ładowanie z PV wg symulacji dnia"
        " + sprzedaż w szczycie T3 (13 albo 14) i odkup przed T2",
        PvForecast.LIVE_SOFT.key,
        ConsumptionModel.P60,
        ConsumptionModel.P60,
        10,
        "Live Soft 0,4",
        "p60",
        margin=MarginRule.BLEND_CAPS,
        hour_credit=True,
        start_rule=StartRule.CHEAPER_LATER,
        dear_day_mode=True,
        dear_day_choice=True,
    ),
    # 7b24ff0 (14.12 restart ~08:53, `forecast-improvements-10`): the dear day's
    # third variant FULL_SALE (`DEAR_DAY_FULL_SALE`) — ranked as a dear day, no D3.
    ProductionSetup(
        datetime(2026, 12, 14, 8, 53, tzinfo=_WARSAW),
        "Live Soft 0,4 + p60, bufor 10 + margines 15 / min(10, max(Live, Blend) − Soft)"
        " / min(5, max(Live, Blend) − Soft), Blend od 2 przedziałów + kredyt godzinowy"
        " + tańszy późniejszy start (także po S0) + drogi dzień: pełna bateria albo"
        " zwykły dzień wg symulacji + dzień wolny: ładowanie z PV wg symulacji dnia"
        " + sprzedaż w szczycie T3 (13 albo 14) i odkup przed T2 + drogi dzień"
        " także: noc do 100 i sprzedaż do 10% w najdroższej parze T1",
        PvForecast.LIVE_SOFT.key,
        ConsumptionModel.P60,
        ConsumptionModel.P60,
        10,
        "Live Soft 0,4",
        "p60",
        margin=MarginRule.BLEND_CAPS,
        hour_credit=True,
        start_rule=StartRule.CHEAPER_LATER,
        dear_day_mode=True,
        dear_day_choice=True,
    ),
)
# Today's setup — the one the variant ranking scores against.
CURRENT: Final = SETUPS[-1]


def setup_on(day: date, tz: tzinfo) -> ProductionSetup:
    """Return the setup in force at 06:11 of `day`."""
    return _in_force(datetime.combine(day, ASSIGNED_AT, tz))


def start_setup_on(day: date, tz: tzinfo) -> ProductionSetup:
    """Return the setup the charge start of `day` ran on (in force at 07:41)."""
    return _in_force(datetime.combine(day, START_ASSIGNED_AT, tz))


def _in_force(moment: datetime) -> ProductionSetup:
    return [s for s in SETUPS if s.since <= moment][-1]
