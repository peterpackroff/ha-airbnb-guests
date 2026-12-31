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

from .const import (
    CONF_CLEAR_SCRIPT,
    CONF_PIN_LENGTH,
    CONF_PIN_MODE,
    CONF_SET_SCRIPT,
    PIN_MODE_PHONE,
)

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


def choose_pin(
    settings: dict[str, Any], phone_digits: str | None, taken: set[str], *, random_only: bool
) -> str:
    """The door code for a stay that has no fixed code.

    The phone-digits mode lives in the three lines below, in PIN_MODES (const.py) and in the
    `pin_mode` texts of the translations. Delete those to remove the mode: a stored setting
    of `phone_last4` then simply gives random digits.
    """
    if not random_only and settings.get(CONF_PIN_MODE) == PIN_MODE_PHONE:
        if phone_digits and phone_digits not in taken:
            return str(phone_digits)
    return generate_pin(settings[CONF_PIN_LENGTH], taken)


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


async def _call(
    hass: HomeAssistant,
    domain: str,
    service: str,
    data: dict[str, Any],
    *,
    response: bool = False,
) -> None:
    """Call a lock service as Home Assistant itself (no user) and wait for it.

    `response` must be True for the services Home Assistant registers as "response only":
    without it they refuse the call before they do anything.
    """
    try:
        await hass.services.async_call(
            domain, service, data, blocking=True, return_response=response
        )
    except Exception as err:  # services may raise schema errors as well as HomeAssistantError
        raise LockError(f"{domain}.{service} failed: {err}") from err


def script_service(hass: HomeAssistant, script_entity: str) -> str:
    """The name of the service that runs a script and waits for it.

    Home Assistant registers that service under the script's own key, which stays the same
    when the entity id is changed in the UI. `script.turn_on` is not used: it returns before
    the script has run and hides its errors, so a failed code would look written.
    """
    _, _, object_id = script_entity.partition(".")
    entry = er.async_get(hass).async_get(script_entity)
    key = entry.unique_id if entry and entry.platform == "script" else object_id
    if not hass.services.has_service("script", key):
        raise LockError(f"The script {script_entity} does not exist")
    return key


async def _call_script(hass: HomeAssistant, script_entity: str, variables: dict[str, Any]) -> None:
    await _call(hass, "script", script_service(hass, script_entity), variables)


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
        # matter.set_lock_credential is a response-only service (matter/services.py)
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
            response=True,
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
