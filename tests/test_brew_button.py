"""Per-drink cleanup plus the session-scoped save-recipe button."""

import pytest
from cremalink.domain.device import RecipeParams
from custom_components.cremalink_ha import button as button_mod
from custom_components.cremalink_ha.const import CONF_CONNECTION_TYPE, CONNECTION_CLOUD
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry

from tests.helpers import (
    FakeMonitorData,
    make_device,
    make_entry,
    setup_entities,
)

_COMMANDS = ["espresso", "espresso_soul", "stop", "wakeup", "standby"]
_COMMAND_MAP = {
    "espresso": {"beverage_id": 1, "action": 1},
    "espresso_soul": {"beverage_id": 200, "action": 1},
    "stop": {"beverage_id": 16, "action": 2},
    "wakeup": {"power": "wake"},
    "standby": {"power": "standby"},
}


async def _setup(hass, **dev):
    entry = make_entry()
    device = make_device(
        get_commands=lambda: list(_COMMANDS), command_map=_COMMAND_MAP, **dev
    )
    monitor = FakeMonitorData(status_name="ready")
    return await setup_entities(hass, entry, device, button_mod, monitor)


class TestBeverageButtonRemoval:
    async def test_beverage_and_stop_commands_create_no_buttons(self, hass):
        """select.recipe + switch.brew_recipe own brew/stop — the button
        platform keeps only non-beverage commands."""
        _, entities = await _setup(hass)
        uids = {e.unique_id for e in entities}
        assert not any("espresso" in u or "stop" in u for u in uids)
        assert "entry1_brew_recipe" not in uids

    async def test_stale_beverage_button_registry_entries_removed(self, hass):
        """Pre-registered per-drink/stop/brew buttons are swept."""
        entry = make_entry()
        entry.add_to_hass(hass)
        ent_reg = entity_registry.async_get(hass)
        for uid, eid in (
            ("entry1_cmd_espresso", "button.brew_espresso"),
            ("entry1_cmd_stop", "button.stop_brewing"),
            ("entry1_brew_recipe", "button.brew_recipe"),
        ):
            ent_reg.async_get_or_create(
                "button",
                "cremalink_ha",
                uid,
                config_entry=entry,
                suggested_object_id=eid.removeprefix("button."),
            )
        device = make_device(
            get_commands=lambda: list(_COMMANDS), command_map=_COMMAND_MAP
        )
        await setup_entities(
            hass, entry, device, button_mod, FakeMonitorData(status_name="ready")
        )
        registry_uids = {reg.unique_id for reg in ent_reg.entities.values()}
        assert "entry1_cmd_espresso" not in registry_uids
        assert "entry1_cmd_stop" not in registry_uids
        assert "entry1_brew_recipe" not in registry_uids


def _params(beverage_id=1, values=None, source="profile"):
    return RecipeParams(
        profile_slot=1,
        beverage_id=beverage_id,
        values={1: 40, 2: 4, 27: 1} if values is None else values,
        source=source,
        bounds={1: (20, 40, 180), 2: (0, 4, 5), 27: (0, 1, 4)},
    )


async def _setup_save(hass, status="ready", is_busy=False, cloud=False, **dev):
    entry = make_entry(data={CONF_CONNECTION_TYPE: CONNECTION_CLOUD} if cloud else {})
    device = make_device(get_commands=list, **dev)
    monitor = FakeMonitorData(status_name=status, is_busy=is_busy)
    coordinator, entities = await setup_entities(
        hass, entry, device, button_mod, monitor
    )
    session = hass.data["cremalink_ha"][entry.entry_id]["recipe_session"]
    button = next(e for e in entities if e.unique_id == "entry1_save_recipe")
    return coordinator, button, session, device


