"""Favourites kept in Home Assistant for machines without their own list."""

import pytest
import voluptuous
from custom_components.cremalink_ha import select as select_mod
from custom_components.cremalink_ha.const import DOMAIN
from custom_components.cremalink_ha.favorites import FavoriteStore
from custom_components.cremalink_ha.services import async_setup_services
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr

from tests.helpers import FakeMonitorData, make_device, make_entry, setup_entities
from tests.test_recipe_select import _catalog, _recipe_select


async def _setup(hass, **dev):
    entry = make_entry()
    device = make_device(
        beverage_catalog=lambda **_: _catalog(1, 2, 7), current_profile=1, **dev
    )
    _, entities = await setup_entities(
        hass, entry, device, select_mod, FakeMonitorData(status_name="ready")
    )
    entry.mock_state(hass, ConfigEntryState.LOADED)
    async_setup_services(hass)
    device_id = (
        dr.async_get(hass)
        .async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, entry.entry_id)}
        )
        .id
    )
    return _recipe_select(entities), device, device_id


async def _set(hass, device_id, favorites):
    await hass.services.async_call(
        DOMAIN,
        "set_favorites",
        {"device_id": device_id, "favorites": favorites},
        blocking=True,
    )


async def test_favorites_are_kept_per_profile_and_across_restarts(hass):
    select, device, device_id = await _setup(hass)
    await _set(hass, device_id, [7, 2, 7])
    assert select.extra_state_attributes["favorite_beverages"] == [7, 2]
    device.current_profile = 2
    assert select.extra_state_attributes["favorite_beverages"] == []

    reloaded = FavoriteStore(hass, "entry1")
    await reloaded.async_load()
    assert reloaded.get(1) == [7, 2]


async def test_more_than_twelve_are_rejected(hass):
    _, _, device_id = await _setup(hass)
    with pytest.raises(voluptuous.Invalid):
        await _set(hass, device_id, list(range(1, 14)))


async def test_a_machine_with_its_own_list_is_shown_but_not_changed(hass):
    select, _, device_id = await _setup(
        hass, publishes_favorites=lambda: True, favorite_beverages=lambda: [2, 1]
    )
    attrs = select.extra_state_attributes
    assert attrs["favorites_source"] == "machine"
    assert attrs["favorite_beverages"] == [2, 1]
    with pytest.raises(ServiceValidationError, match="its own favorites"):
        await _set(hass, device_id, [7])
