"""Data update coordinator for the Cremalink integration."""

import asyncio
import logging
import time
from datetime import timedelta
from functools import partial

from cremalink.domain.device import Device
from cremalink.parsing.monitor.view import MonitorView
from cremalink.ecam.settings import SETTING_BIT_MAPS, SETTING_OPTION_MAPS
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    DOMAIN,
    KEEP_ALIVE_AFTER_ACTIVITY_SECONDS,
    SETTING_SELECTS,
    SETTING_SWITCHES,
    STANDBY_STATUSES,
)

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL_FAST = timedelta(seconds=1)
SCAN_INTERVAL_SLOW = timedelta(seconds=30)

#: Slow-lane statistics fetch cadence (minutes-scale per spec R10 — the
#: 0xA2 paging session and cloud property snapshots do not need fast polls).
STATISTICS_INTERVAL = timedelta(minutes=5)

#: Delay between a status transition into ``ready`` (a brew/hot-water/
#: cleaning cycle just ended) and a statistics refresh — the machine
#: commits its 0xA2 counters at pour end, so an immediate read can still
#: see the pre-commit table.
STATISTICS_BREW_SETTLE_SECONDS = 10.0

#: Settings tracking cadence. Panel-side changes republish the backing
#: ``dNNN`` datapoint within ~6 s of a ``request_property`` GET
#: (protocol.md §14.11); 15 s keeps HA state close to the machine without
#: flooding the single-GET-per-poll command queue.
SETTINGS_INTERVAL = timedelta(seconds=15)


def settings_hot_hints(option_maps, bit_maps):
    """Datapoint hints of the settings HA exposes (``SETTING_SELECTS`` and
    ``SETTING_SWITCHES``), not of every setting the library knows.

    The refresh requests only these, so interactive commands aren't starved
    by extra GETs on the single-GET-per-poll drain (protocol.md §14.12).
    """
    settings = [option_maps.get(key) for key, _ in SETTING_SELECTS]
    settings += [bit_maps.get(key) for key, *_ in SETTING_SWITCHES]
    return frozenset(s.datapoint_hint for s in settings if s and s.datapoint_hint)


_SETTINGS_HOT_HINTS = settings_hot_hints(SETTING_OPTION_MAPS, SETTING_BIT_MAPS)

#: Option settings HA exposes: ``get_settings`` evaluates only these, so a
#: setting the library adds never falls back to a slow ``0x95`` read here.
_SETTINGS_KEYS = frozenset(key for key, _ in SETTING_SELECTS)

#: Consecutive failed refreshes tolerated before entities go unavailable
#: (FR-035 — a single transient LAN/transport failure must not flap state).
#: At the 1 s awake cadence this means ~5 s of total monitor outage.
DEFAULT_FAILURE_THRESHOLD = 5

#: Monitor-fetch attempts per coordinator cycle — the machine drops or
#: delays answers when busy/rate-limited (observed 2026-10-14), and one
#: lost reply must not count as a refresh failure.
MONITOR_ATTEMPTS = 3
MONITOR_RETRY_DELAY = 0.7


