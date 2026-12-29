"""Setting selects: option maps, gated writes, confirmed-state only (T035)."""

from pathlib import Path
from types import SimpleNamespace

import cremalink
import pytest
from cremalink.domain.device import Device
from cremalink.ecam.settings import SETTING_BIT_MAPS, SETTING_OPTION_MAPS
from custom_components.cremalink_ha import coordinator as coordinator_mod
from custom_components.cremalink_ha import select as select_mod
from custom_components.cremalink_ha.const import SETTING_SELECTS, SETTING_SWITCHES
from homeassistant.exceptions import HomeAssistantError

from tests.helpers import (
    FakeMonitorData,
    make_device,
    make_entry,
    setup_entities,
)


async def _setup(hass, **dev):
    entry = make_entry()
    device = make_device(**dev)
    monitor = FakeMonitorData(status_name="ready")
    return await setup_entities(hass, entry, device, select_mod, monitor)


DEVICES = Path(cremalink.__file__).parent / "devices"
ECAM452 = DEVICES / "ECAM452.json"
ECAM610 = DEVICES / "ECAM610.json"


def _by_uid(entities, uid):
    return next(e for e in entities if e.unique_id == uid)


class TestAutoOff:
    async def test_options_in_map_order(self, hass):
        _, entities = await _setup(hass)
        sel = _by_uid(entities, "entry1_setting_auto_off")
        assert sel.options == ["15 min", "30 min", "1 h", "3 h"]

    async def test_current_from_machine_read(self, hass):
        _, entities = await _setup(hass, get_settings=lambda **_: {"auto_off": 2})
        sel = _by_uid(entities, "entry1_setting_auto_off")
        assert sel.current_option == "1 h"

    async def test_select_writes_index_and_confirms(self, hass):
        writes = []

        def _set(key, index):
            writes.append((key, index))
            return True

        _, entities = await _setup(hass, set_setting=_set)
        sel = _by_uid(entities, "entry1_setting_auto_off")
        await sel.async_select_option("3 h")
        assert writes == [("auto_off", 3)]
        assert sel.current_option == "3 h"

    async def test_failed_write_keeps_previous_option(self, hass):
        _, entities = await _setup(hass, set_setting=lambda key, idx: False)
        sel = _by_uid(entities, "entry1_setting_auto_off")
        sel._current_option = "15 min"
        with pytest.raises(HomeAssistantError):
            await sel.async_select_option("3 h")
        assert sel.current_option == "15 min"

    @pytest.mark.parametrize("status", ["in_standby", "going_to_sleep", "waking_up"])
    async def test_setting_write_is_attempted_in_standby(self, status, hass):
        # Config changes work while the machine is asleep — the machine
        # processes data_request in standby and the app exposes these
        # settings there; only profile selection is unavailable.
        writes = []
        device = make_device(set_setting=lambda key, idx: writes.append(key) or True)
        monitor = FakeMonitorData(status_name=status)
        _, entities = await setup_entities(
            hass, make_entry(), device, select_mod, monitor
        )
        sel = _by_uid(entities, "entry1_setting_water_hardness")
        sel._current_option = "level_1"
        await sel.async_select_option("level_3")
        assert writes == ["water_hardness"]
        assert sel.current_option == "level_3"

    async def test_unconfirmed_write_is_a_clean_user_error(self, hass):
        def _timeout(key, idx):
            raise TimeoutError("no confirmation")

        _, entities = await _setup(hass, set_setting=_timeout)
        sel = _by_uid(entities, "entry1_setting_water_hardness")
        sel._current_option = "level_1"
        with pytest.raises(HomeAssistantError, match="did not confirm"):
            await sel.async_select_option("level_3")
        assert sel.current_option == "level_1"

    async def test_unknown_option_raises(self, hass):
        _, entities = await _setup(hass)
        sel = _by_uid(entities, "entry1_setting_auto_off")
        try:
            await sel.async_select_option("2 h")
        except ValueError:
            pass
        else:
            raise AssertionError("expected ValueError")


class TestWaterHardness:
    async def test_levels_displayed_one_based(self, hass):
        _, entities = await _setup(hass)
        sel = _by_uid(entities, "entry1_setting_water_hardness")
        assert sel.options == ["level_1", "level_2", "level_3", "level_4"]

    async def test_raw_index_maps_to_level(self, hass):
        _, entities = await _setup(hass, get_settings=lambda **_: {"water_hardness": 0})
        sel = _by_uid(entities, "entry1_setting_water_hardness")
        assert sel.current_option == "level_1"

    async def test_out_of_map_raw_index_unknown(self, hass):
        _, entities = await _setup(hass, get_settings=lambda **_: {"water_hardness": 9})
        sel = _by_uid(entities, "entry1_setting_water_hardness")
        assert sel.current_option is None

    async def test_select_writes_zero_based_index(self, hass):
        writes = []
        _, entities = await _setup(
            hass, set_setting=lambda key, idx: writes.append((key, idx)) or True
        )
        sel = _by_uid(entities, "entry1_setting_water_hardness")
        await sel.async_select_option("level_3")
        assert writes == [("water_hardness", 2)]


