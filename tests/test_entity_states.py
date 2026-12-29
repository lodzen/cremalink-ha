"""Entity state reliability: enum translations, standby suppression,
read-failure retention (T042 — FR-033/034/035)."""

import json
from pathlib import Path

from cremalink.domain.device import RecipeParams
from custom_components.cremalink_ha import binary_sensor as bs_mod
from custom_components.cremalink_ha import sensor as sensor_mod
from custom_components.cremalink_ha.coordinator import DEFAULT_FAILURE_THRESHOLD
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.helpers.update_coordinator import UpdateFailed

from tests.helpers import (
    FakeMonitorData,
    make_coordinator,
    make_device,
    make_entry,
    setup_entities,
)

EN_JSON = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "cremalink_ha"
    / "translations"
    / "en.json"
)


async def _setup(hass, module, monitor=None, **dev):
    entry = make_entry()
    device = make_device(**dev)
    return await setup_entities(
        hass, entry, device, module, monitor or FakeMonitorData(status_name="ready")
    )


async def _finish_slow_lanes(coordinator):
    task = coordinator._slow_lanes_task
    if task is not None:
        await task


class TestEnumTranslations:
    async def test_enum_sensors_declare_translation_key_and_options(self, hass):
        _, entities = await _setup(hass, sensor_mod)
        by_key = {e.unique_id: e for e in entities}
        for uid, expected_options in (
            ("entry1_status_name", {"in_standby", "waking_up", "ready"}),
            ("entry1_accessory_name", {"none", "latte_crema_hot"}),
            (
                "entry1_recipe_kind",
                {"standard", "my_recipe", "custom", "unknown"},
            ),
        ):
            entity = by_key[uid]
            assert entity._attr_device_class == SensorDeviceClass.ENUM
            assert entity._attr_translation_key
            assert expected_options.issubset(set(entity._attr_options))

    async def test_every_enum_option_has_state_translation(self, hass):
        translations = json.loads(EN_JSON.read_text())
        state_maps = translations["entity"]["sensor"]
        _, entities = await _setup(hass, sensor_mod)
        for entity in entities:
            options = getattr(entity, "_attr_options", None)
            if not options:
                continue
            key = entity._attr_translation_key
            states = state_maps[key]["state"]
            for option in options:
                assert option in states, f"{key}.{option} untranslated"

    async def test_no_raw_token_surfaces_as_state(self, hass):
        # A translated status label never looks like `in_standby` to the
        # user — the entity only carries the option key + translation.
        _, entities = await _setup(hass, sensor_mod)
        translations = json.loads(EN_JSON.read_text())
        for entity in entities:
            if not getattr(entity, "_attr_options", None):
                continue  # only enum sensors carry state translations
            key = entity._attr_translation_key
            for label in translations["entity"]["sensor"][key]["state"].values():
                assert "_" not in label


class TestRecipeKindSensor:
    async def test_selected_recipe_classification(self, hass):
        coordinator, entities = await _setup(hass, sensor_mod)
        sensor = next(e for e in entities if e.unique_id == "entry1_recipe_kind")
        session = hass.data["cremalink_ha"]["entry1"]["recipe_session"]

        assert sensor.native_value == "unknown"
        session.select(1)
        session.params = RecipeParams(
            profile_slot=1,
            beverage_id=1,
            values={1: 45, 2: 4, 27: 4},
            source="profile",
            bounds={1: (20, 40, 180), 2: (0, 4, 5), 27: (0, 1, 4)},
        )
        assert sensor.native_value == "my_recipe"

        session.select(80)
        session.params = RecipeParams(
            profile_slot=1,
            beverage_id=80,
            values={1: 40, 2: 4, 27: 255},
            source="profile",
            bounds={1: (20, 40, 180), 2: (0, 4, 5), 27: (0, 1, 4)},
        )
        assert sensor.native_value == "standard"

        session.select(1)
        session.params = RecipeParams(
            profile_slot=1,
            beverage_id=1,
            values={1: 40, 2: 4, 27: 1},
            source="profile",
            bounds={1: (20, 40, 180), 2: (0, 4, 5), 27: (0, 1, 4)},
        )
        assert sensor.native_value == "standard"

        session.select(230)
        session.params = RecipeParams(
            profile_slot=1,
            beverage_id=230,
            values={1: 40, 27: 4},
            source="profile",
            bounds={1: (20, 40, 180), 27: (0, 1, 4)},
        )
        assert sensor.native_value == "custom"

        session.select(1)
        session.params = RecipeParams(
            profile_slot=1,
            beverage_id=1,
            values={1: 40, 2: 4, 27: 1},
            source="default",
            bounds={1: (20, 40, 180), 2: (0, 4, 5), 27: (0, 1, 4)},
        )
        assert sensor.native_value == "unknown"

    async def test_recipe_kind_updates_with_coordinator_data(self, hass):
        coordinator, entities = await _setup(hass, sensor_mod)
        sensor = next(e for e in entities if e.unique_id == "entry1_recipe_kind")
        session = hass.data["cremalink_ha"]["entry1"]["recipe_session"]
        session.select(1)
        session.params = RecipeParams(
            profile_slot=1,
            beverage_id=1,
            values={1: 45, 2: 4, 27: 4},
            source="profile",
            bounds={1: (20, 40, 180), 2: (0, 4, 5), 27: (0, 1, 4)},
        )
        coordinator.async_set_updated_data(FakeMonitorData(status_name="ready"))
        assert sensor.native_value == "my_recipe"


