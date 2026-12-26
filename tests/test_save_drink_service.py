"""The card-facing save_drink action for standard recipes."""

import pytest
from cremalink.domain.device import RecipeParams
from custom_components.cremalink_ha import async_setup
from custom_components.cremalink_ha import button as button_mod
from custom_components.cremalink_ha.const import (
    CONF_CONNECTION_TYPE,
    CONNECTION_CLOUD,
    DOMAIN,
)
from custom_components.cremalink_ha.services import (
    SERVICE_SAVE_DRINK,
    async_setup_services,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr

from tests.helpers import (
    FakeMonitorData,
    make_device,
    make_entry,
    setup_entities,
)

_COMMAND_MAP = {
    "espresso": {"beverage_id": 1, "action": 1, "name": "Espresso"},
    "flat_white": {"beverage_id": 10, "action": 1, "name": "Flat White"},
    "espresso_soul": {"beverage_id": 200, "action": 1, "name": "Espresso Soul"},
    "stop": {"beverage_id": 16, "action": 2, "name": "Stop"},
}


def _params(beverage_id=1, values=None, source="profile"):
    return RecipeParams(
        profile_slot=1,
        beverage_id=beverage_id,
        values={1: 40, 2: 4, 27: 1} if values is None else values,
        source=source,
        bounds={1: (20, 40, 180), 2: (0, 4, 5), 27: (0, 1, 4)},
    )


async def _setup_service(hass, status="ready", is_busy=False, cloud=False, **dev):
    entry = make_entry(data={CONF_CONNECTION_TYPE: CONNECTION_CLOUD} if cloud else {})
    device = make_device(command_map=_COMMAND_MAP, **dev)
    monitor = FakeMonitorData(status_name=status, is_busy=is_busy)
    coordinator, _entities = await setup_entities(
        hass, entry, device, button_mod, monitor
    )
    entry.mock_state(hass, ConfigEntryState.LOADED)
    async_setup_services(hass)
    dev_reg = dr.async_get(hass)
    device_entry = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
    )
    session = hass.data[DOMAIN][entry.entry_id]["recipe_session"]
    return coordinator, session, device, device_entry.id


async def _call(hass, device_id, **data):
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SAVE_DRINK,
        {"device_id": device_id, "beverage": 1, **data},
        blocking=True,
    )


async def test_async_setup_registers_save_drink(hass):
    await async_setup(hass, {})
    assert hass.services.has_service(DOMAIN, SERVICE_SAVE_DRINK)


