"""Time management utilities for Solar Energy Management.

This module handles all time-related calculations including sunrise/sunset,
night mode detection, night end time, and meter day calculations.

Key methods:
- is_night_mode(): sunset + user offset (default 30 min; 20:30 without a sun
  reading) until sunrise (or 07:00)
- get_night_end_time(): min(sunrise, 07:00) — used by latest-start planning
- get_current_meter_day_sunrise_based(): daily bucket boundary for energy tracking
"""
import logging
from datetime import datetime, timedelta, date
from typing import TYPE_CHECKING, Any, cast

from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


class TimeManager:
    """Manages time-related calculations for solar energy management.

    Handles:
    - Sunrise/sunset times from Home Assistant sun integration
    - Night mode detection (sunset plus a user offset, with a morning ceiling)
    - Night window duration and sufficiency checks
    - Sunrise-based meter day calculations for daily energy tracking
    """

    def __init__(self, hass: "HomeAssistant", config: dict[str, Any] | None = None) -> None:
        """Initialize time manager.

        Args:
            hass: Home Assistant instance
            config: SEM config dict (for night window bounds)
        """
        self.hass = hass
        self._config = config or {}

        # #424 — telemetry surface mirroring #359/#416/#420/#421/#422/#423
        # classifier_path / dampening_path patterns. Each method sets the
        # corresponding ``*_path`` string so the coordinator can publish
        # them as a diagnostic attribute on the existing night-window /
        # forecast sensors. Without these, a wrong sunrise/sunset →
        # wrong night window → wrong EV / battery charging behavior, but
        # the symptom appears at the actuator with no breadcrumb trail.
        self._last_sunrise_source: str = "uninitialized"
        self._last_sunset_source: str = "uninitialized"
        self._last_sunrise_correction: str = "uninitialized"
        self._last_night_window_path: str = "uninitialized"
        self._last_meter_day_path: str = "uninitialized"
        self._last_night_hours_path: str = "uninitialized"
        self._last_offset_parse_path: str = "uninitialized"
        # (#811) The date whose night SEM has already seen end. A night ends
        # ONCE per day: after that only the evening window may open a new
        # one. Neither string nor datetime arithmetic can close the sunrise
        # sliver (``next_rising`` rolls to tomorrow at sunrise, and #416's
        # correction derives today's from tomorrow's — they differ by
        # exactly that minute), but the sequence is unambiguous.
        self._night_ended_on: date | None
        self._night_ended_on = None

    def _get_night_start_offset_min(self) -> int:
        """Minutes after sunset the night window opens (#1318).

        Reads config ``night_start_offset_min`` (0..400, default 30).
        """
        from ..consts.core import DEFAULT_NIGHT_START_OFFSET_MIN
        try:
            offset = int(float(self._config.get(
                "night_start_offset_min", DEFAULT_NIGHT_START_OFFSET_MIN)))
        except (TypeError, ValueError):
            offset = DEFAULT_NIGHT_START_OFFSET_MIN
        return max(0, min(400, offset))

    def _sunset_datetime(self) -> datetime | None:
        """The next sunset as a local datetime, or None when the sun
        integration does not answer. After today's sunset this is
        tomorrow's; the callers only read its clock time, which is the
        same within a minute, so no day correction (and no day-boundary
        read, #645) is needed here.
        """
        try:
            sun_state = self.hass.states.get("sun.sun")
            if sun_state and sun_state.attributes:
                next_setting = sun_state.attributes.get("next_setting")
                if next_setting:
                    if isinstance(next_setting, str):
                        next_setting = datetime.fromisoformat(
                            next_setting.replace('Z', '+00:00'))
                    return dt_util.as_local(next_setting)
        except Exception as e:  # noqa: BLE001 — unreadable sun = no reading
            _LOGGER.debug(f"Could not get sunset datetime: {e}")
        return None

    def get_night_start_time(self) -> str:
        """The night window's start as HH:MM (#1318): sunset plus the user's
        offset, in every season. A start that would pass midnight is held
        at 23:59 — the window is compared as HH:MM strings, so a start on
        the next day would read as the night's end.

        Records the source on ``self._last_sunset_source`` (#424):
        ``sun_integration`` / ``fallback_default``. Without a sun reading
        the start is "20:30", the old fixed floor, so a missing sun
        integration never opens the night at noon.
        """
        sunset = self._sunset_datetime()
        if sunset is None:
            self._last_sunset_source = "fallback_default"
            return "20:30"
        self._last_sunset_source = "sun_integration"
        start = sunset + timedelta(minutes=self._get_night_start_offset_min())
        if start.date() > sunset.date():
            return "23:59"
        return start.strftime("%H:%M")

    def _get_night_latest_end(self) -> str:
        """Get the ceiling for night end as HH:MM.

        Reads from config `night_latest_end` (float hours, e.g., 7.0 = 07:00).
        Default: 07:00.
        """
        from ..consts.core import DEFAULT_NIGHT_LATEST_END
        hours = self._config.get("night_latest_end", DEFAULT_NIGHT_LATEST_END)
        h = int(hours)
        m = int((hours - h) * 60)
        return f"{h:02d}:{m:02d}"

    def is_night_mode(self) -> bool:
        """Determine if we're in night mode based on sunrise/sunset.

        Night mode is defined as:
        - From sunset + ``night_start_offset_min`` (default 30, #1318)
          until min(sunrise, latest_end)

        The start follows the sun in every season; a fixed 20:30 floor used
        to hold the winter start back by hours. The latest_end ceiling
        (default 07:00) stops night charging even if sunrise is later in
        winter.

        Records the branch on ``self._last_night_window_path`` (#424):
        ``pre_midnight_in_night`` / ``post_midnight_in_night`` /
        ``outside_night_window``.

        Returns:
            True if currently in night mode
        """
        _now = dt_util.now()
        current_time = _now.strftime("%H:%M")
        night_start, night_end = self.get_night_window()
        if current_time >= night_start:
            self._night_ended_on = None      # a new night begins
            self._last_night_window_path = "pre_midnight_in_night"
            return True
        if current_time < night_end:
            # Deliberately written as an explicit ``dt_util.now().date()``:
            # the #645 day-boundary registry scans for that form, and this
            # latch IS a day-boundary authority (declared there with its
            # restart answer). Folding it into ``_now.date()`` would save a
            # microsecond and make the registry blind to it.
            _today = dt_util.now().date()
            if self._night_ended_on == _today:
                self._last_night_window_path = (
                    "post_midnight_night_already_ended")
                return False
            # (#811 round 2, live 21.08) The STRING compare above carries no
            # date, and ``next_rising`` means today's sunrise before it
            # happens and TOMORROW's after. Once it rolls over, "06:26 <
            # 06:27" reads as night again — the phantom night that sealed a
            # clean 12 kWh record and made the morning verdict report a
            # one-minute record instead. The datetime path already carries
            # #416's next_rising_was_tomorrow correction, so ask it: if
            # today's (corrected) sunrise is already behind us, the night is
            # over, whatever the clock strings say.
            try:
                _sunrise_today = self.get_sunrise_datetime()
                if _sunrise_today is not None and _now >= _sunrise_today:
                    self._night_ended_on = _now.date()
                    self._last_night_window_path = "post_midnight_after_sunrise"
                    return False
            except Exception:  # noqa: BLE001 — never crash the night check
                pass
            # (#811, found live 20.08 06:22) At sunrise, sun.sun rolls
            # ``next_rising`` over to TOMORROW's — 1-2 minutes later on
            # the clock in the shrinking half of the year — and this
            # minute-granular compare would re-enter night for that
            # sliver: day at 06:22, night again seconds later, day at
            # 06:23. The #800 recorder sealed the real night on the
            # phantom re-entry and its morning verdict read a garbage
            # one-minute record. The sun's own state is authoritative
            # for "morning has broken": the ceiling (winter latest_end)
            # may end the night early, but a risen sun always ends it.
            try:
                sun = self.hass.states.get("sun.sun")
                if sun is not None and sun.state == "above_horizon":
                    self._night_ended_on = _today
                    self._last_night_window_path = (
                        "post_midnight_sun_already_up")
                    return False
            except Exception:  # noqa: BLE001 — veto only, never a crash
                pass
            self._last_night_window_path = "post_midnight_in_night"
            return True
        # The night is over for today (or has not started) — latch it so a
        # rolled-over sunrise cannot reopen it minutes later.
        if current_time < night_start:
            self._night_ended_on = _now.date()   # same day as _today above
        self._last_night_window_path = "outside_night_window"
        return False

    def get_night_window(self) -> tuple[Any, ...]:
        """Get the computed night window (start, end) as HH:MM strings.

        Returns:
            (night_start, night_end) tuple of HH:MM strings
        """
        sunrise = self.get_sunrise_time()
        latest_end = self._get_night_latest_end()

        night_start = self.get_night_start_time()
        night_end = min(sunrise, latest_end)
        return night_start, night_end

    def get_night_window_hours(self) -> float:
        """Get the available night charging hours.

        Accounts for midnight crossing (e.g., 21:00 to 06:00 = 9 hours).

        Records branch on ``self._last_night_hours_path`` (#424):
        ``crosses_midnight`` / ``same_day`` / ``parse_failed_fallback_8h``.

        Returns:
            Available hours as float (e.g., 9.5)
        """
        night_start, night_end = self.get_night_window()
        try:
            sh, sm = night_start.split(":")
            eh, em = night_end.split(":")
            start_mins = int(sh) * 60 + int(sm)
            end_mins = int(eh) * 60 + int(em)
            if end_mins <= start_mins:
                # Crosses midnight
                duration = (24 * 60 - start_mins) + end_mins
                self._last_night_hours_path = "crosses_midnight"
            else:
                duration = end_mins - start_mins
                self._last_night_hours_path = "same_day"
            return duration / 60.0
        except (ValueError, AttributeError):
            self._last_night_hours_path = "parse_failed_fallback_8h"
            return 8.0  # Safe fallback

    def get_night_end_time(self) -> str:
        """Get when night mode ends: min(sunrise, latest_end).

        Returns:
            Night end time in HH:MM format (e.g., "06:30" or "07:00").
        """
        _, night_end = self.get_night_window()
        return cast(str, night_end)

    def get_sunrise_time(self) -> str:
        """Get sunrise time from Home Assistant sun integration.

        Records the source on ``self._last_sunrise_source`` (#424):
        ``sun_integration`` / ``fallback_default``.

        Returns:
            Sunrise time in HH:MM format (local time), or "06:00" as fallback
        """
        try:
            sun_state = self.hass.states.get("sun.sun")
            if sun_state and sun_state.attributes:
                next_rising = sun_state.attributes.get("next_rising")
                if next_rising:
                    # Handle both datetime and string formats
                    if isinstance(next_rising, str):
                        # Parse ISO format string to datetime
                        next_rising = datetime.fromisoformat(next_rising.replace('Z', '+00:00'))
                    # Convert to local time string
                    self._last_sunrise_source = "sun_integration"
                    return dt_util.as_local(next_rising).strftime("%H:%M")
        except Exception as e:
            _LOGGER.debug(f"Could not get sunrise time, using default: {e}")

        # Fallback to default
        self._last_sunrise_source = "fallback_default"
        return "06:00"

    def get_sunset_plus_10_time(self) -> str:
        """Get sunset + 10 minutes time from Home Assistant sun integration.

        Records the source on ``self._last_sunset_source`` (#424):
        ``sun_integration`` / ``fallback_default``.

        Returns:
            Sunset+10 time in HH:MM format (local time), or "20:30" as fallback
        """
        try:
            sun_state = self.hass.states.get("sun.sun")
            if sun_state and sun_state.attributes:
                next_setting = sun_state.attributes.get("next_setting")
                if next_setting:
                    # Handle both datetime and string formats
                    if isinstance(next_setting, str):
                        # Parse ISO format string to datetime
                        next_setting = datetime.fromisoformat(next_setting.replace('Z', '+00:00'))
                    # Add 10 minutes and convert to local time string
                    sunset_plus_10 = dt_util.as_local(next_setting) + timedelta(minutes=10)
                    self._last_sunset_source = "sun_integration"
                    return sunset_plus_10.strftime("%H:%M")
        except Exception as e:
            _LOGGER.debug(f"Could not get sunset time, using default: {e}")

        # Fallback to default
        self._last_sunset_source = "fallback_default"
        return "20:30"

    def get_sunrise_datetime(self) -> datetime:
        """Get today's sunrise as a datetime object (local time).

        Returns:
            Sunrise datetime in local timezone, or 06:00 today as fallback
        """
        next_rising = None
        from_location = False
        try:
            sun_state = self.hass.states.get("sun.sun")
            if sun_state and sun_state.attributes:
                next_rising = sun_state.attributes.get("next_rising")
                # Handle both datetime and string formats
                if isinstance(next_rising, str):
                    # Parse ISO format string to datetime
                    next_rising = datetime.fromisoformat(next_rising.replace('Z', '+00:00'))
        except Exception as e:
            _LOGGER.debug(f"Could not get sunrise datetime, using default: {e}")
            next_rising = None
        if not isinstance(next_rising, datetime):
            # (#1432) No ``sun.sun`` (not set up yet after a restart): the
            # same next rising, from the home's location, read the same way
            # below. A fixed 06:00 put a winter morning restart in the new
            # meter day; once ``sun.sun`` came up the day stepped back, and
            # the device rows read yesterday again.
            next_rising = self._astral_next_rising()
            from_location = next_rising is not None
        if next_rising is not None:
            # Convert to local time
            sunrise = dt_util.as_local(next_rising)

            # BUG FIX: next_rising can be tomorrow's sunrise if called after today's sunrise
            # If sunrise is tomorrow, subtract 24 hours to get today's sunrise
            now = dt_util.now()
            if sunrise.date() > now.date():
                # (#1432) Today's own sunrise, from the location. Tomorrow's
                # minus 24 h is a minute or two later in autumn: the meter
                # day rolled minutes after sunrise.
                today = self._astral_sunrise(now.date())
                sunrise = (today if today is not None and today <= now
                           else sunrise - timedelta(days=1))
                # Same class of bug as #416 forecast_tracker.
                # Tracking here so we can see how often the
                # next_rising-is-tomorrow case fires in practice.
                self._last_sunrise_correction = "next_rising_was_tomorrow"
            else:
                self._last_sunrise_correction = "none"
            if from_location:
                self._last_sunrise_correction = "fallback_location"
            return sunrise

        # Fallback: 06:00 today in local time
        self._last_sunrise_correction = "fallback_default_06_00"
        now = dt_util.now()
        return now.replace(hour=6, minute=0, second=0, microsecond=0)

    def sunrise_on(self, day: date) -> datetime:
        """(#1432) The sunrise that opens the meter day ``day``, local time.

        One answer per date, from the home's location: the same at noon, at
        night and after a restart. Sensors build ``last_reset`` on it, and
        Home Assistant reads a changed ``last_reset`` as a new period — so it
        must not depend on the clock or on ``sun.sun``, whose next rising
        moves to tomorrow once the sun is up. A date with no sunrise (far
        north in winter) starts at midnight.
        """
        rising = self._astral_sunrise(day)
        return rising if rising is not None else dt_util.start_of_local_day(day)

    def _astral_sunrise(self, day: date) -> datetime | None:
        """(#1432) The sunrise on ``day`` from the home's location, local
        time — the same sum the sun integration makes. None when that date
        has no sunrise or there is no location to read.

        Astral picks the sunrise by the solar day at the home's longitude.
        Near the date line the clock's day is another one (Apia, Tonga), so
        the neighbours are tried and only a sunrise on ``day`` itself is
        taken."""
        try:
            from homeassistant.const import SUN_EVENT_SUNRISE
            from homeassistant.helpers.sun import get_astral_event_date
            for d in (day, day - timedelta(days=1), day + timedelta(days=1)):
                rising = get_astral_event_date(self.hass, SUN_EVENT_SUNRISE, d)
                if isinstance(rising, datetime):
                    rising = dt_util.as_local(rising)
                    if rising.date() == day:
                        return rising
        except Exception:  # noqa: BLE001 — no location reads as no sunrise
            return None
        return None

    def _astral_next_rising(self) -> datetime | None:
        """(#1432) The next sunrise from the home's location, UTC — what
        ``sun.sun`` publishes as ``next_rising``. None without a location."""
        try:
            from homeassistant.const import SUN_EVENT_SUNRISE
            from homeassistant.helpers.sun import get_astral_event_next
            rising = get_astral_event_next(self.hass, SUN_EVENT_SUNRISE)
        except Exception:  # noqa: BLE001 — no location reads as no sunrise
            return None
        return rising if isinstance(rising, datetime) else None

    def get_current_meter_day_sunrise_based(self) -> date:
        """Determine which 'meter day' we're in based on last sunrise.

        This enables daily energy tracking that resets at sunrise instead of a fixed time.
        - Before sunrise: still in yesterday's meter day
        - After sunrise: in today's meter day

        Returns:
            Date representing the current meter day

        Example:
            >>> # At 05:30 (before sunrise at 06:15):
            >>> time_manager.get_current_meter_day_sunrise_based()
            date(2024, 11, 17)  # Yesterday's date

            >>> # At 07:00 (after sunrise at 06:15):
            >>> time_manager.get_current_meter_day_sunrise_based()
            date(2024, 11, 18)  # Today's date
        """
        now = dt_util.now()
        sunrise_today = self.get_sunrise_datetime()

        if now < sunrise_today:
            # Before sunrise: still in yesterday's meter day
            self._last_meter_day_path = "before_sunrise"
            return (now.date() - timedelta(days=1))
        else:
            # After sunrise: in today's meter day
            self._last_meter_day_path = "after_sunrise"
            return now.date()

    def get_offset_time(self, offset: str = "00:00") -> datetime:
        """Get today's reset time based on offset.

        Args:
            offset: Time offset in HH:MM format (default: "00:00" for midnight)

        Returns:
            Datetime for today's reset time

        Example:
            >>> time_manager.get_offset_time("06:30")
            datetime(2024, 11, 18, 6, 30, 0)  # Today at 06:30
        """
        now = dt_util.now()

        try:
            hour, minute = offset.split(":")
            offset_time = now.replace(
                hour=int(hour),
                minute=int(minute),
                second=0,
                microsecond=0
            )
            self._last_offset_parse_path = "parsed"
            return offset_time
        except (ValueError, AttributeError):
            _LOGGER.warning(f"Invalid offset format '{offset}', using midnight")
            self._last_offset_parse_path = "parse_failed_fallback_midnight"
            return now.replace(hour=0, minute=0, second=0, microsecond=0)

    def get_current_meter_day_offset_based(self, offset: str = "00:00") -> date:
        """Determine which 'meter day' we're in based on a time offset.

        Args:
            offset: Time offset in HH:MM format for day reset

        Returns:
            Date representing the current meter day

        Example:
            >>> # At 05:30 with offset "06:00":
            >>> time_manager.get_current_meter_day_offset_based("06:00")
            date(2024, 11, 17)  # Yesterday (before 06:00 reset)

            >>> # At 07:00 with offset "06:00":
            >>> time_manager.get_current_meter_day_offset_based("06:00")
            date(2024, 11, 18)  # Today (after 06:00 reset)
        """
        now = dt_util.now()
        offset_time = self.get_offset_time(offset)

        if now < offset_time:
            # Before offset time: still in yesterday's meter day
            self._last_meter_day_path = "before_offset"
            return (now.date() - timedelta(days=1))
        else:
            # After offset time: in today's meter day
            self._last_meter_day_path = "after_offset"
            return now.date()

    def get_diagnostics(self) -> dict[str, Any]:
        """Return the audit telemetry surface (#424).

        Used by the coordinator to expose ``*_path`` strings on the
        existing night-window / forecast sensor surfaces. Mirrors the
        ``get_data`` pattern in ``forecast_tracker.py`` from #416.
        """
        return {
            "sunrise_source": self._last_sunrise_source,
            "sunset_source": self._last_sunset_source,
            "sunrise_correction": self._last_sunrise_correction,
            "night_window_path": self._last_night_window_path,
            "meter_day_path": self._last_meter_day_path,
            "night_hours_path": self._last_night_hours_path,
            "offset_parse_path": self._last_offset_parse_path,
        }
