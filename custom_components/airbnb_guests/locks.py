"""Door-lock PIN codes that exist only while a stay is active.

A code is written to a numbered user-code slot when the stay's access window opens and wiped
when it closes. Home Assistant has no common lock API for this, so each lock integration is
driven through its own services; anything else can be handled with two scripts you provide.
"""

from __future__ import annotations

import logging
import secrets
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .const import CONF_CLEAR_SCRIPT, CONF_SET_SCRIPT

_LOGGER = logging.getLogger(__name__)

NATIVE_PLATFORMS = ("zwave_js", "zha", "matter")


class LockError(HomeAssistantError):
    """A code could not be written to or removed from a lock."""


def generate_pin(length: int, taken: set[str]) -> str:
    """A random numeric PIN that no other active stay uses."""
    length = max(4, min(10, int(length)))
    while True:
        pin = "".join(secrets.choice("0123456789") for _ in range(length))
        if pin not in taken and len(set(pin)) > 1:
            return pin


def lock_platform(hass: HomeAssistant, lock_entity: str) -> str | None:
    """The integration a lock entity belongs to."""
    entry = er.async_get(hass).async_get(lock_entity)
    return entry.platform if entry else None


def describe_backend(hass: HomeAssistant, lock_entity: str, settings: dict[str, Any]) -> str:
    """Which method will be used for this lock: a platform name, 'script' or 'unsupported'."""
    platform = lock_platform(hass, lock_entity)
    if platform in NATIVE_PLATFORMS:
        return platform  # type: ignore[return-value]
    if settings.get(CONF_SET_SCRIPT) and settings.get(CONF_CLEAR_SCRIPT):
        return "script"
    return "unsupported"


async def _call(hass: HomeAssistant, domain: str, service: str, data: dict[str, Any]) -> None:
    try:
        await hass.services.async_call(domain, service, data, blocking=True)
    except Exception as err:  # services may raise schema errors as well as HomeAssistantError
        raise LockError(f"{domain}.{service} failed: {err}") from err


async def _call_script(hass: HomeAssistant, script_entity: str, variables: dict[str, Any]) -> None:
    _, _, object_id = script_entity.partition(".")
    await _call(hass, "script", object_id, variables)


async def async_set_code(
    hass: HomeAssistant,
    settings: dict[str, Any],
    lock_entity: str,
    slot: int,
    code: str,
    name: str,
) -> None:
    """Write a PIN to a lock."""
    backend = describe_backend(hass, lock_entity, settings)
    if backend == "zwave_js":
        await _call(
            hass,
            "zwave_js",
            "set_lock_usercode",
            {"entity_id": lock_entity, "code_slot": slot, "usercode": code},
        )
    elif backend == "zha":
        await _call(
            hass,
            "zha",
            "set_lock_user_code",
            {"entity_id": lock_entity, "code_slot": slot, "user_code": code},
        )
    elif backend == "matter":
        try:
            await _call(
                hass,
                "matter",
                "set_lock_user",
                {"entity_id": lock_entity, "user_index": slot, "user_name": name[:10]},
            )
        except LockError as err:  # the user may already exist on the lock
            _LOGGER.debug("Matter set_lock_user for %s: %s", lock_entity, err)
        await _call(
            hass,
            "matter",
            "set_lock_credential",
            {
                "entity_id": lock_entity,
                "credential_type": "pin",
                "credential_data": code,
                "credential_index": slot,
                "user_index": slot,
            },
        )
    elif backend == "script":
        await _call_script(
            hass,
            settings[CONF_SET_SCRIPT],
            {"lock_entity": lock_entity, "slot": slot, "code": code, "name": name},
        )
    else:
        raise LockError(
            f"{lock_entity} is not a Z-Wave JS, ZHA or Matter lock and no scripts are configured"
        )


async def async_clear_code(
    hass: HomeAssistant, settings: dict[str, Any], lock_entity: str, slot: int
) -> None:
    """Remove the PIN from a lock."""
    backend = describe_backend(hass, lock_entity, settings)
    if backend == "zwave_js":
        await _call(
            hass,
            "zwave_js",
            "clear_lock_usercode",
            {"entity_id": lock_entity, "code_slot": slot},
        )
    elif backend == "zha":
        await _call(
            hass,
            "zha",
            "clear_lock_user_code",
            {"entity_id": lock_entity, "code_slot": slot},
        )
    elif backend == "matter":
        await _call(
            hass,
            "matter",
            "clear_lock_credential",
            {"entity_id": lock_entity, "credential_type": "pin", "credential_index": slot},
        )
        try:
            await _call(
                hass, "matter", "clear_lock_user", {"entity_id": lock_entity, "user_index": slot}
            )
        except LockError as err:
            _LOGGER.debug("Matter clear_lock_user for %s: %s", lock_entity, err)
    elif backend == "script":
        await _call_script(
            hass,
            settings[CONF_CLEAR_SCRIPT],
            {"lock_entity": lock_entity, "slot": slot},
        )
    else:
        raise LockError(f"{lock_entity} cannot be cleared: no supported method")