class TestSaveRecipeButton:
    async def test_one_session_scoped_save_button(self, hass):
        _, entities = await _setup(hass)
        assert "entry1_save_recipe" in {e.unique_id for e in entities}

    async def test_press_calls_library_and_adopts_fresh_params(self, hass):
        calls = []
        reads = []
        fresh = _params(values={1: 50, 2: 4, 27: 4})

        def save(*args, **kwargs):
            calls.append((args, kwargs))
            return True

        def read(*args, **kwargs):
            reads.append((args, kwargs))
            return fresh

        _, button, session, _ = await _setup_save(
            hass, save_recipe=save, recipe_params=read
        )
        params = _params()
        session.select(1)
        session.params = params
        session.set_override(1, 50)
        await button.async_press()

        assert calls == [
            (
                (1,),
                {"profile_slot": 1, "overrides": {1: 50}, "params": params},
            )
        ]
        assert reads == [((1,), {"profile_slot": 1})]
        assert session.params is fresh  # includes machine-normalized tag 27
        assert session.overrides == {}

    async def test_press_falls_back_to_confirmed_effective_values(self, hass):
        # If the post-save params read falls back to defaults, the save is
        # still confirmed — keep the exact effective baseline it confirmed.
        def read(*args, **kwargs):
            return _params(values={1: 40}, source="default")

        _, button, session, _ = await _setup_save(hass, recipe_params=read)
        session.select(1)
        session.params = _params()
        session.set_override(1, 50)
        await button.async_press()

        assert session.params.source == "profile"
        assert session.params.values[1] == 50
        assert session.overrides == {}

    async def test_newer_override_changed_in_flight_survives_cleanup(self, hass):
        def save(*args, **kwargs):
            # A slider moved while the executor write was in flight: raw 5
            # is newer than the saved snapshot value 3 and must remain.
            session.set_override(2, 5)
            return True

        _, button, session, _ = await _setup_save(
            hass, save_recipe=save, recipe_params=lambda *a, **kw: _params()
        )
        session.select(1)
        session.params = _params()
        session.set_override(1, 50)
        session.set_override(2, 3)
        await button.async_press()

        assert session.overrides == {2: 5}

    async def test_false_confirmation_keeps_overrides(self, hass):
        _, button, session, _ = await _setup_save(
            hass, save_recipe=lambda *a, **kw: False
        )
        params = _params()
        session.select(1)
        session.params = params
        session.set_override(1, 50)
        with pytest.raises(HomeAssistantError, match="did not confirm"):
            await button.async_press()
        assert session.overrides == {1: 50}
        assert session.params is params

    async def test_library_error_keeps_overrides(self, hass):
        def save(*args, **kwargs):
            raise ConnectionError("machine unreachable")

        _, button, session, _ = await _setup_save(hass, save_recipe=save)
        session.select(1)
        session.params = _params()
        session.set_override(1, 50)
        with pytest.raises(HomeAssistantError, match="Could not save"):
            await button.async_press()
        assert session.overrides == {1: 50}

    async def test_unavailable_until_machine_scoped_params_are_ready(self, hass):
        _, button, session, _ = await _setup_save(hass)
        session.select(1)
        assert button.available is False
        session.params = _params()
        assert button.available is True

    async def test_unavailable_for_descriptor_defaults(self, hass):
        _, button, session, _ = await _setup_save(hass)
        session.select(1)
        session.params = _params(source="default")
        assert button.available is False
        with pytest.raises(HomeAssistantError, match="descriptor defaults"):
            await button.async_press()

    async def test_unavailable_for_inversion_recipe(self, hass):
        _, button, session, _ = await _setup_save(hass)
        session.select(10)  # flat white carries INVERSION(12)=1
        session.params = _params(
            beverage_id=10, values={1: 40, 2: 4, 9: 100, 12: 1, 27: 1}
        )
        assert button.available is False
        with pytest.raises(HomeAssistantError, match="not supported"):
            await button.async_press()

    async def test_unavailable_for_bean_recipe(self, hass):
        _, button, session, _ = await _setup_save(hass)
        session.select(0xC8)
        session.params = _params(beverage_id=0xC8)
        assert button.available is False

    async def test_unavailable_in_standby_and_while_busy(self, hass):
        _, button, session, _ = await _setup_save(hass, status="in_standby")
        session.select(1)
        session.params = _params()
        assert button.available is False

        _, button, session, _ = await _setup_save(hass, is_busy=True)
        session.select(1)
        session.params = _params()
        assert button.available is False

    async def test_unavailable_and_rejected_on_cloud_entries(self, hass):
        _, button, session, _ = await _setup_save(hass, cloud=True)
        session.select(1)
        session.params = _params()
        assert button.available is False
        with pytest.raises(HomeAssistantError, match="local network"):
            await button.async_press()

    async def test_press_requires_loaded_params(self, hass):
        _, button, session, _ = await _setup_save(hass)
        session.select(1)
        with pytest.raises(HomeAssistantError, match="not loaded"):
            await button.async_press()