class TestSaveDrinkService:
    async def test_numeric_beverage_saves_display_values_and_cleans_session(self, hass):
        saves = []
        reads = []
        base = _params()
        fresh = _params(values={1: 50, 2: 4, 27: 4})

        def read(*args, **kwargs):
            reads.append((args, kwargs))
            return fresh if len(reads) == 2 else base

        def save(*args, **kwargs):
            saves.append((args, kwargs))
            return True

        _, session, _, device_id = await _setup_service(
            hass, recipe_params=read, save_recipe=save
        )
        session.select(1)
        session.params = base
        session.set_override(1, 50)

        await _call(hass, device_id, beverage=1, coffee=50, brew=False)

        assert saves == [
            (
                (1,),
                {"profile_slot": 1, "overrides": {1: 50}, "params": base},
            )
        ]
        assert reads == [((1,), {}), ((1,), {"profile_slot": 1})]
        assert session.params is fresh
        assert session.overrides == {}

    async def test_command_name_resolves_and_milk_is_converted_to_raw(self, hass):
        saves = []
        params = _params(
            values={1: 40, 2: 4, 9: 100, 27: 1},
        )
        params.bounds[9] = (50, 100, 300)

        def save(*args, **kwargs):
            saves.append((args, kwargs))
            return True

        _, session, _, device_id = await _setup_service(
            hass,
            recipe_params=lambda *a, **kw: params,
            save_recipe=save,
        )
        await _call(hass, device_id, beverage="Espresso", milk=12.0)

        assert saves[0][1]["overrides"] == {9: 120}

    async def test_save_and_brew_brews_the_confirmed_values(self, hass):
        calls = []
        fresh = _params(values={1: 50, 2: 4, 27: 4})

        def save(*args, **kwargs):
            calls.append(("save", args, kwargs["overrides"]))
            return True

        _, _, _, device_id = await _setup_service(
            hass,
            recipe_params=lambda *a, **kw: fresh if calls else _params(),
            save_recipe=save,
            brew=lambda *a, **kw: calls.append(("brew", a, kw)),
        )
        await _call(hass, device_id, coffee=50, brew=True)
        assert calls == [
            ("save", (1,), {1: 50}),
            ("brew", (1,), {"profile_slot": 1, "params": fresh}),
        ]

    async def test_unconfirmed_save_is_not_brewed(self, hass):
        brews = []
        _, _, _, device_id = await _setup_service(
            hass,
            recipe_params=lambda *a, **kw: _params(),
            save_recipe=lambda *a, **kw: False,
            brew=lambda *a, **kw: brews.append(a),
        )
        with pytest.raises(HomeAssistantError, match="did not confirm"):
            await _call(hass, device_id, coffee=50, brew=True)
        assert brews == []

    async def test_failed_brew_says_the_recipe_was_saved(self, hass):
        def brew(*args, **kwargs):
            raise ConnectionError("offline")

        _, _, _, device_id = await _setup_service(
            hass,
            recipe_params=lambda *a, **kw: _params(),
            save_recipe=lambda *a, **kw: True,
            brew=brew,
        )
        with pytest.raises(HomeAssistantError, match="was saved, but .* offline"):
            await _call(hass, device_id, coffee=50, brew=True)

    async def test_machine_without_recipe_saving_is_refused(self, hass):
        reads = []
        _, _, _, device_id = await _setup_service(
            hass,
            savable_recipe_params=lambda bid: (),
            recipe_params=lambda *a, **kw: reads.append(a),
        )
        with pytest.raises(ServiceValidationError, match="not supported on this"):
            await _call(hass, device_id, coffee=50)
        assert reads == []

    @pytest.mark.parametrize("beverage", [230, 200])
    async def test_custom_and_bean_recipes_are_refused(self, hass, beverage):
        reads = []

        def read(*args, **kwargs):
            reads.append((args, kwargs))
            return _params(beverage_id=beverage)

        _, _, _, device_id = await _setup_service(hass, recipe_params=read)
        with pytest.raises(ServiceValidationError):
            await _call(hass, device_id, beverage=beverage)
        assert reads == []

    async def test_inversion_recipe_is_refused_after_the_profile_read(self, hass):
        params = _params(
            beverage_id=10,
            values={1: 40, 2: 4, 9: 100, 12: 1, 27: 1},
        )
        _, _, _, device_id = await _setup_service(
            hass, recipe_params=lambda *a, **kw: params
        )
        with pytest.raises(ServiceValidationError, match="inversion"):
            await _call(hass, device_id, beverage=10)

    async def test_cloud_entry_is_refused(self, hass):
        _, _, _, device_id = await _setup_service(hass, cloud=True)
        with pytest.raises(ServiceValidationError, match="local network"):
            await _call(hass, device_id, coffee=50)

    async def test_standby_is_refused_before_machine_io(self, hass):
        reads = []
        _, _, _, device_id = await _setup_service(
            hass,
            status="in_standby",
            recipe_params=lambda *a, **kw: reads.append(1) or _params(),
        )
        with pytest.raises(HomeAssistantError, match="not ready"):
            await _call(hass, device_id, coffee=50)
        assert reads == []

    async def test_busy_is_refused_before_machine_io(self, hass):
        reads = []
        _, _, _, device_id = await _setup_service(
            hass,
            is_busy=True,
            recipe_params=lambda *a, **kw: reads.append(1) or _params(),
        )
        with pytest.raises(HomeAssistantError, match="busy"):
            await _call(hass, device_id, coffee=50)
        assert reads == []

    async def test_descriptor_defaults_are_not_saved(self, hass):
        _, _, _, device_id = await _setup_service(
            hass, recipe_params=lambda *a, **kw: _params(source="default")
        )
        with pytest.raises(HomeAssistantError, match="descriptor defaults"):
            await _call(hass, device_id, coffee=50)

    async def test_out_of_bounds_amount_is_rejected_before_saving(self, hass):
        saves = []
        _, _, _, device_id = await _setup_service(
            hass,
            recipe_params=lambda *a, **kw: _params(),
            save_recipe=lambda *a, **kw: saves.append((a, kw)) or True,
        )
        with pytest.raises(ServiceValidationError, match="outside"):
            await _call(hass, device_id, coffee=200)
        assert saves == []

    async def test_amount_for_an_absent_ingredient_is_rejected(self, hass):
        saves = []
        _, _, _, device_id = await _setup_service(
            hass,
            recipe_params=lambda *a, **kw: _params(),
            save_recipe=lambda *a, **kw: saves.append((a, kw)) or True,
        )
        with pytest.raises(ServiceValidationError, match="no setting"):
            await _call(hass, device_id, milk=10)
        assert saves == []

    async def test_false_confirmation_keeps_session_overrides(self, hass):
        _, session, _, device_id = await _setup_service(
            hass,
            recipe_params=lambda *a, **kw: _params(),
            save_recipe=lambda *a, **kw: False,
        )
        params = _params()
        session.select(1)
        session.params = params
        session.set_override(1, 50)
        with pytest.raises(HomeAssistantError, match="did not confirm"):
            await _call(hass, device_id, coffee=50)
        assert session.params is params
        assert session.overrides == {1: 50}

    async def test_default_post_save_read_falls_back_to_confirmed_values(self, hass):
        reads = []
        base = _params()

        def read(*args, **kwargs):
            reads.append((args, kwargs))
            if len(reads) == 1:
                return base
            return _params(source="default")

        _, session, _, device_id = await _setup_service(
            hass,
            recipe_params=read,
            save_recipe=lambda *a, **kw: True,
        )
        session.select(1)
        session.params = base
        session.set_override(1, 50)

        await _call(hass, device_id, coffee=50)

        assert session.params is not base
        assert session.params.values[1] == 50
        assert session.params.source == "profile"
        assert session.overrides == {}

    async def test_newer_override_changed_in_flight_survives_cleanup(self, hass):
        session_holder = {}

        def save(*args, **kwargs):
            session_holder["session"].set_override(2, 5)
            return True

        _, session, _, device_id = await _setup_service(
            hass,
            recipe_params=lambda *a, **kw: _params(),
            save_recipe=save,
        )
        session_holder["session"] = session
        session.select(1)
        session.params = _params()
        session.set_override(1, 50)
        session.set_override(2, 3)

        await _call(hass, device_id, coffee=50, taste=3)

        assert session.overrides == {2: 5}

    async def test_reloaded_session_in_flight_still_adopts_fresh_baseline(self, hass):
        session_holder = {}
        reads = []
        replacement = _params()
        base = _params()
        fresh = _params(values={1: 50, 2: 4, 27: 4})

        def read(*args, **kwargs):
            reads.append((args, kwargs))
            return fresh if len(reads) == 2 else base

        def save(*args, **kwargs):
            session_holder["session"].params = replacement
            return True

        _, session, _, device_id = await _setup_service(
            hass,
            recipe_params=read,
            save_recipe=save,
        )
        session_holder["session"] = session
        session.select(1)
        session.params = base
        session.set_override(1, 50)

        await _call(hass, device_id, coffee=50)

        assert session.params is fresh
        assert session.overrides == {}

    async def test_unknown_device_is_a_validation_error(self, hass):
        async_setup_services(hass)
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SAVE_DRINK,
                {"device_id": "missing", "beverage": 1},
                blocking=True,
            )