class TestCoffeeTemperature:
    async def test_options_and_current(self, hass):
        _, entities = await _setup(hass, get_settings=lambda **_: {"temperature": 1})
        sel = _by_uid(entities, "entry1_setting_temperature")
        # A map without setting_levels gets the library default: three.
        assert sel.options == ["low", "medium", "high"]
        assert sel.current_option == "medium"

    async def test_select_writes_index(self, hass):
        writes = []
        _, entities = await _setup(
            hass, set_setting=lambda key, idx: writes.append((key, idx)) or True
        )
        sel = _by_uid(entities, "entry1_setting_temperature")
        await sel.async_select_option("high")
        assert writes == [("temperature", 2)]

    async def test_only_the_levels_the_model_offers(self, hass):
        # The real ECAM452 map: three levels; a stored 3 ("max") has no label.
        eletta = Device.from_map(SimpleNamespace(), device_map_path=str(ECAM452))
        _, entities = await _setup(
            hass,
            get_settings=lambda **_: {"temperature": 3},
            setting_options=eletta.setting_options,
        )
        sel = _by_uid(entities, "entry1_setting_temperature")
        assert sel.options == ["low", "medium", "high"]
        assert sel.current_option is None
        with pytest.raises(ValueError):
            await sel.async_select_option("max")

    async def test_flag_off_creates_no_select(self, hass):
        _, entities = await _setup(hass, capabilities={"globalTemperature": False})
        assert "entry1_setting_temperature" not in {e.unique_id for e in entities}


class TestCapabilityGating:
    async def test_unsupported_capability_creates_no_select(self, hass):
        _, entities = await _setup(
            hass,
            capabilities={
                "auto_off_settings": False,
                "water_hardness_settings": True,
            },
        )
        uids = {e.unique_id for e in entities}
        assert "entry1_setting_auto_off" not in uids
        assert "entry1_setting_water_hardness" in uids


class TestCoordinatorTracking:
    async def test_panel_side_change_tracked_via_coordinator(self, hass):
        """§14.11: panel edits republish the dNNN — coordinator.settings
        drives the entity between own writes."""
        _, entities = await _setup(hass, get_settings=lambda **_: {"auto_off": 2})
        sel = _by_uid(entities, "entry1_setting_auto_off")
        assert sel.current_option == "1 h"
        sel.coordinator.settings = {"auto_off": 0}
        sel._handle_coordinator_update()
        assert sel.current_option == "15 min"

    async def test_unmapped_value_does_not_clobber_known_option(self, hass):
        _, entities = await _setup(hass, get_settings=lambda **_: {"auto_off": 2})
        sel = _by_uid(entities, "entry1_setting_auto_off")
        sel.coordinator.settings = {"auto_off": None}
        sel._handle_coordinator_update()
        assert sel.current_option == "1 h"

    async def test_confirmed_select_survives_stale_coordinator_snapshot(self, hass):
        """§14.11: a confirmed select patches the tracked snapshot, so a
        pre-write coordinator value must not flap the option back."""
        _, entities = await _setup(
            hass,
            get_settings=lambda **_: {"auto_off": 2},
            set_setting=lambda key, idx: True,
        )
        sel = _by_uid(entities, "entry1_setting_auto_off")
        sel.coordinator.settings = {"auto_off": 2}
        await sel.async_select_option("15 min")
        sel._handle_coordinator_update()
        assert sel.current_option == "15 min"

    async def test_soul_map_offers_four_levels_on_its_datapoint(self, hass):
        soul = Device.from_map(SimpleNamespace(), device_map_path=str(ECAM610))
        hint = SETTING_OPTION_MAPS["temperature"].datapoint_hint
        assert [n for n in soul.settings_datapoints if hint in n] == [
            "d281_mchn_sett_temp"
        ]
        assert hint in coordinator_mod._SETTINGS_HOT_HINTS
        _, entities = await _setup(
            hass,
            get_settings=lambda **_: {"temperature": 3},
            setting_options=soul.setting_options,
        )
        sel = _by_uid(entities, "entry1_setting_temperature")
        assert sel.options == ["low", "medium", "high", "max"]
        assert sel.current_option == "max"


class TestSettingsHotHints:
    def test_hints_come_from_the_exposed_settings(self):
        exposed = {
            SETTING_OPTION_MAPS[key].datapoint_hint for key, _ in SETTING_SELECTS
        }
        exposed |= {
            SETTING_BIT_MAPS[key].datapoint_hint for key, *_ in SETTING_SWITCHES
        }
        assert coordinator_mod._SETTINGS_HOT_HINTS == exposed

    def test_a_new_library_setting_does_not_change_the_polling(self):
        extra = SimpleNamespace(datapoint_hint="_new_setting")
        options = {**SETTING_OPTION_MAPS, "new_setting": extra}
        bits = {**SETTING_BIT_MAPS, "new_bit": extra}
        hints = coordinator_mod.settings_hot_hints(options, bits)
        assert hints == coordinator_mod._SETTINGS_HOT_HINTS
        assert "_new_setting" not in hints

    async def test_refresh_evaluates_only_the_exposed_settings(self, hass):
        calls = []

        def _get_settings(**kwargs):
            calls.append(kwargs)
            return {}

        coordinator, _ = await _setup(hass, get_settings=_get_settings)
        coordinator._settings_fetched_at = None
        await coordinator._async_fetch_settings()
        assert calls[-1]["keys"] == {key for key, _ in SETTING_SELECTS}
        assert calls[-1]["hints"] == coordinator_mod._SETTINGS_HOT_HINTS