async def _setup_reset(hass, status="ready", is_busy=False, cloud=False, **dev):
    entry = make_entry(data={CONF_CONNECTION_TYPE: CONNECTION_CLOUD} if cloud else {})
    device = make_device(get_commands=list, **dev)
    monitor = FakeMonitorData(status_name=status, is_busy=is_busy)
    coordinator, entities = await setup_entities(
        hass, entry, device, button_mod, monitor
    )
    session = hass.data["cremalink_ha"][entry.entry_id]["recipe_session"]
    button = next(e for e in entities if e.unique_id == "entry1_reset_recipe")
    return coordinator, button, session, device


class TestResetRecipeButton:
    async def test_one_session_scoped_reset_button(self, hass):
        _, entities = await _setup(hass)
        assert "entry1_reset_recipe" in {e.unique_id for e in entities}

    async def test_press_calls_library_and_adopts_fresh_params(self, hass):
        calls = []
        reads = []
        fresh = _params(values={1: 40, 2: 4, 27: 1})

        def reset(*args, **kwargs):
            calls.append((args, kwargs))
            return True

        def read(*args, **kwargs):
            reads.append((args, kwargs))
            return fresh

        _, button, session, _ = await _setup_reset(
            hass, reset_recipe=reset, recipe_params=read
        )
        params = _params(values={1: 50, 2: 4, 27: 4})
        session.select(1)
        session.params = params
        session.set_override(1, 55)
        await button.async_press()

        assert calls == [((1,), {"profile_slot": 1, "params": params})]
        assert reads == [((1,), {"profile_slot": 1})]
        assert session.params is fresh
        assert session.recipe_kind == "standard"
        # Reset does not silently discard a slider edit made for the next save.
        assert session.overrides == {1: 55}

    async def test_press_falls_back_to_confirmed_descriptor_values(self, hass):
        def read(*args, **kwargs):
            return _params(values={1: 40}, source="default")

        _, button, session, _ = await _setup_reset(hass, recipe_params=read)
        session.select(1)
        session.params = _params(values={1: 50, 2: 4, 27: 4})
        await button.async_press()

        assert session.params.source == "profile"
        assert session.params.values == {1: 40, 2: 4, 27: 1}
        assert session.recipe_kind == "standard"

    async def test_available_only_for_modified_standard_recipe(self, hass):
        _, button, session, _ = await _setup_reset(hass)
        session.select(1)
        session.params = _params(values={1: 40, 2: 4, 27: 1})
        assert session.recipe_kind == "standard"
        assert button.available is False
        with pytest.raises(HomeAssistantError, match="My Recipe"):
            await button.async_press()

        session.params = _params(values={1: 50, 2: 4, 27: 4})
        assert session.recipe_kind == "my_recipe"
        assert button.available is True

    async def test_custom_recipe_not_offered(self, hass):
        _, button, session, _ = await _setup_reset(hass)
        session.select(230)
        session.params = _params(beverage_id=230, values={1: 40, 2: 4, 27: 4})
        assert session.recipe_kind == "custom"
        assert button.available is False

    async def test_false_confirmation_raises(self, hass):
        _, button, session, _ = await _setup_reset(
            hass, reset_recipe=lambda *a, **kw: False
        )
        params = _params(values={1: 50, 2: 4, 27: 4})
        session.select(1)
        session.params = params
        with pytest.raises(HomeAssistantError, match="did not confirm"):
            await button.async_press()
        assert session.params is params

    async def test_unavailable_for_inversion_and_bean_recipes(self, hass):
        _, button, session, _ = await _setup_reset(hass)
        session.select(10)
        session.params = _params(
            beverage_id=10,
            values={1: 40, 2: 4, 9: 100, 12: 1, 27: 4},
        )
        assert button.available is False

        _, button, session, _ = await _setup_reset(hass)
        session.select(0xC8)
        session.params = _params(beverage_id=0xC8, values={1: 40, 27: 4})
        assert button.available is False

    async def test_unavailable_in_standby_busy_and_cloud(self, hass):
        _, button, session, _ = await _setup_reset(hass, status="in_standby")
        session.select(1)
        session.params = _params(values={1: 50, 2: 4, 27: 4})
        assert button.available is False

        _, button, session, _ = await _setup_reset(hass, is_busy=True)
        session.select(1)
        session.params = _params(values={1: 50, 2: 4, 27: 4})
        assert button.available is False

        _, button, session, _ = await _setup_reset(hass, cloud=True)
        session.select(1)
        session.params = _params(values={1: 50, 2: 4, 27: 4})
        assert button.available is False
        with pytest.raises(HomeAssistantError, match="local network"):
            await button.async_press()
