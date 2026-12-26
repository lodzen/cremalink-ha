"""The Cremalink Home Assistant integration."""

import asyncio
import logging
import time
from functools import partial
from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import translation
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.typing import ConfigType

from cremalink import (
    Client,
    EmbeddedLocalServer,
    create_local_device,
    device_map,
    log_event,
)

from .const import (
    CONF_ADDON_URL,
    CONF_ADVERTISED_IP,
    CONF_CONNECTION_MODE,
    CONF_CONNECTION_TYPE,
    CONF_DEVICE_IP,
    CONF_DEVICE_MAP,
    CONF_DSN,
    CONF_LAN_KEY,
    CONF_TOKEN_FILE,
    CONNECTION_CLOUD,
    CONNECTION_LOCAL,
    CONNECTION_MODE_EMBEDDED,
    CUSTOM_MAP_DIR,
    DEFAULT_MONITOR_POLL_INTERVAL,
    DEFAULT_NUDGER_POLL_INTERVAL,
    DEVICE_NAME,
    DOMAIN,
    REPAIR_RECONFIGURE_REQUIRED,
    catalog_ready_signal,
)
from .coordinator import CremalinkCoordinator
from .favorites import FavoriteStore
from .recipe_session import RecipeSession
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.SWITCH,
    Platform.BUTTON,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.SELECT,
    Platform.NUMBER,
]

#: Belt-and-suspenders bound on top of embedded.py's own site shutdown_timeout --
#: a stuck teardown must never block a reload/unload/removal indefinitely
#: (research.md #7, tasks.md Phase 9).
EMBEDDED_SERVER_STOP_TIMEOUT = 10.0


def _is_docker_container() -> bool:
    """Return whether the integration appears to run in a Docker container."""
    return Path("/.dockerenv").is_file()


async def _async_bounded_stop(embedded_server: EmbeddedLocalServer, dsn: str) -> None:
    """Stop the embedded server, never blocking the caller past the bound."""
    try:
        async with asyncio.timeout(EMBEDDED_SERVER_STOP_TIMEOUT):
            await embedded_server.stop()
    except TimeoutError:
        embedded_server.log(
            "embedded_server_stop_timeout",
            {"dsn": dsn, "timeout_seconds": EMBEDDED_SERVER_STOP_TIMEOUT},
            level=logging.WARNING,
        )


def _needs_reconfigure(entry: ConfigEntry) -> bool:
    """True for local-mode entries set up before the embedded server existed.

    Such entries were created against the (now deprecated) Supervisor
    add-on and carry ``CONF_ADDON_URL`` but no embedded-mode marker; their
    stored data must not be silently reused (spec: 002-embedded-local-server,
    FR-004 — explicit, user-confirmed reconfiguration only).
    """
    return (
        CONF_ADDON_URL in entry.data
        and entry.data.get(CONF_CONNECTION_MODE) != CONNECTION_MODE_EMBEDDED
    )


def _async_create_reconfigure_issue(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Flag a legacy local-mode entry as needing reconfiguration (FR-004)."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"reconfigure_{entry.entry_id}",
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=REPAIR_RECONFIGURE_REQUIRED,
        translation_placeholders={
            "device_name": entry.data.get(DEVICE_NAME) or entry.data.get(CONF_DSN, ""),
            "dsn": entry.data.get(CONF_DSN, ""),
        },
    )


