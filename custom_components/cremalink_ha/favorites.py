"""Favourite drinks for machines that keep no favourites list themselves.

The Eletta Explore stores favourites per profile and publishes them; the
PrimaDonna Soul does not. For those machines the list lives in Home
Assistant, per profile, in the machine's own favourites format (beverage
ids in order), so frontends read both kinds the same way.
"""

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN

STORAGE_VERSION = 1

#: As many as a machine with its own list holds.
MAX_FAVORITES = 12


class FavoriteStore:
    """Per-profile favourites of one config entry."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store: Store[dict[str, list[int]]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.favorites.{entry_id}"
        )
        self._data: dict[str, list[int]] = {}

    async def async_load(self) -> None:
        self._data = await self._store.async_load() or {}

    def get(self, profile: int) -> list[int]:
        return list(self._data.get(str(profile), []))

    async def async_set(self, profile: int, beverages: list[int]) -> None:
        self._data[str(profile)] = list(beverages)
        await self._store.async_save(self._data)

    async def async_remove(self) -> None:
        await self._store.async_remove()
