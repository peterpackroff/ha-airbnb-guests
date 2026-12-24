"""Shared entity code: one device per stay."""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, SUBENTRY_STAY
from .manager import GuestManager


class StayEntity(Entity):
    """Base for entities that belong to one stay."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, manager: GuestManager, sid: str, key: str) -> None:
        self.manager = manager
        self.sid = sid
        self._attr_unique_id = f"{sid}_{key}"
        title = manager.entry.subentries[sid].title
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, sid)},
            name=title,
            manufacturer="Airbnb Guests",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        self.manager.listeners.append(self._refresh)
        self.async_on_remove(self._unlisten)

    @callback
    def _unlisten(self) -> None:
        if self._refresh in self.manager.listeners:
            self.manager.listeners.remove(self._refresh)

    @callback
    def _refresh(self) -> None:
        if self.hass is not None and self.sid in self.manager.stays():
            self.async_write_ha_state()


def setup_stay_entities(
    entry: ConfigEntry,
    manager: GuestManager,
    async_add_entities: AddConfigEntryEntitiesCallback,
    build: Callable[[GuestManager, str], list[StayEntity]],
) -> None:
    """Create entities for every stay now and for each stay that appears later."""
    known: set[str] = set()

    @callback
    def _sync() -> None:
        for sid, sub in entry.subentries.items():
            if sub.subentry_type == SUBENTRY_STAY and sid not in known:
                known.add(sid)
                async_add_entities(build(manager, sid), config_subentry_id=sid)
        known.intersection_update(entry.subentries)

    _sync()
    entry.async_on_unload(
        lambda: manager.listeners.remove(_sync) if _sync in manager.listeners else None
    )
    manager.listeners.append(_sync)
