"""Button platform for the Cremalink integration."""

import logging
from functools import partial

from cremalink.domain.device import RecipeParams
from cremalink.ecam.params import TAG_INVERSION, is_bean_beverage
from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    BUTTON_UNAVAILABLE_STATUSES,
    CONF_CONNECTION_TYPE,
    CONNECTION_CLOUD,
    DOMAIN,
    NOT_BREWING_STATUSES,
    NOT_READY_STATUSES,
    TRANSLATED_COMMANDS,
    device_info,
)
from .coordinator import CremalinkCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up the button platform.

    Args:
        hass: The Home Assistant instance.
        entry: The config entry.
        async_add_entities: Function to add entities.
    """
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator = data["coordinator"]
    device = data["device"]
    session = data.get("recipe_session")

    # Get available commands from the device
    cmds = await hass.async_add_executor_job(device.get_commands)

    command_map = getattr(device, "command_map", {}) or {}
    kept: list[str] = []
    entities = []
    for cmd in cmds:
        # Filter out power commands as they might be handled elsewhere
        if cmd.lower() in ["wakeup", "standby", "refresh"]:
            continue
        # Beverage commands move to select.recipe + switch.brew_recipe
        # (spec FR-004/FR-018). ``stop`` is a beverage_id entry too
        # (action=STOPV2) — turn_off on the brew switch sends it.
        if "beverage_id" in (command_map.get(cmd) or {}):
            continue
        kept.append(cmd)
        entities.append(CremalinkButton(coordinator, device, cmd, entry))
    if session is not None:
        entities.extend(
            (
                CremalinkSaveRecipeButton(coordinator, device, session, entry),
                CremalinkResetRecipeButton(coordinator, device, session, entry),
            )
        )

    # Sweep orphaned button registry entries: per-drink buttons removed in
    # favour of select.recipe + switch.brew_recipe would otherwise linger
    # as unavailable rows forever (any cmd button not recreated this run —
    # also covers drinks dropped from a changed custom device map, and the
    # retired button.brew_recipe/button.cmd_stop).
    ent_reg = er.async_get(hass)
    keep_uids = {f"{entry.entry_id}_cmd_{cmd}" for cmd in kept}
    if session is not None:
        keep_uids.update(
            {f"{entry.entry_id}_save_recipe", f"{entry.entry_id}_reset_recipe"}
        )
    for reg in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if reg.domain == "button" and reg.unique_id not in keep_uids:
            _LOGGER.info("Removing stale button entity %s", reg.entity_id)
            ent_reg.async_remove(reg.entity_id)

    async_add_entities(entities)


class CremalinkButton(CoordinatorEntity[CremalinkCoordinator], ButtonEntity):
    """Representation of a Cremalink button."""

    _attr_has_entity_name = True

    def __init__(self, coordinator, device, cmd, entry):
        """Initialize the button.

        Args:
            coordinator: The data update coordinator.
            device: The Cremalink device instance.
            cmd: The command associated with this button.
            entry: The config entry.
        """
        super().__init__(coordinator)
        self.device = device
        self._cmd = cmd
        self._title = cmd.replace("_", " ").title()
        if cmd in TRANSLATED_COMMANDS:
            self._attr_translation_key = f"cmd_{cmd}"
        else:
            # A command of a custom device map: no translation shipped.
            self._attr_name = f"Brew {self._title}"
        self._attr_unique_id = f"{entry.entry_id}_cmd_{cmd}"
        self._attr_icon = "mdi:coffee"
        self._connection_type = entry.data.get(CONF_CONNECTION_TYPE)
        self._attr_device_info = device_info(entry, device)

    @property
    def available(self):
        """Stop only while a brew runs; drinks unless asleep, waking or brewing.

        The transition into standby (``going_to_sleep``) does not make any
        button unavailable; standby itself does. A press during the
        transition is rejected in :meth:`async_press`. ``is_busy`` (the
        monitor's action byte, latched in standby) only counts as a running
        brew while the status says so.
        """
        data = self.coordinator.data
        if not super().available or not data:
            return False
        status = data.status_name
        if status is None:
            # No monitor reading yet (startup): do not claim availability
            # that the first real reading may withdraw seconds later.
            return False
        brewing = status not in NOT_BREWING_STATUSES and bool(data.is_busy)
        if self._title == "Stop":
            return brewing
        return status not in BUTTON_UNAVAILABLE_STATUSES and not brewing

    async def async_press(self):
        """Handle the button press."""
        data = self.coordinator.data
        # Stop is always sent (harmless when idle); drinks need a ready machine.
        if self._title != "Stop" and data:
            if data.status_name in NOT_READY_STATUSES:
                raise HomeAssistantError("The machine is not ready; turn it on first.")
            if data.is_busy:
                raise HomeAssistantError("The machine is busy; wait until it is ready.")
        self.coordinator.note_activity()
        await self.hass.async_add_executor_job(self.device.do, self._cmd)
        await self.coordinator.async_request_refresh()


class CremalinkSaveRecipeButton(CoordinatorEntity[CremalinkCoordinator], ButtonEntity):
    """Persist the selected recipe's effective slider values.

    One button follows ``select.recipe`` rather than creating one entity
    per drink. The write is deliberately explicit: brewing remains
    transient, while this button sends the session's stored values plus
    pending overrides through the library's confirmed ``SAVE_BEVERAGE``
    path. BeanAdapt and inversion recipes stay unavailable because their
    save encodings/datapoints are unresolved in protocol.md §14.13.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator, device, session, entry):
        super().__init__(coordinator)
        self.device = device
        self.session = session
        self._attr_translation_key = "save_recipe"
        self._attr_unique_id = f"{entry.entry_id}_save_recipe"
        self._attr_icon = "mdi:content-save-outline"
        self._connection_type = entry.data.get(CONF_CONNECTION_TYPE)
        self._attr_device_info = device_info(entry, device)

    def _unsupported_recipe(self) -> bool:
        beverage_id = self.session.selected_beverage
        if beverage_id is not None and is_bean_beverage(beverage_id):
            return True
        params = self.session.params
        return bool(params and params.values.get(TAG_INVERSION) == 1)

    @property
    def available(self):
        """Available only with machine-confirmed params on a ready machine.

        ``source="default"`` is good enough for a transient brew fallback,
        but not for a persistent write: saving descriptor defaults could
        clobber recipe fields the machine never read back.
        """
        data = self.coordinator.data
        if not super().available or not data or data.status_name is None:
            return False
        if self._connection_type == CONNECTION_CLOUD:
            return False  # cloud save semantics are unresearched (v1: LAN-only)
        if not self.session.ready or not self.session.savable_params:
            return False
        params = self.session.params
        if params is None or params.source != "profile":
            return False
        brewing = data.status_name not in NOT_BREWING_STATUSES and bool(data.is_busy)
        return data.status_name not in BUTTON_UNAVAILABLE_STATUSES and not brewing

    async def async_press(self):
        """Save stored values + the pending overrides snapshot."""
        if self._connection_type == CONNECTION_CLOUD:
            raise HomeAssistantError(
                "Saving recipes is currently supported only over the local "
                "network connection."
            )
        data = self.coordinator.data
        if data:
            if data.status_name in NOT_READY_STATUSES:
                raise HomeAssistantError("The machine is not ready; turn it on first.")
            if data.is_busy:
                raise HomeAssistantError("The machine is busy; wait until it is ready.")
        beverage_id = self.session.selected_beverage
        if beverage_id is None:
            raise HomeAssistantError("Select a recipe first.")
        if not self.session.ready:
            raise HomeAssistantError(
                "Recipe parameters are not loaded yet for the selected "
                "recipe/profile — wait for them to appear, then save."
            )
        params = self.session.params
        if params is None or params.source != "profile":
            raise HomeAssistantError(
                "The machine's stored recipe values are not loaded; refusing "
                "to save descriptor defaults over them."
            )
        if self._unsupported_recipe():
            raise HomeAssistantError(
                "Saving this recipe type is not supported yet (BeanAdapt or "
                "inversion recipe)."
            )

        saved_overrides = dict(self.session.overrides)
        try:
            ok = await self.hass.async_add_executor_job(
                partial(
                    self.device.save_recipe,
                    beverage_id,
                    profile_slot=params.profile_slot,
                    overrides=saved_overrides,
                    params=params,
                )
            )
        except (OSError, TimeoutError, RuntimeError, ValueError) as err:
            raise HomeAssistantError(f"Could not save the recipe: {err}") from err
        if not ok:
            raise HomeAssistantError(
                "The machine did not confirm the recipe save; any changed "
                "values remain pending."
            )

        # The library already forced a fresh backing-blob read for its own
        # confirmation. Re-read through the public params API so the session
        # picks up machine-normalized management values too; if that read
        # degrades to defaults, fall back to the values whose adjustable
        # part the save confirmed. A recipe/profile switch mid-flight must
        # not adopt the old scope or clear the new session's overrides.
        fresh_params = None
        try:
            fresh_params = await self.hass.async_add_executor_job(
                partial(
                    self.device.recipe_params,
                    beverage_id,
                    profile_slot=params.profile_slot,
                )
            )
        except (OSError, ValueError, RuntimeError) as err:
            _LOGGER.debug("recipe params refresh after save failed: %s", err)
        if (
            self.session.selected_beverage != beverage_id
            or self.session.params is not params
        ):
            return
        if (
            fresh_params is not None
            and fresh_params.source == "profile"
            and fresh_params.beverage_id == params.beverage_id
            and fresh_params.profile_slot == params.profile_slot
        ):
            self.session.params = fresh_params
        else:
            effective = dict(params.values)
            effective.update(saved_overrides)
            self.session.params = RecipeParams(
                profile_slot=params.profile_slot,
                beverage_id=params.beverage_id,
                values=effective,
                source="profile",
                bounds=dict(params.bounds),
                bean_slot=params.bean_slot,
            )
        # Clear only the exact snapshot values that were saved. A slider
        # moved while the write was in flight is a newer pending override
        # and must survive cleanup.
        for param_id, raw in saved_overrides.items():
            if self.session.overrides.get(param_id) == raw:
                self.session.overrides.pop(param_id, None)
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()


