"""A button per stay that issues fresh passwords and a fresh door code."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import AirbnbGuestsConfigEntry
from .entity import StayEntity, setup_stay_entities
from .manager import STATUS_ACTIVE, GuestManager


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AirbnbGuestsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    setup_stay_entities(
        entry,
        entry.runtime_data,
        async_add_entities,
        lambda manager, sid: [ResetCredentialsButton(manager, sid)],
    )


class ResetCredentialsButton(StayEntity, ButtonEntity):
    """New guest passwords and door code. The old ones stop working immediately."""

    _attr_translation_key = "reset_credentials"

    def __init__(self, manager: GuestManager, sid: str) -> None:
        super().__init__(manager, sid, "reset_credentials")

    @property
    def available(self) -> bool:
        return self.manager.summary(self.sid)["status"] == STATUS_ACTIVE

    async def async_press(self) -> None:
        await self.manager.async_reset_credentials(self.sid)
