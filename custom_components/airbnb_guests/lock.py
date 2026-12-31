"""A guest door for every lock: guests can lock and unlock it, and nothing else.

Whoever may control a lock entity in Home Assistant may also call that lock's own services,
and for several lock integrations those include writing and deleting door codes. A guest who
was given the real lock could therefore put a code of their own on the door, or delete the
owner's. So a guest never gets the real lock. They get this stand-in, which shows the lock's
state and passes on lock, unlock and open. The lock's own services do not work on it.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.lock import LockEntity, LockEntityFeature, LockState
from homeassistant.const import ATTR_CODE, ATTR_ENTITY_ID, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Context, Event, HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event

from . import AirbnbGuestsConfigEntry, access


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AirbnbGuestsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Keep one guest door for every real lock that the settings or a stay hand to guests."""
    manager = entry.runtime_data
    known: set[str] = set()

    @callback
    def _sync() -> None:
        wanted = manager.guest_locks()
        new = sorted(wanted - known)
        for lock_entity in new:
            access.async_guest_door(hass, entry, lock_entity)
        if new:
            known.update(new)
            async_add_entities(GuestDoor(hass, lock_entity) for lock_entity in new)
        registry = er.async_get(hass)
        for item in er.async_entries_for_config_entry(registry, entry.entry_id):
            lock_entity = access.door_lock(item)
            if lock_entity is not None and lock_entity not in wanted:
                known.discard(lock_entity)
                registry.async_remove(item.entity_id)

    _sync()
    entry.async_on_unload(
        lambda: manager.listeners.remove(_sync) if _sync in manager.listeners else None
    )
    manager.listeners.append(_sync)


class GuestDoor(LockEntity):
    """Shows one real lock and passes on lock, unlock and open."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "guest_door"

    def __init__(self, hass: HomeAssistant, lock_entity: str) -> None:
        self.lock_entity = lock_entity
        self._attr_unique_id = access.door_unique_id(lock_entity)
        state = hass.states.get(lock_entity)
        entry = er.async_get(hass).async_get(lock_entity)
        name = (
            (state.name if state else None)
            or (entry and (entry.name or entry.original_name))
            or lock_entity.partition(".")[2].replace("_", " ")
        )
        self._attr_translation_placeholders = {"lock": str(name)}

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_track_state_change_event(self.hass, [self.lock_entity], self._changed)
        )

    @callback
    def _changed(self, _event: Event) -> None:
        self.async_write_ha_state()

    @property
    def _real(self) -> State | None:
        return self.hass.states.get(self.lock_entity)

    def _is(self, state: LockState) -> bool:
        real = self._real
        return real is not None and real.state == state

    @property
    def available(self) -> bool:
        real = self._real
        return real is not None and real.state != STATE_UNAVAILABLE

    @property
    def is_locked(self) -> bool | None:
        real = self._real
        if real is None or real.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        return real.state == LockState.LOCKED

    @property
    def is_locking(self) -> bool:
        return self._is(LockState.LOCKING)

    @property
    def is_unlocking(self) -> bool:
        return self._is(LockState.UNLOCKING)

    @property
    def is_jammed(self) -> bool:
        return self._is(LockState.JAMMED)

    @property
    def is_open(self) -> bool:
        return self._is(LockState.OPEN)

    @property
    def is_opening(self) -> bool:
        return self._is(LockState.OPENING)

    @property
    def code_format(self) -> str | None:
        real = self._real
        return real.attributes.get("code_format") if real else None

    @property
    def supported_features(self) -> LockEntityFeature:
        real = self._real
        features = int(real.attributes.get("supported_features") or 0) if real else 0
        return LockEntityFeature(features & LockEntityFeature.OPEN)

    async def _pass_on(self, service: str, kwargs: dict[str, Any]) -> None:
        """Call the real lock as Home Assistant itself: the guest has no right to it."""
        data = {ATTR_ENTITY_ID: self.lock_entity}
        if kwargs.get(ATTR_CODE):
            data[ATTR_CODE] = kwargs[ATTR_CODE]
        parent = self._context.id if self._context else None
        await self.hass.services.async_call(
            "lock", service, data, blocking=True, context=Context(parent_id=parent)
        )

    async def async_lock(self, **kwargs: Any) -> None:
        await self._pass_on("lock", kwargs)

    async def async_unlock(self, **kwargs: Any) -> None:
        await self._pass_on("unlock", kwargs)

    async def async_open(self, **kwargs: Any) -> None:
        await self._pass_on("open", kwargs)
