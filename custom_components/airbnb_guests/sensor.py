"""One status sensor per stay."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import AirbnbGuestsConfigEntry
from .entity import StayEntity, setup_stay_entities
from .manager import STATUS_ACTIVE, STATUS_UPCOMING, GuestManager


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AirbnbGuestsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    setup_stay_entities(
        entry,
        entry.runtime_data,
        async_add_entities,
        lambda manager, sid: [StayStatusSensor(manager, sid)],
    )


class StayStatusSensor(StayEntity, SensorEntity):
    """Whether the guests of a stay currently have access."""

    _attr_translation_key = "stay_status"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [STATUS_UPCOMING, STATUS_ACTIVE]
    # Login names and the group name can hold a guest's name: shown live, never kept in
    # the history database.
    _unrecorded_attributes = frozenset({"group", "guest_logins", "invited_logins"})

    def __init__(self, manager: GuestManager, sid: str) -> None:
        super().__init__(manager, sid, "status")

    @property
    def native_value(self) -> str:
        return self.manager.summary(self.sid)["status"]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        # Passwords and door codes are deliberately never exposed as attributes: states
        # are written to the recorder database.
        info = self.manager.summary(self.sid)
        return {
            "access_begins": info["begins"],
            "access_ends": info["ends"],
            "group": info["group"],
            "guest_logins": info["guests"],
            "invited_logins": info["invited"],
            "invitation_mailed": info["invite_mailed"],
            "lock_slot": info["lock_slot"],
            "locks": info["locks"],
        }
