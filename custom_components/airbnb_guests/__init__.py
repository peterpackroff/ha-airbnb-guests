"""Airbnb Guests: a group, guest logins and a door code for every booking."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.typing import ConfigType

from . import guard
from .const import DOMAIN, SERVICE_REFRESH
from .invite import InviteView
from .manager import GuestManager

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR, Platform.BUTTON, Platform.LOCK]

type AirbnbGuestsConfigEntry = ConfigEntry[GuestManager]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the services and the guests' invitation page once for the whole integration."""
    hass.http.register_view(InviteView())
    # In place from here on, also if the entry itself fails to set up: guests must never
    # be left with logins and without the guard.
    guard.async_install(hass)

    async def _refresh(_call: ServiceCall) -> None:
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            await entry.runtime_data.async_refresh()

    # Administrators only: a refresh reads the calendar and talks to the locks.
    async_register_admin_service(hass, DOMAIN, SERVICE_REFRESH, _refresh)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: AirbnbGuestsConfigEntry) -> bool:
    guard.async_install(hass)
    manager = GuestManager(hass, entry)
    await manager.async_load()
    entry.runtime_data = manager
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Fires for option changes and for every stay added, edited or removed in the UI.
    entry.async_on_unload(entry.add_update_listener(_changed))
    await manager.async_start()
    return True


async def _changed(hass: HomeAssistant, entry: AirbnbGuestsConfigEntry) -> None:
    entry.runtime_data.async_request_reconcile()


async def async_unload_entry(hass: HomeAssistant, entry: AirbnbGuestsConfigEntry) -> bool:
    """A reload leaves every login and code alone. Disabling the integration removes them:
    nothing would end the guests' access while it is switched off."""
    if unloaded := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        manager = entry.runtime_data
        await manager.async_stop()
        if entry.disabled_by is not None:
            await manager.async_remove_access()
        guard.async_uninstall(hass)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: AirbnbGuestsConfigEntry) -> None:
    """Deleting the integration removes every login, group and door code it made."""
    manager = GuestManager(hass, entry)
    await manager.async_load()
    await manager.async_teardown_all()