class CremalinkResetRecipeButton(CoordinatorEntity[CremalinkCoordinator], ButtonEntity):
    """Reset the selected standard recipe's machine-managed customization.

    The button is only offered while the loaded profile recipe is already
    classified as ``My Recipe`` (``INDEX_LENGTH == 4``). Pressing it calls
    the library's guarded ``DELETE_BEVERAGE`` reset path and waits for the
    machine's descriptor-default republish; it never toggles a protocol
    flag directly. Custom recipes are not offered here because their
    delete semantics are separate.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator, device, session, entry):
        super().__init__(coordinator)
        self.device = device
        self.session = session
        self._attr_translation_key = "reset_recipe"
        self._attr_unique_id = f"{entry.entry_id}_reset_recipe"
        self._attr_icon = "mdi:restore"
        self._connection_type = entry.data.get(CONF_CONNECTION_TYPE)
        self._attr_device_info = device_info(entry, device)

    def _unsupported_recipe(self) -> bool:
        beverage_id = self.session.selected_beverage
        if beverage_id is not None and is_bean_beverage(beverage_id):
            return True
        params = self.session.params
        return bool(params and params.values.get(TAG_INVERSION) == 1)

    @property
    def available(self):
        data = self.coordinator.data
        if not super().available or not data or data.status_name is None:
            return False
        if self._connection_type == CONNECTION_CLOUD:
            return False
        if not self.session.ready or not self.session.savable_params:
            return False
        params = self.session.params
        if params is None or params.source != "profile":
            return False
        if self.session.recipe_kind != "my_recipe":
            return False
        brewing = data.status_name not in NOT_BREWING_STATUSES and bool(data.is_busy)
        return data.status_name not in BUTTON_UNAVAILABLE_STATUSES and not brewing

    async def async_press(self):
        if self._connection_type == CONNECTION_CLOUD:
            raise HomeAssistantError(
                "Resetting recipes is currently supported only over the local "
                "network connection."
            )
        data = self.coordinator.data
        if data:
            if data.status_name in NOT_READY_STATUSES:
                raise HomeAssistantError("The machine is not ready; turn it on first.")
            if data.is_busy:
                raise HomeAssistantError("The machine is busy; wait until it is ready.")
        beverage_id = self.session.selected_beverage
        if beverage_id is None:
            raise HomeAssistantError("Select a recipe first.")
        if not self.session.ready:
            raise HomeAssistantError(
                "Recipe parameters are not loaded yet for the selected "
                "recipe/profile — wait for them to appear, then reset."
            )
        params = self.session.params
        if params is None or params.source != "profile":
            raise HomeAssistantError(
                "The machine's stored recipe values are not loaded; refusing "
                "to reset descriptor defaults."
            )
        if self._unsupported_recipe():
            raise HomeAssistantError(
                "Resetting this recipe type is not supported yet (BeanAdapt or "
                "inversion recipe)."
            )
        if self.session.recipe_kind != "my_recipe":
            raise HomeAssistantError(
                "Only a modified standard recipe (My Recipe) can be reset."
            )

        try:
            ok = await self.hass.async_add_executor_job(
                partial(
                    self.device.reset_recipe,
                    beverage_id,
                    profile_slot=params.profile_slot,
                    params=params,
                )
            )
        except (OSError, TimeoutError, RuntimeError, ValueError) as err:
            raise HomeAssistantError(f"Could not reset the recipe: {err}") from err
        if not ok:
            raise HomeAssistantError(
                "The machine did not confirm the standard-recipe reset."
            )

        fresh_params = None
        try:
            fresh_params = await self.hass.async_add_executor_job(
                partial(
                    self.device.recipe_params,
                    beverage_id,
                    profile_slot=params.profile_slot,
                )
            )
        except (OSError, ValueError, RuntimeError) as err:
            _LOGGER.debug("recipe params refresh after reset failed: %s", err)
        if (
            self.session.selected_beverage != beverage_id
            or self.session.params is not params
        ):
            return
        if (
            fresh_params is not None
            and fresh_params.source == "profile"
            and fresh_params.beverage_id == params.beverage_id
            and fresh_params.profile_slot == params.profile_slot
        ):
            self.session.params = fresh_params
        else:
            # The library already confirmed descriptor defaults on the
            # republished backing recipe; keep that confirmed state even if
            # the optional public re-read raced the machine.
            effective = {
                pid: params.bounds[pid][1] if pid in params.bounds else value
                for pid, value in params.values.items()
            }
            self.session.params = RecipeParams(
                profile_slot=params.profile_slot,
                beverage_id=params.beverage_id,
                values=effective,
                source="profile",
                bounds=dict(params.bounds),
                bean_slot=params.bean_slot,
            )
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()
