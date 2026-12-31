"""Energy assistant — proactive smart recommendations.

Analyzes usage patterns and generates actionable tips:
- EV charging optimization (shift to solar hours)
- Surplus utilization (add hot water diverter, etc.)
- Price-responsive suggestions (night charging at cheap hours)
- Overall optimization score (0-100)
"""
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional
from collections.abc import Callable

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from ..coordinator.price_view import answer_for_level
from ..utils.helpers import solar_export, solar_share_pct

_LOGGER = logging.getLogger(__name__)

# (#829) How often the energy tip advances. Tips are advice for a human;
# advancing them every 10 s coordinator cycle only churned the recorder.
TIP_ROTATION_INTERVAL_S = 300.0

# (#1321) Below this much export a surplus tip has nothing to offer.
_MIN_EXPORT_KWH = 1.0


@dataclass
class EnergyTip:
    """A single energy optimization tip."""
    category: str          # ev, surplus, price, general
    title: str
    description: str
    estimated_savings: Optional[str] = None  # e.g., "5 CHF/month"
    priority: int = 5      # 1=urgent, 10=nice-to-know
    created: Optional[datetime] = None


@dataclass
class EnergyAssistantData:
    """Energy assistant output data."""
    optimization_score: int = 0     # 0-100
    current_tip: Optional[str] = None
    tip_category: Optional[str] = None
    tips_count: int = 0
    self_consumption_trend: str = "stable"
    grid_dependency_trend: str = "stable"
    ev_solar_percentage: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "energy_optimization_score": self.optimization_score,
            "energy_tip": self.current_tip or "No recommendations at this time",
            "energy_tip_category": self.tip_category or "none",
            "energy_tips_count": self.tips_count,
            "energy_self_consumption_trend": self.self_consumption_trend,
            "energy_grid_dependency_trend": self.grid_dependency_trend,
            "energy_ev_solar_percentage": round(self.ev_solar_percentage, 1),
        }