class TestStandbySuppression:
    async def test_latched_alarm_bit_suppressed_in_standby(self, hass):
        # A standby frame carries alarm bit 0 (empty tank latched) — the
        # problem sensor must keep reporting its last live value (OK).
        monitor = FakeMonitorData(status_name="in_standby", is_watertank_empty=True)
        _, entities = await _setup(hass, bs_mod, monitor)
        sensor = next(e for e in entities if e.unique_id == "entry1_is_watertank_empty")
        assert sensor.is_on is not True

    async def test_live_alarm_still_reported_when_awake(self, hass):
        monitor = FakeMonitorData(status_name="ready", is_watertank_empty=True)
        _, entities = await _setup(hass, bs_mod, monitor)
        sensor = next(e for e in entities if e.unique_id == "entry1_is_watertank_empty")
        assert sensor.is_on is True

    async def test_accessory_retains_last_live_value_in_standby(self, hass):
        coordinator, entities = await _setup(
            hass,
            sensor_mod,
            FakeMonitorData(status_name="ready", accessory_name="latte_crema_hot"),
        )
        sensor = next(e for e in entities if e.unique_id == "entry1_accessory_name")
        assert sensor.native_value == "latte_crema_hot"
        # Standby frame arrives with accessory flapped to none.
        coordinator.data = FakeMonitorData(
            status_name="in_standby", accessory_name="none"
        )
        assert sensor.native_value == "latte_crema_hot"

    async def test_status_tracks_live_frame_even_in_standby(self, hass):
        coordinator, entities = await _setup(
            hass,
            sensor_mod,
            FakeMonitorData(status_name="ready", accessory_name="latte_crema_hot"),
        )
        sensor = next(e for e in entities if e.unique_id == "entry1_status_name")
        coordinator.data = FakeMonitorData(status_name="in_standby")
        assert sensor.native_value == "in_standby"

    async def test_busy_not_derived_from_stale_action_byte(self, hass):
        monitor = FakeMonitorData(status_name="in_standby", is_busy=True)
        _, entities = await _setup(hass, bs_mod, monitor)
        sensor = next(e for e in entities if e.unique_id == "entry1_is_busy")
        assert sensor.is_on is not True


class TestFailureRetention:
    async def _coordinator_with_failures(self, hass, failures):
        coordinator, entities = await _setup(hass, sensor_mod)
        coordinator.consecutive_failures = failures
        return coordinator, entities

    async def test_state_retained_below_threshold(self, hass):
        _, entities = await self._coordinator_with_failures(hass, 1)
        sensor = next(e for e in entities if e.unique_id == "entry1_status_name")
        assert sensor.available is True
        assert sensor.native_value == "ready"

    async def test_unavailable_at_threshold(self, hass):
        _, entities = await self._coordinator_with_failures(
            hass, DEFAULT_FAILURE_THRESHOLD
        )
        for entity in entities:
            assert entity.available is False

    async def test_failed_refresh_increments_counter_and_keeps_data(self, hass):
        def _fail():
            raise ConnectionError("lan timeout")

        device = make_device(get_monitor=_fail)
        # monitor=None — setup must not override the failing get_monitor.
        coordinator, _ = await setup_entities(hass, make_entry(), device, sensor_mod)
        monitor = FakeMonitorData(status_name="ready")
        coordinator.data = monitor
        coordinator.failure_threshold = DEFAULT_FAILURE_THRESHOLD

        async def _refresh():
            try:
                await coordinator._async_update_data()
            except UpdateFailed:
                pass

        for expected in (1, 2):
            await _refresh()
            assert coordinator.consecutive_failures == expected
            assert coordinator.data is monitor

    async def test_successful_refresh_resets_counter(self, hass):
        monitor = FakeMonitorData(status_name="ready", parsed={"status": 7})
        device = make_device(get_monitor=lambda: monitor)
        coordinator, _ = await setup_entities(
            hass, make_entry(), device, sensor_mod, monitor
        )
        coordinator.consecutive_failures = 2
        await coordinator._async_update_data()
        assert coordinator.consecutive_failures == 0