class CremalinkCoordinator(DataUpdateCoordinator[MonitorView]):
    """Class to manage fetching data from the Cremalink device."""

    def __init__(
        self,
        hass: HomeAssistant,
        device: Device,
        embedded_server=None,
        monitor_poll_interval: float | None = None,
    ):
        """Initialize the coordinator.

        Args:
            hass: The Home Assistant instance.
            device: The Cremalink device instance.
            embedded_server: The device's `EmbeddedLocalServer` handle, if
                running in embedded local mode (`None` for cloud mode or
                the legacy external-server path).
        """
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=(
                timedelta(seconds=monitor_poll_interval)
                if monitor_poll_interval is not None
                else SCAN_INTERVAL_FAST
            ),
        )
        self.device = device
        self.embedded_server = embedded_server
        self._adaptive_interval = monitor_poll_interval is None
        # Slow-lane statistics state (T025) — fetched at STATISTICS_INTERVAL
        # cadence, not on every monitor poll.
        self.statistics = None
        self._statistics_fetched_at: float | None = None
        #: monotonic deadline for an event-driven statistics fetch — set
        #: when the monitor transitions into ``ready`` after a work cycle.
        self._statistics_due_at: float | None = None
        self._prev_status_name: str | None = None
        # None = unknown yet, True/False once the first fetch resolved.
        self.statistics_supported: bool | None = None
        # Read-failure retention (T045/FR-035).
        self.consecutive_failures = 0
        self.failure_threshold = DEFAULT_FAILURE_THRESHOLD
        # Settings slow lane (§14.11): machine-confirmed option values and
        # param-0x003F bit states, refreshed at SETTINGS_INTERVAL so
        # entities track panel-side edits, not just our own writes.
        self.settings: dict[str, int | None] | None = None
        self.setting_bits: dict[str, bool | None] | None = None
        self._settings_fetched_at: float | None = None
        # First-update fast path: land only the monitor so entities go
        # available ~1 poll in; slow lanes (profile/settings/statistics
        # GET bursts) defer to the next cycle — §14.12 queue discipline.
        self._first_update_done = False
        # Profile/settings/statistics run in one background task so a slow
        # cloud round never holds back the monitor update (§14.12).
        self._slow_lanes_task: asyncio.Task | None = None
        #: monotonic deadline until which the app-id registration is kept
        #: alive; every use of the machine from HA moves it (`note_activity`).
        self._keep_alive_until: float | None = None

    def note_activity(self) -> None:
        """Someone uses the machine from HA: keep the registration alive.

        Called for commands and for choosing or adjusting a drink, so the
        machine is already registered when the brew command follows.
        """
        self._keep_alive_until = time.monotonic() + KEEP_ALIVE_AFTER_ACTIVITY_SECONDS

    def _schedule_slow_lanes(self) -> None:
        """Start the slow lanes unless a previous round is still running."""
        if self._slow_lanes_task is not None and not self._slow_lanes_task.done():
            return
        self._slow_lanes_task = self.hass.async_create_background_task(
            self._async_slow_lanes(), name=f"{DOMAIN} slow lanes"
        )

    async def _async_slow_lanes(self) -> None:
        """Registration, profile, settings and statistics, then notify entities."""
        if (
            self._keep_alive_until is not None
            and time.monotonic() < self._keep_alive_until
        ):
            # Paces itself, only logs errors and does nothing on machines
            # without an app-id registration.
            await self.hass.async_add_executor_job(self.device.keep_registration_alive)
        refresh_profile = getattr(self.device, "refresh_current_profile", None)
        if refresh_profile is not None:
            try:
                await self.hass.async_add_executor_job(refresh_profile)
            except (OSError, ValueError, RuntimeError) as err:
                _LOGGER.debug("current-profile refresh failed: %s", err)
        await self._async_fetch_settings()
        await self._async_fetch_statistics()
        self.async_update_listeners()

    async def async_shutdown(self) -> None:
        """Cancel a running slow-lane round on unload."""
        if self._slow_lanes_task is not None and not self._slow_lanes_task.done():
            self._slow_lanes_task.cancel()
        await super().async_shutdown()

    async def _async_fetch_settings(self) -> None:
        """Refresh the tracked settings values/bits when due.

        ``get_settings`` requests + harvests the datapoints of the exposed
        settings (``SETTING_SELECTS``/``SETTING_SWITCHES``);
        ``get_setting_bits(refresh=False)`` then reads param ``0x003F``
        off the freshly stored republishes — one GET round total.
        Failures keep the previous values: transient LAN errors must
        not flap entity state (FR-035).
        """
        now = time.monotonic()
        if (
            self._settings_fetched_at is not None
            and now - self._settings_fetched_at < SETTINGS_INTERVAL.total_seconds()
        ):
            return
        self._settings_fetched_at = now
        get_settings = getattr(self.device, "get_settings", None)
        if get_settings is None:
            return
        try:
            values = await self.hass.async_add_executor_job(
                partial(get_settings, hints=_SETTINGS_HOT_HINTS, keys=_SETTINGS_KEYS)
            )
        except (OSError, ValueError, RuntimeError) as err:
            _LOGGER.debug("Settings fetch failed: %s", err)
            return
        self.settings = values
        get_setting_bits = getattr(self.device, "get_setting_bits", None)
        if get_setting_bits is None:
            return
        try:
            self.setting_bits = await self.hass.async_add_executor_job(
                partial(get_setting_bits, refresh=False)
            )
        except (OSError, ValueError, RuntimeError) as err:
            _LOGGER.debug("Setting-bits fetch failed: %s", err)

    async def _async_fetch_statistics(self) -> None:
        """Refresh the slow-lane statistics report when due.

        Paced per R10: at most one fetch per STATISTICS_INTERVAL. A
        transport that cannot serve the source (`NotImplementedError`)
        marks the feature unsupported permanently — no retry storms.
        Other errors keep the previous report.
        """
        now = time.monotonic()
        due = self._statistics_due_at is not None and now >= self._statistics_due_at
        if not due and (
            self._statistics_fetched_at is not None
            and now - self._statistics_fetched_at < STATISTICS_INTERVAL.total_seconds()
        ):
            return
        self._statistics_fetched_at = now
        self._statistics_due_at = None
        if self.statistics_supported is False:
            return
        get_statistics = getattr(self.device, "get_statistics", None)
        if get_statistics is None:
            # Devices/transports without the statistics API are treated
            # as unsupported — probe once, never retry.
            self.statistics_supported = False
            return
        try:
            self.statistics = await self.hass.async_add_executor_job(get_statistics)
            self.statistics_supported = True
        except NotImplementedError:
            self.statistics_supported = False
        except (OSError, ValueError, RuntimeError) as err:
            # keep the previous report on transient fetch failures
            _LOGGER.debug("Statistics fetch failed: %s", err)

    async def _async_update_data(self):
        """Fetch data from the device.

        Returns:
            The monitoring data from the device.

        Raises:
            UpdateFailed: If there is an error communicating with the device,
                or if the embedded local server has stopped unexpectedly
                (spec: 002-embedded-local-server, FR-012 — no custom
                auto-restart; recovery follows Home Assistant's own
                reload/retry mechanics).
        """
        if self.embedded_server is not None and self.embedded_server.state == "failed":
            raise UpdateFailed(
                f"Embedded local server for {getattr(self.device, 'dsn', '')} "
                "stopped unexpectedly"
            )

        try:
            data = await self.hass.async_add_executor_job(self._get_monitor)

            if (
                self.embedded_server is not None
                and data
                and getattr(data, "raw_b64", None)
            ):
                snapshot = getattr(data, "snapshot", None)
                self.embedded_server.log_telemetry(
                    "decoded_local_monitor",
                    {
                        "received_at": getattr(data, "received_at", None),
                        "raw_b64": data.raw_b64,
                        "parsed": data.parsed,
                        "warnings": getattr(snapshot, "warnings", []),
                        "errors": getattr(snapshot, "errors", []),
                    },
                    level=logging.DEBUG,
                )

            if (
                self._adaptive_interval
                and data
                and hasattr(data, "parsed")
                and isinstance(data.parsed, dict)
            ):
                status = data.parsed.get("status")
                if status == 0:  # if in standby, poll slowly
                    self.update_interval = SCAN_INTERVAL_SLOW
                elif status is not None:
                    self.update_interval = SCAN_INTERVAL_FAST

            status_name = getattr(data, "status_name", None)
            if (
                self._prev_status_name is not None
                and self._prev_status_name != status_name
                and status_name == "ready"
            ):
                # A work cycle (brew/hot water/milk/cleaning) just ended —
                # refresh statistics shortly after instead of waiting out
                # the 5-minute lane (user-observed: counter lagged minutes).
                self._statistics_due_at = (
                    time.monotonic() + STATISTICS_BREW_SETTLE_SECONDS
                )
            self._prev_status_name = status_name
            asleep = status_name in STANDBY_STATUSES
            if self.embedded_server is not None:
                # Tells the monitor/nudger jobs to drop to standby
                # cadence — polling a sleeping machine every few
                # seconds only produces noise (live-observed ~330
                # requests / 4 min after standby).
                self.embedded_server.set_machine_asleep(asleep)

            self.consecutive_failures = 0
            if not self._first_update_done:
                # First cycle after (re)start: return the monitor now.
                # The slow lanes below queue several property GETs and a
                # statistics paging session that drain at one command
                # per ~1.3 s machine poll (§14.12) — running them here
                # would hold entities unavailable tens of seconds. They
                # are due immediately on the next cycle (fetched-at is
                # still None).
                self._first_update_done = True
                return data
            if asleep:
                # Standby: profile/settings/statistics cannot change
                # while asleep (panel off, writes need an announced
                # session). Skipping the queued reads — together with
                # the server jobs' standby cadence — keeps the sleeping
                # machine quiet. The monitor snapshot above still flows
                # so entities keep their standby-state values.
                return data
            # Param-0x03EE profile readback (T055, protocol.md §5/§14.8):
            # track the machine's own selected profile so the select
            # entity follows panel-side changes. Skipped in standby; the
            # device self-throttles; failures must not flap the refresh.
            self._schedule_slow_lanes()
            return data
        except Exception as err:
            self.consecutive_failures += 1
            raise UpdateFailed(f"Error communicating with device: {err}") from err

    def _get_monitor(self):
        """Fetch the monitor with retries — runs in the executor.

        The machine intermittently drops or delays answers when busy;
        one lost reply must not count toward the unavailability
        threshold (the Status entity flapped to ``unknown`` on ~10 s
        hiccups otherwise).
        """
        last_err: Exception | None = None
        for attempt in range(MONITOR_ATTEMPTS):
            try:
                return self.device.get_monitor()
            except (OSError, ValueError, RuntimeError) as err:
                last_err = err
                if attempt + 1 < MONITOR_ATTEMPTS:
                    time.sleep(MONITOR_RETRY_DELAY)
        if last_err is not None:
            raise last_err
        return self.device.get_monitor()