class EnergyAssistant:
    """Generates energy optimization recommendations."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._tips: List[EnergyTip] = []
        self._tip_rotation_index: int = 0
        # (#829) rotation is for the eye, not the recorder: per-cycle
        # rotation wrote 6k rows/day on two sensors.
        self._last_tip_rotation: float = float('-inf')
        # (#1051) the words shown, held until the next rotation: a tip's
        # numbers move every cycle, and the text is a sensor STATE — one
        # logbook row in Activity per change ("114%", then "111%" …).
        self._shown_tip: Optional[tuple[Any, ...]] = None   # (key, text, category)
        self._last_analysis: Optional[datetime] = None
        self._last_data = EnergyAssistantData()
        self._daily_stats: List[Dict[str, Any]] = []

    @property
    def assistant_data(self) -> EnergyAssistantData:
        return self._last_data

    def analyze(
        self,
        daily_solar_kwh: float = 0.0,
        daily_home_kwh: float = 0.0,
        daily_ev_kwh: float = 0.0,
        daily_grid_import_kwh: float = 0.0,
        daily_grid_export_kwh: float = 0.0,
        daily_battery_export_kwh: float = 0.0,
        daily_battery_charge_kwh: float = 0.0,
        daily_battery_discharge_kwh: float = 0.0,
        solar_to_ev_kwh: float = 0.0,
        grid_to_ev_kwh: float = 0.0,
        battery_to_ev_kwh: float = 0.0,
        self_consumption_rate: float = 0.0,
        autarky_rate: float = 0.0,
        current_price_level: Optional[str] = None,
        forecast_remaining_kwh: float = 0.0,
        forecast_tomorrow_kwh: float = 0.0,
        best_surplus_window: str = "",
        peak_time_today: str = "",
        battery_soc: float = 0.0,
        has_heat_pump: bool = False,
        has_hot_water: bool = False,
    ) -> EnergyAssistantData:
        """Run analysis and generate recommendations."""
        self._tips = []
        now = datetime.now()

        # Track daily stats for trend analysis
        self._record_daily_stats(
            daily_solar_kwh, daily_home_kwh, daily_ev_kwh,
            daily_grid_import_kwh, daily_grid_export_kwh,
            self_consumption_rate, autarky_rate,
        )

        # (#1046) The car's solar share is the split of its flows. Dividing
        # solar_to_ev by daily_ev (the charger's meter, which also counts
        # cycles the flows missed) read 49 % on a day the session said 89 %.
        # The caller hands over the flows of the EV day, the hours daily_ev
        # counts. None: the flows hold nothing.
        ev_share = solar_share_pct(
            solar_to_ev_kwh, grid_to_ev_kwh, battery_to_ev_kwh,
        )

        # (#1191) "% of solar exported" counts solar's export only: a
        # battery sale was never part of the solar it is divided by.
        solar_export_kwh = solar_export(
            daily_grid_export_kwh, daily_battery_export_kwh)

        # Generate tips based on current data
        self._analyze_ev_charging(
            daily_ev_kwh, ev_share, forecast_remaining_kwh,
        )
        self._analyze_surplus(
            solar_export_kwh, daily_solar_kwh,
            has_heat_pump, has_hot_water,
        )
        self._analyze_self_consumption(
            self_consumption_rate, daily_grid_export_kwh, daily_solar_kwh,
        )
        self._analyze_price(current_price_level, daily_grid_import_kwh)
        self._analyze_battery(
            daily_battery_charge_kwh, daily_battery_discharge_kwh,
            daily_grid_import_kwh,
        )
        self._analyze_forecast_scheduling(
            forecast_remaining_kwh, forecast_tomorrow_kwh,
            best_surplus_window, peak_time_today,
            battery_soc, daily_solar_kwh,
        )

        # Calculate optimization score
        score = self._calculate_score(
            self_consumption_rate, autarky_rate,
            solar_export_kwh, daily_solar_kwh,
            daily_ev_kwh, ev_share,
        )

        # Rotate through tips
        current_tip = None
        tip_category = None
        if self._tips:
            self._tips.sort(key=lambda t: t.priority)
            now_mono = time.monotonic()
            if now_mono - self._last_tip_rotation >= TIP_ROTATION_INTERVAL_S:
                self._tip_rotation_index += 1
                self._last_tip_rotation = now_mono
            rotated = self._last_tip_rotation == now_mono
            idx = (self._tip_rotation_index - 1) % len(self._tips)
            tip = self._tips[idx]
            key = (tip.category, tip.title)
            if rotated or self._shown_tip is None or self._shown_tip[0] != key:
                self._shown_tip = (key, tip.description, tip.category)
            current_tip = self._shown_tip[1]
            tip_category = self._shown_tip[2]
        else:
            self._shown_tip = None

        self._last_data = EnergyAssistantData(
            optimization_score=score,
            current_tip=current_tip,
            tip_category=tip_category,
            tips_count=len(self._tips),
            self_consumption_trend=self._get_trend("self_consumption"),
            grid_dependency_trend=self._get_trend("grid_import"),
            ev_solar_percentage=ev_share or 0.0,
        )

        self._last_analysis = now
        return self._last_data

    def _analyze_ev_charging(
        self,
        daily_ev_kwh: float,
        ev_share: Optional[float],
        forecast_remaining_kwh: float,
    ) -> None:
        """Analyze EV charging patterns. ``ev_share``: solar % of the car's
        flows, None when they hold nothing (#1046)."""
        if daily_ev_kwh <= 0:
            return

        from ..utils.translate import get_text
        _t: Callable[..., str]
        _t = lambda key, default, **kw: get_text(self.hass, key, default, **kw)
        currency = self.hass.config.currency or "EUR"

        if ev_share is not None and ev_share < 50 and daily_ev_kwh > 2:
            self._tips.append(EnergyTip(
                category="ev",
                title=_t("tip_ev_grid_title", "EV charging mostly from grid"),
                description=_t("tip_ev_grid_desc",
                    "Only {solar_pct:.0f}% of EV charging is from solar. "
                    "Shifting charging to 10:00-15:00 could significantly reduce grid usage.",
                    solar_pct=ev_share),
                estimated_savings=_t("tip_ev_grid_savings", "5-15 {currency}/month", currency=currency),
                priority=2,
                created=datetime.now(),
            ))

        if forecast_remaining_kwh > daily_ev_kwh * 2:
            self._tips.append(EnergyTip(
                category="ev",
                title=_t("tip_ev_good_solar_title", "Good solar day ahead"),
                description=_t("tip_ev_good_solar_desc",
                    "Solar forecast shows {remaining:.1f} kWh remaining today. "
                    "Solar charging should cover your EV needs — consider deferring grid charging.",
                    remaining=forecast_remaining_kwh),
                priority=4,
                created=datetime.now(),
            ))

    def _analyze_surplus(
        self,
        solar_export_kwh: float,
        daily_solar_kwh: float,
        has_heat_pump: bool,
        has_hot_water: bool,
    ) -> None:
        """Analyze surplus/export patterns."""
        if daily_solar_kwh <= 0:
            return
        if solar_export_kwh < _MIN_EXPORT_KWH:
            # (#1321) "100% exported" of next to nothing: a diverter would
            # capture ~0.0 kWh, so there is no tip to give
            return

        export_pct = (solar_export_kwh / daily_solar_kwh * 100)
        if export_pct > 100:
            # (#1051) More exported than the sun made is not a fact about the
            # house — the inputs disagree (his solar read one inverter of
            # two). Advice built on it would be wrong; say nothing.
            return

        from ..utils.translate import get_text
        _t: Callable[..., str]
        _t = lambda key, default, **kw: get_text(self.hass, key, default, **kw)
        currency = self.hass.config.currency or "EUR"

        if export_pct > 50 and not has_hot_water:
            self._tips.append(EnergyTip(
                category="surplus",
                title=_t("tip_high_export_title", "High solar export"),
                description=_t("tip_high_export_desc",
                    "{export_pct:.0f}% of solar is exported. "
                    "Adding a hot water diverter would capture ~{capture:.1f} kWh/day.",
                    export_pct=export_pct, capture=solar_export_kwh * 0.4),
                estimated_savings=_t("tip_high_export_savings", "10-20 {currency}/month", currency=currency),
                priority=3,
                created=datetime.now(),
            ))

        if export_pct > 60 and not has_heat_pump:
            self._tips.append(EnergyTip(
                category="surplus",
                title=_t("tip_heat_pump_title", "Consider heat pump solar boost"),
                description=_t("tip_heat_pump_desc",
                    "With {export_pct:.0f}% export rate, an SG-Ready heat pump "
                    "could use solar surplus for water/space heating.",
                    export_pct=export_pct),
                priority=5,
                created=datetime.now(),
            ))

    def _analyze_self_consumption(
        self,
        self_consumption_rate: float,
        daily_export_kwh: float,
        daily_solar_kwh: float,
    ) -> None:
        """Analyze self-consumption rate."""
        from ..utils.translate import get_text
        _t: Callable[..., str]
        _t = lambda key, default, **kw: get_text(self.hass, key, default, **kw)

        # (#1321) praise needs a day with sun: 96 % of 0.6 kWh is not "well optimized"
        if self_consumption_rate > 80 and daily_solar_kwh >= 2:
            self._tips.append(EnergyTip(
                category="general",
                title=_t("tip_excellent_self_title", "Excellent self-consumption"),
                description=_t("tip_excellent_self_desc",
                    "Self-consumption at {rate:.0f}% — well optimized. "
                    "Your system is efficiently using solar production.",
                    rate=self_consumption_rate),
                priority=8,
                created=datetime.now(),
            ))
        elif self_consumption_rate < 40 and daily_solar_kwh > 5:
            self._tips.append(EnergyTip(
                category="general",
                title=_t("tip_low_self_title", "Low self-consumption"),
                description=_t("tip_low_self_desc",
                    "Self-consumption at {rate:.0f}%. "
                    "Consider shifting loads to midday or adding battery storage.",
                    rate=self_consumption_rate),
                priority=2,
                created=datetime.now(),
            ))

    def _analyze_price(
        self, price_level: Optional[str], daily_grid_import_kwh: float
    ) -> None:
        """Generate price-based recommendations."""
        if not price_level:
            return

        from ..utils.translate import get_text
        _t: Callable[..., str]
        _t = lambda key, default, **kw: get_text(self.hass, key, default, **kw)

        translated_level = _t(price_level, price_level)

        # (#994) one vocabulary; an unknown level is not cheap, so a flat
        # tariff never advises "charge now, it is cheap".
        if answer_for_level(price_level).is_cheap:
            self._tips.append(EnergyTip(
                category="price",
                title=_t("tip_cheap_price_title", "Cheap electricity now"),
                description=_t("tip_cheap_price_desc",
                    "Electricity price is currently {level}. "
                    "Good time to charge EV or run appliances from grid.",
                    level=translated_level),
                priority=3,
                created=datetime.now(),
            ))
        elif answer_for_level(price_level).peak:
            self._tips.append(EnergyTip(
                category="price",
                title=_t("tip_expensive_price_title", "Expensive electricity"),
                description=_t("tip_expensive_price_desc",
                    "Electricity price is {level}. "
                    "Minimize grid import — use battery and defer non-essential loads.",
                    level=translated_level),
                priority=2,
                created=datetime.now(),
            ))

    def _analyze_battery(
        self,
        charge_kwh: float,
        discharge_kwh: float,
        grid_import_kwh: float,
    ) -> None:
        """Analyze battery usage patterns."""
        if charge_kwh <= 0 and discharge_kwh <= 0:
            return

        from ..utils.translate import get_text
        _t: Callable[..., str]
        _t = lambda key, default, **kw: get_text(self.hass, key, default, **kw)

        if discharge_kwh > 0 and grid_import_kwh > discharge_kwh * 2:
            self._tips.append(EnergyTip(
                category="general",
                title=_t("tip_battery_offset_title", "Battery could offset more grid import"),
                description=_t("tip_battery_offset_desc",
                    "Battery discharged {discharge:.1f} kWh but grid import was "
                    "{import_kwh:.1f} kWh. Consider adjusting battery strategy "
                    "to cover peak consumption hours.",
                    discharge=discharge_kwh, import_kwh=grid_import_kwh),
                priority=4,
                created=datetime.now(),
            ))

    def _analyze_forecast_scheduling(
        self,
        forecast_remaining_kwh: float,
        forecast_tomorrow_kwh: float,
        best_surplus_window: str,
        peak_time_today: str,
        battery_soc: float,
        daily_solar_kwh: float,
    ) -> None:
        """Generate forecast-aware scheduling recommendations."""
        # (#645) These tips name wall-clock hours to the user ("run the
        # dishwasher at 13:00"), so the hour must be HA-local. On a UTC
        # container the OS clock was off by the user's whole UTC offset.
        now = dt_util.now()
        hour = now.hour

        from ..utils.translate import get_text
        _t: Callable[..., str]
        _t = lambda key, default, **kw: get_text(self.hass, key, default, **kw)

        # Best time to run appliances
        if best_surplus_window and forecast_remaining_kwh > 3:
            self._tips.append(EnergyTip(
                category="forecast",
                title=_t("tip_best_window_title", "Best window for large appliances"),
                description=_t("tip_best_window_desc",
                    "Run dishwasher, washing machine, or dryer during "
                    "{window} — expected {remaining:.1f} kWh "
                    "solar surplus remaining today.",
                    window=best_surplus_window, remaining=forecast_remaining_kwh),
                priority=2,
                created=now,
            ))

        # Battery full soon — use surplus
        if battery_soc >= 85 and forecast_remaining_kwh > 2 and hour < 15:
            self._tips.append(EnergyTip(
                category="forecast",
                title=_t("tip_battery_full_title", "Battery nearly full — use surplus now"),
                description=_t("tip_battery_full_desc",
                    "Battery at {soc:.0f}% with {remaining:.1f} kWh "
                    "solar still expected. Start large appliances to avoid export.",
                    soc=battery_soc, remaining=forecast_remaining_kwh),
                priority=2,
                created=now,
            ))

        # Low solar tomorrow — act today
        if (forecast_tomorrow_kwh < 5 and forecast_remaining_kwh > 3
                and hour < 16 and daily_solar_kwh > 5):
            self._tips.append(EnergyTip(
                category="forecast",
                title=_t("tip_low_tomorrow_title", "Low solar tomorrow — use surplus today"),
                description=_t("tip_low_tomorrow_desc",
                    "Tomorrow's forecast is only {tomorrow:.1f} kWh. "
                    "Consider running appliances today while "
                    "{remaining:.1f} kWh surplus is still available.",
                    tomorrow=forecast_tomorrow_kwh, remaining=forecast_remaining_kwh),
                priority=3,
                created=now,
            ))

        # Good solar tomorrow — defer loads
        if (forecast_tomorrow_kwh > 15 and forecast_remaining_kwh < 2
                and hour >= 14):
            self._tips.append(EnergyTip(
                category="forecast",
                title=_t("tip_strong_tomorrow_title", "Strong solar tomorrow — defer loads"),
                description=_t("tip_strong_tomorrow_desc",
                    "Tomorrow's forecast is {tomorrow:.1f} kWh. "
                    "Consider deferring large appliances to tomorrow for free solar.",
                    tomorrow=forecast_tomorrow_kwh),
                priority=4,
                created=now,
            ))

        # Evening: charge EV tonight if tomorrow is weak
        if (hour >= 18 and forecast_tomorrow_kwh < 8
                and forecast_tomorrow_kwh > 0):
            self._tips.append(EnergyTip(
                category="forecast",
                title=_t("tip_weak_tomorrow_ev_title", "Weak solar tomorrow — charge EV tonight"),
                description=_t("tip_weak_tomorrow_ev_desc",
                    "Tomorrow: only {tomorrow:.1f} kWh expected. "
                    "Night charging recommended to ensure the EV is ready.",
                    tomorrow=forecast_tomorrow_kwh),
                priority=3,
                created=now,
            ))

    def _calculate_score(
        self,
        self_consumption_rate: float,
        autarky_rate: float,
        solar_export_kwh: float,
        solar_kwh: float,
        ev_kwh: float,
        ev_share: Optional[float],
    ) -> int:
        """Calculate optimization score (0-100)."""
        score = 0.0

        # Self-consumption (40 points max)
        score += min(40, self_consumption_rate * 0.4)

        # Autarky (30 points max)
        score += min(30, autarky_rate * 0.3)

        # EV solar charging (20 points max)
        if ev_kwh > 0:
            # (#1046) the flow split, as on the card; no split known → 0
            score += min(20, (ev_share or 0.0) * 0.2)
        else:
            score += 10  # No EV charging needed = neutral

        # Low export bonus (10 points max)
        if solar_kwh > 0:
            export_pct = (solar_export_kwh / solar_kwh * 100)
            score += max(0, 10 - export_pct * 0.1)

        return max(0, min(100, int(score)))

    def _record_daily_stats(
        self,
        solar: float, home: float, ev: float,
        grid_import: float, grid_export: float,
        self_consumption: float, autarky: float,
    ) -> None:
        """Record daily stats for trend analysis."""
        # (#645) HA-local, NOT ``date.today()``. The OS clock is routinely UTC
        # inside the container while ``hass.config.time_zone`` is the user's —
        # near midnight the two disagree and a day's stats land on the wrong
        # key, or overwrite the previous day's entry.
        today = dt_util.now().date().isoformat()
        # Only keep one entry per day
        if self._daily_stats and self._daily_stats[-1].get("date") == today:
            self._daily_stats[-1] = {
                "date": today,
                "self_consumption": self_consumption,
                "grid_import": grid_import,
                "grid_export": grid_export,
            }
        else:
            self._daily_stats.append({
                "date": today,
                "self_consumption": self_consumption,
                "grid_import": grid_import,
                "grid_export": grid_export,
            })

        # Keep last 30 days
        if len(self._daily_stats) > 30:
            self._daily_stats = self._daily_stats[-30:]

    def _get_trend(self, metric: str) -> str:
        """Calculate trend for a metric over recent days."""
        if len(self._daily_stats) < 3:
            return "stable"

        recent = self._daily_stats[-7:]  # Last 7 days
        if len(recent) < 3:
            return "stable"

        # (#1022) a day without this metric is skipped, not counted as 0
        values = [d[metric] for d in recent if d.get(metric) is not None]
        if len(values) < 3:
            return "stable"
        first_half = sum(values[:len(values)//2]) / max(1, len(values)//2)
        second_half = sum(values[len(values)//2:]) / max(1, len(values) - len(values)//2)

        if second_half > first_half * 1.1:
            return "rising"
        elif second_half < first_half * 0.9:
            return "falling"
        return "stable"

    def get_all_tips(self) -> List[Dict[str, Any]]:
        """Get all current tips for display."""
        return [
            {
                "category": t.category,
                "title": t.title,
                "description": t.description,
                "savings": t.estimated_savings,
                "priority": t.priority,
            }
            for t in sorted(self._tips, key=lambda t: t.priority)
        ]