async def _async_clear_legacy_entity_names(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Drop stored custom names that only freeze the old English default.

    Early versions named entities "<title> <English name>", and renaming the
    device in the UI stored "<device name> <English name>" as every entity's
    custom name. A stored name always beats the entity translation, so those
    entities would stay English forever. Only names that are exactly
    "<a device name> <default name>" (or the bare default) are cleared; a
    genuine customisation never matches and stays.
    """
    ent_reg = er.async_get(hass)
    stored = [
        reg
        for reg in er.async_entries_for_config_entry(ent_reg, entry.entry_id)
        if reg.name
    ]
    if not stored:
        return
    dev_reg = dr.async_get(hass)
    english = await translation.async_get_translations(hass, "en", "entity", {DOMAIN})
    for reg in stored:
        device = dev_reg.async_get(reg.device_id) if reg.device_id else None
        prefixes = {
            entry.title,
            entry.data.get(DEVICE_NAME),
            getattr(device, "name", None),
            getattr(device, "name_by_user", None),
        }
        key = f"component.{DOMAIN}.entity.{reg.domain}.{reg.translation_key}.name"
        defaults = {name for name in (reg.original_name, english.get(key)) if name}
        legacy = defaults | {
            f"{prefix} {name}" for prefix in prefixes if prefix for name in defaults
        }
        if reg.name in legacy:
            ent_reg.async_update_entity(reg.entity_id, name=None)
            _LOGGER.info(
                "Cleared the stored name %r of %s so its translated name applies",
                reg.name,
                reg.entity_id,
            )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the integration's domain-level actions."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Cremalink from a config entry.

    Args:
        hass: The Home Assistant instance.
        entry: The config entry.

    Returns:
        True if the setup was successful, False otherwise.
    """
    connection_type = entry.data.get(CONF_CONNECTION_TYPE, CONNECTION_LOCAL)

    dsn = entry.data[CONF_DSN]

    map_selection = entry.data[CONF_DEVICE_MAP]

    try:
        # Resolve the device map path
        if map_selection.startswith("custom:"):
            filename = map_selection.split(":", 1)[1]
            map_path = hass.config.path(CUSTOM_MAP_DIR, filename)
        else:
            map_path = await hass.async_add_executor_job(device_map, map_selection)

    except (OSError, ValueError, RuntimeError) as e:
        log_event(
            _LOGGER,
            "device_map_resolve_failed",
            {"device_map": map_selection, "error_type": type(e).__name__},
            level=logging.ERROR,
        )
        return False

    embedded_server: EmbeddedLocalServer | None = None
    try:
        if connection_type == CONNECTION_LOCAL:
            if _needs_reconfigure(entry):
                _async_create_reconfigure_issue(hass, entry)
                raise ConfigEntryNotReady(
                    f"{entry.title or dsn} was set up with the Cremalink Server "
                    "add-on, which is no longer used. Reconfigure this device "
                    "(see Settings > Repairs) to switch to the built-in local "
                    "server."
                )

            lan_key = entry.data[CONF_LAN_KEY]
            device_ip = entry.data[CONF_DEVICE_IP]
            advertised_ip = entry.options.get(
                CONF_ADVERTISED_IP, entry.data.get(CONF_ADVERTISED_IP)
            )
            if isinstance(advertised_ip, str):
                advertised_ip = advertised_ip.strip() or None

            embedded_server = EmbeddedLocalServer(
                dsn=dsn,
                device_ip=device_ip,
                lan_key=lan_key,
                device_map_path=str(map_path),
                advertised_ip=advertised_ip,
                monitor_poll_interval=DEFAULT_MONITOR_POLL_INTERVAL,
                nudger_poll_interval=DEFAULT_NUDGER_POLL_INTERVAL,
                # Cloud-side session recovery: when local_reg keeps failing
                # (machine's LAN module down), the server announces
                # device_connected via the Ayla cloud channel — the same
                # write the app uses (research.md R17). No token → skipped.
                cloud_token_path=entry.options.get(CONF_TOKEN_FILE)
                or entry.data.get(CONF_TOKEN_FILE),
                event_logger=_LOGGER,
            )
            await embedded_server.start()
            if advertised_ip is None and _is_docker_container():
                embedded_server.log(
                    "advertised_ip_auto_detected_in_docker",
                    {
                        "advertised_ip": embedded_server.advertised_ip,
                        "bridge_networking_may_be_unreachable": True,
                    },
                    level=logging.WARNING,
                )

            # Create the local device instance, pointed at our own
            # in-process server instead of an external add-on/CLI process.
            # bound_port is set by start() above — a None port means the
            # server never bound, which start() would have raised on.
            assert embedded_server.bound_port is not None
            device = await hass.async_add_executor_job(
                partial(
                    create_local_device,
                    dsn=dsn,
                    server_host="127.0.0.1",
                    server_port=embedded_server.bound_port,
                    device_ip=device_ip,
                    lan_key=lan_key,
                    device_map_path=str(map_path),
                    event_logger=embedded_server.event_logger,
                )
            )
        elif connection_type == CONNECTION_CLOUD:
            token_file = entry.data[CONF_TOKEN_FILE]

            def _create_cloud_device():
                client = Client(token_file, logger=_LOGGER)
                return client.get_device(dsn, device_map_path=str(map_path))

            device = await hass.async_add_executor_job(_create_cloud_device)

            if device is None:
                raise ConfigEntryNotReady(f"Could not find cloud device with DSN {dsn}")

        else:
            log_event(
                _LOGGER,
                "unknown_connection_type",
                {"connection_type": connection_type},
                level=logging.ERROR,
            )
            return False
        # Configure the device
        await hass.async_add_executor_job(device.configure)

    except ConfigEntryNotReady:
        raise
    except Exception as e:
        if embedded_server is not None:
            await _async_bounded_stop(embedded_server, dsn)
        raise ConfigEntryNotReady(f"Could not connect to Cremalink device: {e}") from e

    coordinator = CremalinkCoordinator(
        hass,
        device,
        embedded_server=embedded_server,
        monitor_poll_interval=(
            DEFAULT_MONITOR_POLL_INTERVAL if embedded_server is not None else None
        ),
    )

    # Cancels a running slow-lane round when the entry unloads or reloads.
    entry.async_on_unload(coordinator.async_shutdown)

    if embedded_server is not None:
        entry.async_on_unload(partial(_async_bounded_stop, embedded_server, dsn))

    favorites = FavoriteStore(hass, entry.entry_id)
    await favorites.async_load()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "coordinator": coordinator,
        "device": device,
        "embedded_server": embedded_server,
        "recipe_session": RecipeSession(device),
        "favorites": favorites,
    }
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    await _async_clear_legacy_entity_names(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # First refresh runs in the background: on a cold property store the
    # monitor/settings/statistics GET sweep drains at one command per
    # ~1.3 s machine poll (protocol.md §14.12), so awaiting it here would
    # block Home Assistant startup by tens of seconds. Entities read as
    # unavailable until the monitor lands — their `available` properties
    # already model that — and the coordinator's own interval keeps
    # retrying, so a machine that is offline at boot self-heals without
    # a config-entry retry cycle.
    entry.async_create_background_task(
        hass, coordinator.async_refresh(), f"{DOMAIN}_{entry.entry_id}_first_refresh"
    )
    if connection_type == CONNECTION_LOCAL:
        entry.async_create_background_task(
            hass,
            _async_preload_catalog(hass, entry, device, dsn),
            f"{DOMAIN}_{entry.entry_id}_cloud_catalog",
        )
    elif connection_type == CONNECTION_CLOUD:
        entry.async_create_background_task(
            hass,
            _async_apply_firmware_info(hass, entry, device),
            f"{DOMAIN}_{entry.entry_id}_device_firmware",
        )
    return True


def _set_device_sw_version(hass: HomeAssistant, entry: ConfigEntry, sw_version) -> None:
    """Put the machine firmware on the device registry entry."""
    if not sw_version:
        return
    dev_reg = dr.async_get(hass)
    try:
        device_entry = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, entry.entry_id)},
        )
    except HomeAssistantError:
        # Entry unloaded between the fetch and the registry write.
        return
    if device_entry.sw_version != sw_version:
        dev_reg.async_update_device(device_entry.id, sw_version=sw_version)


