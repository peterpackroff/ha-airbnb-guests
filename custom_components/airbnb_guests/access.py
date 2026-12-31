"""Home Assistant users, permission groups and per-user frontend settings.

Home Assistant has no public API for custom permission groups. The auth store, however, loads
and saves groups that carry their own policy (this is what ``.storage/auth`` supports), so a
stay group is a real group with a real entity policy: users in it can only read and control
the entities listed in its policy. The private ``hass.auth._store`` is touched in exactly
two places below, behind a guard that fails loudly if Home Assistant changes it.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Iterable
from typing import Any

from homeassistant.auth import models as auth_models
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.auth.providers.homeassistant import async_get_provider
from homeassistant.components.frontend import DATA_PANELS
from homeassistant.components.frontend.storage import async_user_store
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

_DOOR_PREFIX = "door_"

# No look-alike characters (0/O, 1/l/I) so a password can be read out over the phone.
_PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyzACDEFGHJKLMNPQRTUVWXYZ2346789"
PASSWORD_LENGTH = 12


class AccessError(HomeAssistantError):
    """Raised when users or groups cannot be managed."""


def generate_password() -> str:
    """Return a random, readable password."""
    return "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(PASSWORD_LENGTH))


# --- groups -----------------------------------------------------------------------------------


def _auth_store(hass: HomeAssistant) -> Any:
    store = getattr(hass.auth, "_store", None)
    if (
        store is None
        or not isinstance(getattr(store, "_groups", None), dict)
        or not isinstance(getattr(store, "_users", None), dict)
        or not hasattr(store, "_async_schedule_save")
    ):
        raise AccessError("This Home Assistant version does not allow custom permission groups")
    return store


def build_policy(entity_ids: Iterable[str]) -> dict[str, Any]:
    """A policy that allows reading and controlling exactly these entities, nothing else."""
    return {
        "entities": {
            "entity_ids": {
                entity_id: {"read": True, "control": True} for entity_id in sorted(set(entity_ids))
            }
        }
    }


def entities_in_areas(hass: HomeAssistant, area_ids: Iterable[str]) -> set[str]:
    """Entities whose area (their own, else their device's) is one of the given areas."""
    wanted = set(area_ids)
    if not wanted:
        return set()
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    found: set[str] = set()
    for entry in ent_reg.entities.values():
        area_id = entry.area_id
        if area_id is None and entry.device_id:
            device = dev_reg.async_get(entry.device_id)
            if device is not None:
                area_id = dr.async_get_effective_area_id(hass, device)
        if area_id in wanted:
            found.add(entry.entity_id)
    return found


# --- guest doors ------------------------------------------------------------------------------
# Whoever may control a lock entity may also call that lock's own services, and for several
# lock integrations those write and delete door codes. A guest therefore never gets a real
# lock: every real lock is swapped for a guest door (lock.py) that can only lock and unlock.


def is_real_lock(hass: HomeAssistant, entity_id: str) -> bool:
    """A lock that belongs to another integration (a guest door of ours is not one)."""
    if not entity_id.startswith("lock."):
        return False
    entry = er.async_get(hass).async_get(entity_id)
    return entry is None or entry.platform != DOMAIN


def is_stay_entity(hass: HomeAssistant, entity_id: str) -> bool:
    """A status sensor or button of a stay. Its name carries that stay's booking, so it is
    never handed to guests, whatever area it was put in."""
    entry = er.async_get(hass).async_get(entity_id)
    return entry is not None and entry.platform == DOMAIN and entry.domain != "lock"


def door_unique_id(lock_entity: str) -> str:
    """The unique id of the guest door that stands in for a real lock."""
    return f"{_DOOR_PREFIX}{lock_entity}"


def door_lock(item: er.RegistryEntry) -> str | None:
    """The real lock a registry entry stands in for, or None if it is not a guest door."""
    if item.domain != "lock" or item.platform != DOMAIN:
        return None
    if not item.unique_id.startswith(_DOOR_PREFIX):
        return None
    return item.unique_id.removeprefix(_DOOR_PREFIX)


@callback
def async_guest_door(hass: HomeAssistant, entry: ConfigEntry, lock_entity: str) -> str:
    """The entity id of the guest door for a real lock; it is registered here if it is new."""
    object_id = lock_entity.partition(".")[2]
    return (
        er.async_get(hass)
        .async_get_or_create(
            "lock",
            DOMAIN,
            door_unique_id(lock_entity),
            config_entry=entry,
            suggested_object_id=f"{object_id}_guests",
        )
        .entity_id
    )


def async_ensure_group(
    hass: HomeAssistant, group_id: str, name: str, entity_ids: Iterable[str]
) -> bool:
    """Create the group or bring its name and policy up to date. Returns True if it changed."""
    store = _auth_store(hass)
    policy = build_policy(entity_ids)
    group = store._groups.get(group_id)
    if group is None:
        store._groups[group_id] = auth_models.Group(name=name, policy=policy, id=group_id)
        changed = True
    elif group.policy != policy or group.name != name:
        group.policy = policy
        group.name = name
        changed = True
    else:
        changed = False
    if changed:
        store._async_schedule_save()
        for user in store._users.values():
            if any(g.id == group_id for g in user.groups):
                user.invalidate_cache()
    return changed


def group_exists(hass: HomeAssistant, group_id: str) -> bool:
    """Whether the stay group exists."""
    return group_id in _auth_store(hass)._groups


def async_remove_group(hass: HomeAssistant, group_id: str) -> None:
    """Delete a stay group. Members must already have been moved away or removed."""
    store = _auth_store(hass)
    if store._groups.pop(group_id, None) is None:
        return
    for user in store._users.values():
        if any(g.id == group_id for g in user.groups):
            user.groups = [g for g in user.groups if g.id != group_id]
            _LOGGER.warning("Removed deleted group %s from user %s", group_id, user.name)
    store._async_schedule_save()


# --- users ------------------------------------------------------------------------------------


async def async_create_guest(
    hass: HomeAssistant,
    *,
    name: str,
    username: str,
    password: str,
    group_id: str,
    local_only: bool,
) -> auth_models.User:
    """Create a login that belongs to the stay group only."""
    users = await hass.auth.async_get_users()
    if not any(user.is_owner for user in users):
        # Without an owner the first user created would become the owner.
        raise AccessError("Home Assistant has no owner yet")
    provider = async_get_provider(hass)
    await provider.async_add_auth(username, password)
    try:
        user = await hass.auth.async_create_user(name, group_ids=[group_id], local_only=local_only)
        credentials = await provider.async_get_or_create_credentials({"username": username})
        await hass.auth.async_link_user(user, credentials)
    except Exception:
        await provider.async_remove_auth(username)
        raise
    return user


async def async_remove_guest(hass: HomeAssistant, user_id: str) -> None:
    """Delete a guest login created by this integration, including its sessions."""
    user = await hass.auth.async_get_user(user_id)
    if user is None:
        return
    if user.is_owner or user.is_admin or user.system_generated:
        raise AccessError("Refusing to delete a privileged user")
    await hass.auth.async_remove_user(user)
    await _async_forget_prefs(hass, user_id)


async def async_change_password(hass: HomeAssistant, username: str, password: str) -> None:
    """Set a new password for a guest login."""
    await async_get_provider(hass).async_change_password(username, password)


def username_taken(hass: HomeAssistant, username: str) -> bool:
    """Whether a Home Assistant login with this name exists."""
    provider = async_get_provider(hass)
    if provider.data is None:
        return False
    normalized = provider.data.normalize_username(username)
    return any(
        provider.data.normalize_username(user["username"]) == normalized
        for user in provider.data.users
    )


def username_of(hass: HomeAssistant, user: auth_models.User) -> str | None:
    """The login name of a user."""
    return async_get_provider(hass).async_get_username(user)


async def async_attach_user(
    hass: HomeAssistant, user: auth_models.User, group_id: str
) -> dict[str, Any]:
    """Move an existing user into the stay group. Returns what is needed to put them back."""
    if user.is_owner or user.is_admin or user.system_generated:
        raise AccessError("Administrators and the owner cannot be restricted to a stay")
    backup = {
        "group_ids": [g.id for g in user.groups],
        "local_only": user.local_only,
        "prefs": await async_get_prefs(hass, user.id),
    }
    await hass.auth.async_update_user(user, group_ids=[group_id])
    return backup


async def async_restore_user(hass: HomeAssistant, user_id: str, backup: dict[str, Any]) -> None:
    """Put an attached user back where they were before the stay."""
    user = await hass.auth.async_get_user(user_id)
    if user is None:
        return
    groups = [gid for gid in backup.get("group_ids", []) if gid in _auth_store(hass)._groups]
    await hass.auth.async_update_user(
        user, group_ids=groups or [GROUP_ID_USER], local_only=backup.get("local_only")
    )
    await async_set_prefs(hass, user_id, backup.get("prefs") or {})


async def async_set_groups(hass: HomeAssistant, user_id: str, group_id: str) -> bool:
    """Make sure the user is in the stay group only. Returns True if it had to be fixed."""
    user = await hass.auth.async_get_user(user_id)
    if user is None or [g.id for g in user.groups] == [group_id]:
        return False
    await hass.auth.async_update_user(user, group_ids=[group_id])
    return True


# --- frontend: which dashboards a guest sees ---------------------------------------------------


def available_panels(hass: HomeAssistant) -> dict[str, str]:
    """Panels a guest could be given: url path -> title. Admin-only panels are left out."""
    panels = hass.data.get(DATA_PANELS) or {}
    result: dict[str, str] = {}
    for url_path, panel in panels.items():
        if panel.require_admin or not panel.show_in_sidebar:
            continue
        result[url_path] = panel.sidebar_title or url_path
    return result


async def async_get_prefs(hass: HomeAssistant, user_id: str) -> dict[str, Any]:
    """The sidebar settings a user has stored, so they can be restored after the stay."""
    store = await async_user_store(hass, user_id)
    return {key: store.data.get(key) for key in ("core", "sidebar")}


async def async_set_prefs(hass: HomeAssistant, user_id: str, prefs: dict[str, Any]) -> None:
    """Write sidebar settings (empty value = frontend defaults)."""
    store = await async_user_store(hass, user_id)
    for key in ("core", "sidebar"):
        value = prefs.get(key) or {}
        if (store.data.get(key) or {}) != value:
            await store.async_set_item(key, value)


async def async_apply_panels(hass: HomeAssistant, user_id: str, allowed: list[str]) -> None:
    """Hide every sidebar panel except the allowed dashboards and open the first one.

    This shapes what the guest sees. What the guest may *do* is enforced by the group policy.
    """
    panels = hass.data.get(DATA_PANELS) or {}
    keep = [url for url in allowed if url in panels]
    if not keep:
        return
    store = await async_user_store(hass, user_id)
    sidebar = {"panelOrder": keep, "hiddenPanels": sorted(set(panels) - set(keep))}
    core = {**(store.data.get("core") or {}), "default_panel": keep[0]}
    if store.data.get("sidebar") != sidebar:
        await store.async_set_item("sidebar", sidebar)
    if store.data.get("core") != core:
        await store.async_set_item("core", core)


async def _async_forget_prefs(hass: HomeAssistant, user_id: str) -> None:
    """Remove the frontend settings file of a deleted guest."""
    from homeassistant.components.frontend.storage import DATA_STORAGE  # noqa: PLC0415
    from homeassistant.helpers.storage import Store  # noqa: PLC0415

    hass.data.get(DATA_STORAGE, {}).pop(user_id, None)
    try:
        await Store(hass, 1, f"frontend.user_data_{user_id}").async_remove()
    except OSError:
        _LOGGER.debug("Could not remove frontend data of %s", user_id)
