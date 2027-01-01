"""Shared test harness for entity-level tests on real Home Assistant."""

from types import SimpleNamespace

from pytest_homeassistant.common import MockConfigEntry, MockEntityPlatform

from cremalink.ecam.monitor_bits import switch_bits as model_switch_bits
from cremalink.ecam.params import is_bean_beverage
from cremalink.ecam.settings import SETTING_OPTION_MAPS
from cremalink.ecam.statistics import interpret
from cremalink.parsing.monitor.profile import MonitorProfile
from custom_components.cremalink_ha.const import DOMAIN
from custom_components.cremalink_ha.coordinator import CremalinkCoordinator
from custom_components.cremalink_ha.favorites import FavoriteStore
from custom_components.cremalink_ha.recipe_session import RecipeSession


class FakeMonitorData:
    """Stand-in for the MonitorView returned by ``device.get_monitor()``."""

    def __init__(self, **fields):
        self.parsed = fields.get("parsed", {})
        self.raw_b64 = fields.get("raw_b64")
        # Availability attributes the entity layer reads unconditionally.
        self.is_busy = fields.get("is_busy", False)
        for key, value in fields.items():
            setattr(self, key, value)


def make_entry(**overrides) -> MockConfigEntry:
    """A Cremalink config entry carrying the given data/options."""
    return MockConfigEntry(
        domain=DOMAIN,
        entry_id=overrides.get("entry_id", "entry1"),
        title=overrides.get("title", "Soul"),
        data=overrides.get("data", {}),
        options=overrides.get("options", {}),
        unique_id=overrides.get("unique_id"),
    )


def _default_setting_options(key):
    """Like ``Device.setting_options`` for a map without ``setting_levels``."""
    setting = SETTING_OPTION_MAPS[key]
    levels = setting.default_levels
    return {i: v for i, v in setting.options.items() if levels is None or i < levels}


def make_device(**overrides):
    """A duck-typed Device good enough for the entity layer."""
    monitor_bits = overrides.get("monitor_bits", {})
    device = SimpleNamespace(
        statistics_source=overrides.get("statistics_source", "native"),
        statistics_datapoints=overrides.get("statistics_datapoints"),
        monitor_bits=monitor_bits,
        switch_bits=overrides.get(
            "switch_bits", model_switch_bits(monitor_bits.get("switch_names"))
        ),
        capabilities=overrides.get("capabilities", {}),
        monitor_profile=overrides.get(
            "monitor_profile",
            MonitorProfile.from_dict(
                {
                    "enums": {
                        "status": {0: "in_standby", 1: "waking_up", 7: "ready"},
                        "accessory": {0: "none", 2: "latte_crema_hot"},
                    }
                }
            ),
        ),
        current_profile=overrides.get("current_profile", 0),
        refresh_current_profile=overrides.get("refresh_current_profile", lambda: None),
        get_monitor=overrides.get("get_monitor", lambda: FakeMonitorData()),
        get_statistics=overrides.get(
            "get_statistics", lambda: interpret([], source="native", complete=True)
        ),
        get_profiles=overrides.get("get_profiles", list),
        select_profile=overrides.get("select_profile", lambda index: True),
        get_settings=overrides.get("get_settings", lambda **_: {}),
        set_setting=overrides.get("set_setting", lambda key, idx: True),
        setting_options=overrides.get("setting_options", _default_setting_options),
        get_setting_bits=overrides.get("get_setting_bits", lambda *, refresh=True: {}),
        set_setting_bit=overrides.get("set_setting_bit", lambda key, on: True),
        do=overrides.get("do", lambda name: None),
        configure=overrides.get("configure", lambda: None),
        get_commands=overrides.get("get_commands", list),
        command_map=overrides.get("command_map", {}),
        beverage_catalog=overrides.get("beverage_catalog", lambda **_: []),
        recipe_priority_loaded=overrides.get(
            "recipe_priority_loaded", lambda profile_slot=None: True
        ),
        brew_entry=overrides.get("brew_entry", lambda bid: None),
        is_mug_variant=overrides.get("is_mug_variant", lambda bid: False),
        has_recipe=overrides.get("has_recipe", lambda bid: None),
        recipe_params=overrides.get("recipe_params", lambda bid, **_: None),
        brew=overrides.get("brew", lambda *a, **kw: None),
        save_recipe=overrides.get("save_recipe", lambda *a, **kw: True),
        savable_recipe_params=overrides.get(
            "savable_recipe_params",
            lambda bid: () if is_bean_beverage(bid) else (1, 2, 9, 13, 15),
        ),
        publishes_favorites=overrides.get("publishes_favorites", lambda: False),
        favorite_beverages=overrides.get("favorite_beverages", lambda: None),
        reset_recipe=overrides.get("reset_recipe", lambda *a, **kw: True),
        catalog_datapoints=overrides.get("catalog_datapoints", []),
        bean_systems=overrides.get("bean_systems", list),
        select_bean_system=overrides.get("select_bean_system", lambda slot: True),
        keep_registration_alive=overrides.get("keep_registration_alive", lambda: None),
    )
    return device


def make_coordinator(hass, device, monitor=None, **kwargs):
    """Coordinator wired to a fake device, preloaded with monitor data."""
    if monitor is not None:
        device.get_monitor = lambda: monitor
    coordinator = CremalinkCoordinator(hass, device, **kwargs)
    # Execute request_refresh() as an immediate task — the default 10 s
    # debounce timer would linger past test teardown.
    coordinator._debounced_refresh.immediate = True
    coordinator._debounced_refresh.cooldown = 0
    # Tests drive refresh cycles explicitly via `_async_update_data()` —
    # a live interval would fire background refreshes mid-assertion.
    coordinator.update_interval = None
    # Tests model a running coordinator: skip the monitor-only first
    # cycle so single `_async_update_data()` calls exercise steady state.
    coordinator._first_update_done = True
    return coordinator


async def setup_entities(hass, entry, device, platform_module, monitor=None):
    """Run a platform's async_setup_entry and attach entities for real.

    Entities are added through a MockEntityPlatform so `entity.hass`,
    `entity_id` and `async_write_ha_state` work — coordinator-update
    handlers and state writes behave exactly as under a live entry.
    """
    coordinator = make_coordinator(hass, device, monitor=monitor)
    coordinator.data = monitor
    entry.add_to_hass(hass)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "coordinator": coordinator,
        "device": device,
        "embedded_server": None,
        "recipe_session": RecipeSession(device),
        "favorites": FavoriteStore(hass, entry.entry_id),
    }
    entities = []
    await platform_module.async_setup_entry(hass, entry, entities.extend)
    platform = MockEntityPlatform(
        hass,
        domain=platform_module.__name__.rsplit(".", 1)[-1],
        platform_name=DOMAIN,
    )
    await platform.async_add_entities(entities)
    # Platform priming is backgrounded (§14.12); let scheduled tasks land.
    await hass.async_block_till_done()
    return coordinator, entities
