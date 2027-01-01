"""Entity translations: every entity has an English and a German name/state."""

import json
from pathlib import Path

import cremalink.devices as devices_pkg
import yaml
from cremalink.ecam.monitor_bits import ALARM_BITS, SWITCH_BITS
from cremalink.ecam.statistics import (
    CLOUD_COUNTER_CANDIDATES,
    STAT_LABELS,
    candidate_datapoint,
)
from cremalink.parsing.monitor.profile import MonitorProfile
from custom_components.cremalink_ha import binary_sensor as bs_mod
from custom_components.cremalink_ha import button as button_mod
from custom_components.cremalink_ha import select as select_mod
from custom_components.cremalink_ha import sensor as sensor_mod
from custom_components.cremalink_ha import switch as switch_mod
from custom_components.cremalink_ha.const import (
    CONF_CONNECTION_TYPE,
    CONNECTION_CLOUD,
    TRANSLATED_COMMANDS,
)

from tests.helpers import (
    FakeMonitorData,
    make_device,
    make_entry,
    setup_entities,
)

COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "cremalink_ha"
STRINGS = json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))
EN = json.loads((COMPONENT / "translations" / "en.json").read_text(encoding="utf-8"))
DE = json.loads((COMPONENT / "translations" / "de.json").read_text(encoding="utf-8"))

POWER_COMMANDS = {"wakeup", "standby", "refresh"}


def _map_commands():
    commands = set()
    for path in Path(devices_pkg.__file__).parent.glob("*.json"):
        commands |= set(json.loads(path.read_text(encoding="utf-8"))["command_map"])
    return commands - POWER_COMMANDS


async def _setup(hass, module, *, cloud=False, entry_id="entry1", **dev):
    device = make_device(**dev)
    device.get_commands = lambda: sorted(_map_commands())
    data = {CONF_CONNECTION_TYPE: CONNECTION_CLOUD} if cloud else {}
    _, entities = await setup_entities(
        hass,
        make_entry(entry_id=entry_id, data=data),
        device,
        module,
        FakeMonitorData(status_name="ready"),
    )
    return entities


async def _device_configurations(hass):
    """One entity list per device configuration the integration can create.

    Each configuration gets its own config entry — unique_ids embed the
    entry_id, and reusing one would trip the registry's duplicate-ID
    handling.
    """
    all_cloud_datapoints = [
        candidate_datapoint(name)
        for names in CLOUD_COUNTER_CANDIDATES.values()
        for name in names
    ]
    drink_phase_profile = MonitorProfile.from_dict(
        {
            "drink_phases": {
                "7": {
                    "4": "grinding",
                    "6": "preparing",
                    "11": "dispensing",
                    "13": "finished",
                }
            }
        }
    )
    return [
        await _setup(
            hass,
            sensor_mod,
            entry_id="native_sensor",
            monitor_profile=drink_phase_profile,
        ),
        await _setup(
            hass,
            sensor_mod,
            cloud=True,
            statistics_source="cloud_counters",
            statistics_datapoints=all_cloud_datapoints,
            entry_id="cloud_sensor",
        ),
        await _setup(
            hass,
            bs_mod,
            entry_id="bs",
            monitor_bits={
                "switch_names": {
                    "9": "milk_carafe_hot_clean",
                    "11": "milk_carafe_cold_present",
                    "15": "milk_carafe_cold_clean",
                }
            },
        ),
        await _setup(hass, select_mod, entry_id="sel"),
        await _setup(hass, button_mod, entry_id="btn"),
        await _setup(hass, switch_mod, entry_id="sw"),
    ]


def _entity_section(translations):
    return translations["entity"]


def _domain(entity):
    """The entity domain — the platform module's basename."""
    return type(entity).__module__.rsplit(".", 1)[-1]


class TestCoverage:
    def test_strings_and_english_translation_are_identical(self):
        assert STRINGS == EN

    def test_service_fields_are_translated_to_english_and_german(self):
        services = yaml.safe_load((COMPONENT / "services.yaml").read_text())
        for service, definition in services.items():
            fields = definition.get("fields", {})
            for translations in (EN, DE):
                translated = translations["services"][service]
                assert translated.get("name")
                assert translated.get("description")
                assert set(translated.get("fields", {})) == set(fields), service
                for field, entry in translated["fields"].items():
                    assert entry.get("name"), f"{service}.{field}"
                    assert entry.get("description"), f"{service}.{field}"

    async def test_every_entity_is_translated_to_english_and_german(self, hass):
        checked = 0
        for entities in await _device_configurations(hass):
            for entity in entities:
                key = entity.translation_key
                assert entity.has_entity_name, entity.unique_id
                assert key, f"{entity.unique_id} has no translation key"
                domain = _domain(entity)
                for name, translations in (("en", EN), ("de", DE)):
                    entry = _entity_section(translations)[domain].get(key)
                    assert entry and entry.get("name"), f"{name}:{domain}.{key}"
                checked += 1
        assert checked > 100  # all platforms, statistics and bit sensors included

    def test_german_mirrors_the_english_structure(self):
        en, de = _entity_section(EN), _entity_section(DE)
        assert de.keys() == en.keys()
        for domain, keys in en.items():
            assert de[domain].keys() == keys.keys(), domain
            for key, entry in keys.items():
                assert de[domain][key].keys() == entry.keys(), f"{domain}.{key}"
                assert (
                    de[domain][key].get("state", {}).keys()
                    == entry.get("state", {}).keys()
                ), f"{domain}.{key} states"

    async def test_names_are_unique_within_one_device(self, hass):
        for translations in (EN, DE):
            section = _entity_section(translations)
            for entities in await _device_configurations(hass):
                names = [
                    section[_domain(e)][e.translation_key]["name"] for e in entities
                ]
                assert len(names) == len(set(names)), sorted(names)

    def test_german_is_really_german(self):
        de = _entity_section(DE)
        assert de["switch"]["power"]["name"] == "Ein/Aus"
        assert de["select"]["profile"]["name"] == "Profil"
        assert de["select"]["setting_water_hardness"]["name"] == "Wasserhärte"
        assert de["sensor"]["cremalink_status_name"]["state"]["ready"] == "Bereit"
        assert de["button"]["cmd_stop"]["name"] == "Stopp Zubereitung"
        assert de["binary_sensor"]["is_watertank_empty"]["name"] == "Wassertank leer"

    def test_german_controls_sort_power_then_stop_then_the_recipes(self):
        # Home Assistant lists a device's controls alphabetically by entity
        # name (Intl.Collator, no sort key exists), so the German names are
        # chosen to put power and stop above every recipe.
        de = _entity_section(DE)
        power = de["switch"]["power"]["name"]
        stop = de["button"]["cmd_stop"]["name"]
        recipes = [
            entry["name"]
            for key, entry in de["button"].items()
            if key.startswith("cmd_") and key != "cmd_stop"
        ]
        assert len(recipes) == len(TRANSLATED_COMMANDS) - 1
        assert power.casefold() < stop.casefold() < min(r.casefold() for r in recipes)
        assert min(recipes, key=str.casefold).startswith("Zubereiten: ")