async def _async_apply_firmware_info(
    hass: HomeAssistant, entry: ConfigEntry, device
) -> None:
    """Set ``sw_version`` from ``firmware_info`` — the no-cloud path.

    On LAN the Soul republishes ``software_version`` on request (one
    queued GET, protocol.md §14.7, captures/lan_software_version.json);
    on cloud devices it is a plain property-store read. Runs as a
    background task so the setup path never waits on it.
    """
    try:
        info = await hass.async_add_executor_job(device.firmware_info)
    except Exception as err:  # noqa: BLE001 — cosmetic field, never fatal
        _LOGGER.debug("firmware_info failed for %s: %r", entry.entry_id, err)
        return
    _set_device_sw_version(hass, entry, info.get("machine"))


async def _async_preload_catalog(
    hass: HomeAssistant, entry: ConfigEntry, device, dsn: str
) -> None:
    """Seed the recipe catalogue from ONE cloud request (the app's store sync).

    Coffee Link fills its property store with a single cloud
    ``properties.json`` fetch and never queries recipes per machine
    (research.md R11). Over LAN every named GET costs a ~1.3 s slot on
    the machine's one-payload-per-poll lane (protocol.md §14.12), so the
    cloud snapshot supplies the factory descriptors and menu orders for
    free. The same payload also carries ``software_version`` — the
    machine firmware the device registry shows — so it is picked up here
    without a machine request; ``firmware_info`` (LAN republish) is the
    fallback when there is no token or the cloud fetch fails.
    """
    token_file = entry.options.get(CONF_TOKEN_FILE) or entry.data.get(CONF_TOKEN_FILE)
    sw_version: str | None = None
    if not token_file:
        _LOGGER.debug(
            "Cloud catalogue preload skipped: no cloud token stored for %s", dsn
        )
    else:

        def _fetch_and_seed() -> tuple[int, int, str | None]:
            client = Client(token_file, logger=_LOGGER)
            properties = client.fetch_properties(dsn)
            seeded = device.seed_catalog_from_properties(properties)
            sw = properties.get("software_version")
            return len(properties), seeded, sw

        try:
            started = time.monotonic()
            fetched, seeded, sw_version = await hass.async_add_executor_job(
                _fetch_and_seed
            )
        except Exception as err:  # noqa: BLE001 - falls back to LAN reads
            _LOGGER.info(
                "Cloud catalogue unavailable (%s); using lazy LAN reads",
                type(err).__name__,
            )
            _LOGGER.debug("Cloud catalogue preload failed for %s: %r", dsn, err)
        else:
            _LOGGER.debug(
                "Cloud catalogue seeded %d recipe descriptors from %d cloud "
                "properties in %.1f s (descriptors + menu orders now cached; "
                "recipe values stay live reads)",
                seeded,
                fetched,
                time.monotonic() - started,
            )
            if seeded:
                async_dispatcher_send(hass, catalog_ready_signal(entry.entry_id))
                _LOGGER.debug("Cloud catalogue ready signal dispatched")
            else:
                _LOGGER.debug(
                    "Cloud catalogue seed produced 0 descriptors — lazy LAN reads "
                    "remain the fallback"
                )
    if sw_version is None and callable(getattr(device, "firmware_info", None)):
        await _async_apply_firmware_info(hass, entry, device)
    elif sw_version is not None:
        _set_device_sw_version(hass, entry, " ".join(str(sw_version).split()))


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the config entry after its local options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete what the integration stored for a removed machine."""
    await FavoriteStore(hass, entry.entry_id).async_remove()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry.

    Args:
        hass: The Home Assistant instance.
        entry: The config entry.

    Returns:
        True if unload was successful.
    """
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DOMAIN].pop(entry.entry_id)
    return unload_ok
