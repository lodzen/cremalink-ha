"""Actions of the Cremalink integration."""

from __future__ import annotations

import logging
from functools import partial
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import probatio as vol
else:
    try:
        import probatio as vol
    except ImportError:  # older HA ships only voluptuous
        import voluptuous as vol

from cremalink.domain.device import RecipeParams
from cremalink.ecam.catalog import CUSTOM_SLOT_IDS
from cremalink.ecam.params import (
    PARAMS,
    TAG_INVERSION,
    is_bean_beverage,
    to_display,
    to_raw,
)
from homeassistant.const import CONF_DEVICE_ID
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import service as service_helper

from .const import (
    CONF_CONNECTION_TYPE,
    CONNECTION_CLOUD,
    DOMAIN,
    NOT_READY_STATUSES,
)
from .favorites import MAX_FAVORITES

_LOGGER = logging.getLogger(__name__)

SERVICE_SAVE_DRINK = "save_drink"
SERVICE_SET_FAVORITES = "set_favorites"
ATTR_FAVORITES = "favorites"
ATTR_BEVERAGE = "beverage"
ATTR_BREW = "brew"

AMOUNT_FIELDS = {
    "coffee": 1,
    "taste": 2,
    "milk": 9,
    "water": 15,
    "tea_temperature": 13,
}

SAVE_DRINK_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_DEVICE_ID): cv.string,
        vol.Required(ATTR_BEVERAGE): vol.Any(cv.positive_int, cv.string),
        vol.Optional(ATTR_BREW, default=False): cv.boolean,
        **{vol.Optional(field): vol.Coerce(float) for field in AMOUNT_FIELDS},
    }
)


SET_FAVORITES_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_DEVICE_ID): cv.string,
        vol.Required(ATTR_FAVORITES): vol.All(
            cv.ensure_list, [cv.positive_int], vol.Length(max=MAX_FAVORITES)
        ),
    }
)


def _normalise(text: str) -> str:
    return " ".join(text.replace("_", " ").split()).casefold()


def _label_for(device: Any, beverage_id: int, fallback: Any) -> str:
    for command, entry in (getattr(device, "command_map", {}) or {}).items():
        if entry.get("beverage_id") != beverage_id or entry.get("action") == 2:
            continue
        return str(entry.get("name") or command.replace("_", " "))
    return str(fallback)


def _resolve_beverage(device: Any, beverage: Any) -> tuple[int, str]:
    if isinstance(beverage, int) or str(beverage).strip().isdigit():
        beverage_id = int(beverage)
        return beverage_id, _label_for(device, beverage_id, beverage)
    wanted = _normalise(str(beverage))
    for command, entry in (getattr(device, "command_map", {}) or {}).items():
        beverage_id = entry.get("beverage_id")
        if beverage_id is None or entry.get("action") == 2:
            continue
        if wanted in (
            _normalise(command),
            _normalise(str(entry.get("name", ""))),
        ):
            return int(beverage_id), str(entry.get("name") or command)
    raise ServiceValidationError(f"Unknown standard drink: {beverage}")


def _build_overrides(
    params: RecipeParams, amounts: dict[int, float], label: str
) -> dict[int, int]:
    overrides: dict[int, int] = {}
    for param_id, display in amounts.items():
        bounds = params.bounds.get(param_id)
        if bounds is None or param_id not in params.values:
            key = PARAMS[param_id].key
            raise ServiceValidationError(f"{label} has no setting '{key}'.")
        low, _default, high = bounds
        raw = to_raw(param_id, display)
        if raw < low or raw > high:
            key = PARAMS[param_id].key
            raise ServiceValidationError(
                f"{label}: {key} {display:g} is outside the machine's range "
                f"{to_display(param_id, low):g}–{to_display(param_id, high):g}."
            )
        overrides[param_id] = raw
    return overrides


def _entry_data(hass: HomeAssistant, device_id: str) -> tuple[dict, Any]:
    _device, config_entry = service_helper.async_get_device_and_config_entry(
        hass, DOMAIN, device_id, include_child_devices=False
    )
    data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id)
    if data is None:
        raise HomeAssistantError("The Cremalink device is not set up anymore.")
    return data, config_entry


def _raise_unless_ready(monitor: Any) -> None:
    status = getattr(monitor, "status_name", None) if monitor else None
    if status is None:
        raise HomeAssistantError(
            "The machine state is not loaded yet; try again in a moment."
        )
    if status in NOT_READY_STATUSES:
        raise HomeAssistantError("The machine is not ready; turn it on first.")
    if getattr(monitor, "is_busy", False):
        raise HomeAssistantError("The machine is busy; wait until it is ready.")


def _read_and_prepare(
    device: Any, beverage_input: Any, amounts: dict[int, float]
) -> tuple[int, str, RecipeParams, dict[int, int]]:
    beverage_id, label = _resolve_beverage(device, beverage_input)
    if beverage_id in CUSTOM_SLOT_IDS:
        raise ServiceValidationError(
            f"{label} is a custom recipe; custom recipe saving is not part of "
            "this action."
        )
    if is_bean_beverage(beverage_id):
        raise ServiceValidationError(
            f"Saving {label} is not supported yet because BeanAdapt recipes use "
            "bean-slot backing datapoints."
        )
    if not device.savable_recipe_params(beverage_id):
        raise ServiceValidationError(
            f"Saving {label} is not supported on this machine."
        )
    params = device.recipe_params(beverage_id)
    if params is None:
        raise HomeAssistantError(f"Could not read the stored recipe for {label}.")
    if params.source != "profile":
        raise HomeAssistantError(
            f"The machine's stored recipe values for {label} are not loaded; "
            "refusing to save descriptor defaults over them."
        )
    if params.values.get(TAG_INVERSION) == 1:
        raise ServiceValidationError(
            f"Saving {label} is not supported yet because it is an inversion recipe."
        )
    return beverage_id, label, params, _build_overrides(params, amounts, label)