class TestEnglishNamesAreUnchanged:
    """Switching to translations must not rename anything for English users."""

    def test_statistics_names_follow_the_label(self):
        sensors = _entity_section(EN)["sensor"]
        for label, _unit in STAT_LABELS.values():
            assert sensors[f"stat_{label}"]["name"] == label.replace("_", " ").title()
        # Used-up levels are shown as what is left.
        left = {
            "descale_percentage": ("stat_descale_remaining", "Until descaling"),
            "filter_percentage": ("stat_filter_remaining", "Water filter left"),
        }
        for logical in CLOUD_COUNTER_CANDIDATES:
            key, name = left.get(
                logical, (f"stat_{logical}", logical.replace("_", " ").title())
            )
            assert sensors[key]["name"] == name

    def test_bit_sensor_names_follow_the_library_labels(self):
        names = _entity_section(EN)["binary_sensor"]
        shared = {b.key for b in SWITCH_BITS.values()} & {
            b.key for b in ALARM_BITS.values()
        }
        for source, bits in (("switch", SWITCH_BITS), ("alarm", ALARM_BITS)):
            for bit in bits.values():
                expected = f"{bit.label} ({source})" if bit.key in shared else bit.label
                assert names[f"{source}_{bit.key}"]["name"] == expected

    def test_brew_button_names(self):
        buttons = _entity_section(EN)["button"]
        for command in TRANSLATED_COMMANDS - {"stop"}:
            expected = f"Brew {command.replace('_', ' ').title()}"
            assert buttons[f"cmd_{command}"]["name"] == expected
        assert buttons["cmd_stop"]["name"] == "Stop brewing"


class TestStatusStates:
    def test_every_status_of_every_packaged_map_is_translated(self):
        statuses = set()
        for path in Path(devices_pkg.__file__).parent.glob("*.json"):
            profile = json.loads(path.read_text(encoding="utf-8")).get(
                "monitor_profile", {}
            )
            statuses |= set(profile.get("enums", {}).get("status", {}).values())
        assert statuses
        for table in (STRINGS, EN, DE):
            states = _entity_section(table)["sensor"]["cremalink_status_name"]["state"]
            assert statuses <= set(states), sorted(statuses - set(states))


class TestCommands:
    def test_every_command_of_every_packaged_map_is_translated(self):
        missing = _map_commands() - TRANSLATED_COMMANDS
        assert not missing, f"commands without translation: {sorted(missing)}"
        for command in TRANSLATED_COMMANDS:
            assert f"cmd_{command}" in _entity_section(EN)["button"]
            assert f"cmd_{command}" in _entity_section(DE)["button"]

    async def test_command_of_a_custom_map_keeps_a_generated_name(self, hass):
        device = make_device()
        device.get_commands = lambda: ["custom_drink"]
        _, entities = await setup_entities(
            hass,
            make_entry(),
            device,
            button_mod,
            FakeMonitorData(status_name="ready"),
        )
        (button,) = [e for e in entities if e.unique_id == "entry1_cmd_custom_drink"]
        assert button.translation_key is None
        assert button._attr_name == "Brew Custom Drink"


class TestStatisticsStateClass:
    async def test_state_readings_are_not_counters(self, hass):
        entities = (await _device_configurations(hass))[1]  # cloud counters
        by_key = {e.translation_key: e for e in entities}
        assert by_key["stat_descale_status"].state_class is None
        assert by_key["stat_water_hardness"].state_class is None
        assert by_key["stat_espresso"].state_class == "total_increasing"
        assert by_key["stat_descales"].state_class == "total_increasing"

    async def test_maintenance_levels_are_percent_measurements(self, hass):
        entities = (await _device_configurations(hass))[1]  # cloud counters
        by_key = {e.translation_key: e for e in entities}
        for key in (
            "stat_grounds_container_percentage",
            "stat_descale_remaining",
            "stat_filter_remaining",
        ):
            assert by_key[key].state_class == "measurement"
            assert by_key[key].native_unit_of_measurement == "%"
        assert by_key["stat_aborted_beverages"].state_class == "total_increasing"
        assert by_key["stat_aborted_beverages"].native_unit_of_measurement is None
