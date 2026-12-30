"""The app-id registration is kept alive only while HA uses the machine."""

from pathlib import Path
from types import SimpleNamespace

import cremalink
import pytest
from cremalink.domain.device import BeanSystem, Device, RecipeParams
from cremalink.ecam.profiles import ProfileSlot
from custom_components.cremalink_ha import button as button_mod
from custom_components.cremalink_ha import coordinator as coordinator_mod
from custom_components.cremalink_ha import number as number_mod
from custom_components.cremalink_ha import select as select_mod
from custom_components.cremalink_ha import switch as switch_mod
from custom_components.cremalink_ha.const import KEEP_ALIVE_AFTER_ACTIVITY_SECONDS

from tests.helpers import (
    FakeMonitorData,
    make_coordinator,
    make_device,
    make_entry,
    setup_entities,
)

DEVICES = Path(cremalink.__file__).parent / "devices"


@pytest.fixture
def clock(monkeypatch):
    """The coordinator module's monotonic clock, moved by hand."""
    now = SimpleNamespace(value=1000.0)
    monkeypatch.setattr(
        coordinator_mod, "time", SimpleNamespace(monotonic=lambda: now.value)
    )
    return now


async def _poll(coordinator):
    await coordinator._async_update_data()
    if coordinator._slow_lanes_task is not None:
        await coordinator._slow_lanes_task


def _coordinator(hass, status_name="ready"):
    calls = []
    device = make_device(keep_registration_alive=lambda: calls.append(1))
    monitor = FakeMonitorData(status_name=status_name)
    return make_coordinator(hass, device, monitor=monitor), calls


class TestKeepAliveWindow:
    async def test_idle_machine_is_left_alone(self, hass, clock):
        coordinator, calls = _coordinator(hass)
        await _poll(coordinator)
        assert calls == []

    async def test_runs_on_every_poll_until_the_window_ends(self, hass, clock):
        coordinator, calls = _coordinator(hass)
        coordinator.note_activity()
        await _poll(coordinator)
        clock.value += KEEP_ALIVE_AFTER_ACTIVITY_SECONDS - 1
        await _poll(coordinator)
        assert len(calls) == 2
        clock.value += 1
        await _poll(coordinator)
        assert len(calls) == 2

    async def test_another_use_moves_the_window(self, hass, clock):
        coordinator, calls = _coordinator(hass)
        coordinator.note_activity()
        clock.value += KEEP_ALIVE_AFTER_ACTIVITY_SECONDS - 1
        coordinator.note_activity()
        clock.value += KEEP_ALIVE_AFTER_ACTIVITY_SECONDS - 1
        await _poll(coordinator)
        assert calls == [1]

    async def test_not_in_standby(self, hass, clock):
        coordinator, calls = _coordinator(hass, "in_standby")
        coordinator.note_activity()
        await _poll(coordinator)
        assert calls == []


class TestWithTheRealLibrary:
    """The packaged maps decide whether anything is sent at all."""

    @pytest.mark.parametrize(
        ("model", "registers"), [("ECAM452", True), ("ECAM610", False)]
    )
    async def test_registers_only_where_the_map_has_an_app_id(
        self, hass, model, registers
    ):
        sent = []

        def send_command(command, alternative_property=None):
            sent.append(alternative_property)
            return {}

        transport = SimpleNamespace(
            get_property=lambda name: {"value": "0"} if name == "app_id" else None,
            send_command=send_command,
        )
        machine = Device.from_map(
            transport, device_map_path=str(DEVICES / f"{model}.json")
        )
        machine.app_id_confirm_seconds = 0.0
        machine.app_id_confirm_own_seconds = 0.0
        machine.app_id_confirm_unregistered_seconds = 0.0
        device = make_device(keep_registration_alive=machine.keep_registration_alive)
        monitor = FakeMonitorData(status_name="ready")
        coordinator = make_coordinator(hass, device, monitor=monitor)
        coordinator.note_activity()
        await _poll(coordinator)
        assert ("app_device_connected" in sent) is registers
        assert bool(sent) is registers


_PARAMS = RecipeParams(
    beverage_id=0x01,
    profile_slot=1,
    values={1: 60},
    bounds={1: (30, 40, 60)},
    source="stored",
)
_MACHINE = {
    "get_commands": lambda: ["rinse"],
    "recipe_params": lambda bid, **_: _PARAMS,
    "get_profiles": lambda: [ProfileSlot(index=2, name="Bob", icon=0)],
    "beverage_catalog": lambda **_: [
        SimpleNamespace(bev_id=0x01, kind="builtin", name=None)
    ],
    "brew_entry": lambda bid: {"name": "Espresso"},
    "catalog_datapoints": ["d251_beansystem_1"],
    "bean_systems": lambda: [BeanSystem(slot=1, name="House", selected=True)],
}


async def _entity(hass, module, unique_id):
    entry = make_entry()
    coordinator, entities = await setup_entities(
        hass,
        entry,
        make_device(**_MACHINE),
        module,
        FakeMonitorData(status_name="ready"),
    )
    session = hass.data["cremalink_ha"][entry.entry_id]["recipe_session"]
    session.select(0x01)
    session.params = _PARAMS
    session.loading = False
    return coordinator, next(e for e in entities if e.unique_id == unique_id)


@pytest.mark.parametrize(
    ("module", "key", "method", "args"),
    [
        (button_mod, "cmd_rinse", "async_press", ()),
        (number_mod, "recipe_param_1", "async_set_native_value", (50,)),
        (switch_mod, "power", "async_turn_on", ()),
        (switch_mod, "brew_recipe", "async_turn_on", ()),
        (switch_mod, "brew_recipe", "async_turn_off", ()),
        (switch_mod, "setting_beep", "async_turn_on", ()),
        (select_mod, "profile", "async_select_option", ("Bob",)),
        (select_mod, "recipe", "async_select_option", ("Espresso",)),
        (select_mod, "setting_auto_off", "async_select_option", ("15 min",)),
        (select_mod, "bean_system", "async_select_option", ("House",)),
    ],
)
async def test_using_the_machine_opens_the_window(hass, module, key, method, args):
    coordinator, entity = await _entity(hass, module, f"entry1_{key}")
    assert coordinator._keep_alive_until is None
    await getattr(entity, method)(*args)
    assert coordinator._keep_alive_until is not None