async def _machine_job(hass: HomeAssistant, error: str, func, *args):
    try:
        return await hass.async_add_executor_job(func, *args)
    except HomeAssistantError:
        raise
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err
    except (OSError, TimeoutError, RuntimeError) as err:
        raise HomeAssistantError(f"{error}: {err}") from err


def _stored_params(
    params: RecipeParams,
    saved_overrides: dict[int, int],
    fresh_params: RecipeParams | None,
) -> RecipeParams:
    """The recipe as the machine stores it after a confirmed save."""
    if (
        fresh_params is not None
        and fresh_params.source == "profile"
        and fresh_params.beverage_id == params.beverage_id
        and fresh_params.profile_slot == params.profile_slot
    ):
        return fresh_params
    return RecipeParams(
        profile_slot=params.profile_slot,
        beverage_id=params.beverage_id,
        values={**params.values, **saved_overrides},
        source="profile",
        bounds=dict(params.bounds),
        bean_slot=params.bean_slot,
    )


def _adopt_saved_params(
    session: Any, stored: RecipeParams, saved_overrides: dict[int, int]
) -> bool:
    if session.selected_beverage != stored.beverage_id or session.params is None:
        return False
    current = session.params
    if (
        current.beverage_id != stored.beverage_id
        or current.profile_slot != stored.profile_slot
    ):
        return False
    session.params = stored
    for param_id, raw in saved_overrides.items():
        if session.overrides.get(param_id) == raw:
            session.overrides.pop(param_id, None)
    return True


async def _async_save_drink(hass: HomeAssistant, call: ServiceCall) -> None:
    """Save display-unit values of a standard drink, then brew it if asked."""
    data, config_entry = _entry_data(hass, call.data[CONF_DEVICE_ID])
    if config_entry.data.get(CONF_CONNECTION_TYPE) == CONNECTION_CLOUD:
        raise ServiceValidationError(
            "Saving recipes is currently supported only over the local network "
            "connection."
        )
    device = data["device"]
    coordinator = data["coordinator"]
    session = data.get("recipe_session")
    _raise_unless_ready(coordinator.data)
    amounts = {
        AMOUNT_FIELDS[field]: call.data[field]
        for field in AMOUNT_FIELDS
        if field in call.data
    }

    beverage_id, label, params, overrides = await _machine_job(
        hass,
        "Could not read the stored recipe",
        _read_and_prepare,
        device,
        call.data[ATTR_BEVERAGE],
        amounts,
    )
    save = partial(
        device.save_recipe,
        beverage_id,
        profile_slot=params.profile_slot,
        overrides=overrides,
        params=params,
    )
    confirmed = await _machine_job(hass, "Could not save the recipe", save)
    if not confirmed:
        raise HomeAssistantError(
            f"The machine did not confirm saving {label}; any changed values "
            "remain pending."
        )

    fresh_params = None
    try:
        fresh_params = await hass.async_add_executor_job(
            partial(device.recipe_params, beverage_id, profile_slot=params.profile_slot)
        )
    except (OSError, ValueError, RuntimeError) as err:
        _LOGGER.debug("recipe params refresh after save failed: %s", err)
    stored = _stored_params(params, overrides, fresh_params)
    if session is not None and _adopt_saved_params(session, stored, overrides):
        coordinator.async_update_listeners()
    if call.data[ATTR_BREW]:
        # Two steps on purpose: only a confirmed save is brewed, with the
        # normal brew frame and exactly the values the machine now stores.
        try:
            _raise_unless_ready(coordinator.data)
            await _machine_job(
                hass,
                "the brew command failed",
                partial(
                    device.brew,
                    beverage_id,
                    profile_slot=stored.profile_slot,
                    params=stored,
                ),
            )
        except HomeAssistantError as err:
            raise HomeAssistantError(
                f"{label} was saved, but brewing did not start: {err}"
            ) from err
    await coordinator.async_request_refresh()


async def _async_set_favorites(hass: HomeAssistant, call: ServiceCall) -> None:
    """Store the active profile's favourites, in the given order."""
    data, _config_entry = _entry_data(hass, call.data[CONF_DEVICE_ID])
    device = data["device"]
    if device.publishes_favorites():
        raise ServiceValidationError(
            "This machine keeps its own favorites; changing them from Home "
            "Assistant is not supported yet."
        )
    await data["favorites"].async_set(
        device.current_profile or 1, list(dict.fromkeys(call.data[ATTR_FAVORITES]))
    )
    data["coordinator"].async_update_listeners()


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the Cremalink actions."""
    hass.services.async_register(
        DOMAIN,
        SERVICE_SAVE_DRINK,
        partial(_async_save_drink, hass),
        schema=SAVE_DRINK_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_FAVORITES,
        partial(_async_set_favorites, hass),
        schema=SET_FAVORITES_SCHEMA,
    )