class TestCurrentProfileRefresh:
    async def test_current_profile_refreshed_when_awake(self, hass):
        # T055: the machine's own selected profile (param 0x03EE) is
        # re-read on monitor cycles while the machine is on.
        calls = []
        monitor = FakeMonitorData(status_name="ready")
        device = make_device(
            get_monitor=lambda: monitor,
            refresh_current_profile=lambda: calls.append(1),
        )
        coordinator, _ = await setup_entities(
            hass, make_entry(), device, sensor_mod, monitor
        )
        await coordinator._async_update_data()
        await _finish_slow_lanes(coordinator)
        assert calls == [1]

    async def test_first_update_lands_monitor_before_slow_lanes(self, hass):
        # §14.12: the first cycle after (re)start returns the monitor
        # immediately so entities go available — the profile/settings/
        # statistics GET bursts defer to the next cycle (they drain at
        # one command per ~1.3 s machine poll).
        calls = []
        settings_calls = []
        monitor = FakeMonitorData(status_name="ready")
        device = make_device(
            get_monitor=lambda: monitor,
            refresh_current_profile=lambda: calls.append(1),
            get_settings=lambda **_: settings_calls.append(1) or {},
        )
        coordinator, _ = await setup_entities(
            hass, make_entry(), device, sensor_mod, monitor
        )
        coordinator._first_update_done = False
        await coordinator._async_update_data()
        assert calls == []
        assert settings_calls == []
        await coordinator._async_update_data()
        await _finish_slow_lanes(coordinator)
        assert calls == [1]
        assert settings_calls == [1]

    async def test_slow_lanes_skipped_in_standby_and_resume_on_wake(self, hass):
        # Standby traffic gate: profile/settings/statistics cannot
        # change while the machine sleeps (panel off, writes need an
        # announced session) — queueing their GETs only produced the
        # user-observed request drip against the sleeping machine
        # (~330 requests / 4 min live). On wake the lanes resume.
        calls = []
        settings_calls = []
        stats_calls = []
        monitor = FakeMonitorData(status_name="in_standby")
        device = make_device(
            get_monitor=lambda: monitor,
            refresh_current_profile=lambda: calls.append(1),
        )
        orig_settings = device.get_settings
        device.get_settings = lambda **kw: settings_calls.append(1) or orig_settings(
            **kw
        )
        orig_stats = device.get_statistics
        device.get_statistics = lambda: stats_calls.append(1) or orig_stats()
        coordinator, _ = await setup_entities(
            hass, make_entry(), device, sensor_mod, monitor
        )
        await coordinator._async_update_data()
        assert calls == []
        assert settings_calls == []
        assert stats_calls == []
        monitor.status_name = "ready"
        await coordinator._async_update_data()
        await _finish_slow_lanes(coordinator)
        assert calls == [1]
        assert settings_calls == [1]
        assert stats_calls == [1]

    async def test_embedded_server_informed_of_sleep_state(self, hass):
        # The coordinator mirrors the monitor's standby status into the
        # embedded server so its monitor/nudger jobs drop to standby
        # cadence — that is what silences the per-second PUT nudges.
        spy_calls = []

        class _Spy:
            state = "running"

            def set_machine_asleep(self, asleep):
                spy_calls.append(asleep)

        monitor = FakeMonitorData(status_name="ready")
        device = make_device(get_monitor=lambda: monitor)
        coordinator = make_coordinator(
            hass, device, monitor=monitor, embedded_server=_Spy()
        )
        coordinator.data = monitor
        await coordinator._async_update_data()
        assert spy_calls == [False]
        monitor.status_name = "in_standby"
        await coordinator._async_update_data()
        assert spy_calls == [False, True]

    async def test_profile_refresh_failure_keeps_refresh_healthy(self, hass):
        def _boom():
            raise OSError("lan timeout")

        monitor = FakeMonitorData(status_name="ready")
        device = make_device(get_monitor=lambda: monitor, refresh_current_profile=_boom)
        coordinator, _ = await setup_entities(
            hass, make_entry(), device, sensor_mod, monitor
        )
        await coordinator._async_update_data()
        assert coordinator.consecutive_failures == 0
