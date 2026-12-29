"""Entity registry housekeeping shared by the platforms."""

from collections.abc import Iterable, Mapping

from homeassistant.helpers import entity_registry as er

from .const import DOMAIN


def remove_entities(hass, domain: str, unique_ids: Iterable[str]) -> None:
    """Drop the registry entries of entities this integration no longer creates.

    Renamed or retired entities would otherwise linger as unavailable rows.
    """
    ent_reg = er.async_get(hass)
    for unique_id in unique_ids:
        entity_id = ent_reg.async_get_entity_id(domain, DOMAIN, unique_id)
        if entity_id is not None:
            ent_reg.async_remove(entity_id)


def migrate_unique_ids(hass, domain: str, renames: Mapping[str, str]) -> None:
    """Move registry entries from old to new unique ids.

    Entity id, name, area and history stay with the entity. Call it before the
    platform adds its entities. If the new unique id is already registered, the
    old entry is a leftover and gets removed.
    """
    ent_reg = er.async_get(hass)
    for old_unique_id, new_unique_id in renames.items():
        entity_id = ent_reg.async_get_entity_id(domain, DOMAIN, old_unique_id)
        if entity_id is None:
            continue
        if ent_reg.async_get_entity_id(domain, DOMAIN, new_unique_id) is not None:
            ent_reg.async_remove(entity_id)
            continue
        ent_reg.async_update_entity(entity_id, new_unique_id=new_unique_id)
