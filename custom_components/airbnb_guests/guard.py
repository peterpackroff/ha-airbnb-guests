"""The guest guard: what a signed-in guest can reach besides the entities of their group.

Home Assistant's permission system covers entity states and entity services. A lot more
answers any signed-in user: templates (which read every state, the booking calendar
included), the entity, device and area registries, notifications, dashboards, the logbook,
statistics, camera pictures, scripts, config entries and so on.

For guest users this module turns the rule around. A guest is refused everything, except a
short list of commands that are needed for a dashboard and known to be safe. A few answers
are narrowed to the guest's own entities instead of refused, because a dashboard cannot
work without them. Administrators are passed straight through to Home Assistant; other
users who are not guests get Home Assistant's own answer unchanged.

A guest is a user who sits in a stay group of this integration right now: created logins,
logins made on the invitation page, and attached users for as long as they are attached.

How it is done, and why it is safe to remove again:

* Websocket: Home Assistant keeps its command handlers in one dict. Each handler that is
  not on the pass list is replaced by a wrapper around the original; the original schema
  stays. Commands registered later are wrapped at the next check (when an integration
  loads, every 30 seconds and at every pass).
* HTTP: each route's handler is replaced by a wrapper around the original in the same way.
* Phone app: its webhooks carry no user but render templates, so each one is wrapped and
  answers nothing while its owner is a guest (a user attached to a stay may have the app).
* Uninstalling puts every original back.

Verified against Home Assistant 2026.12.1. A new version can add commands; they are refused
for guests by default, but run the test suite again after an upgrade: it checks that every
command a guest can still reach is one that was looked at.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any

from aiohttp import web
from aiohttp.web_urldispatcher import AbstractRoute, StaticResource
from homeassistant.auth.models import User
from homeassistant.components import websocket_api
from homeassistant.components.http import KEY_HASS_USER
from homeassistant.components.websocket_api import messages
from homeassistant.components.websocket_api.const import ERR_UNAUTHORIZED
from homeassistant.const import EVENT_COMPONENT_LOADED
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import service as service_helper
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.json import json_bytes, json_fragment
from homeassistant.util.json import json_loads

from .const import DOMAIN, ST_DASHBOARDS

_LOGGER = logging.getLogger(__name__)

DATA = f"{DOMAIN}_guard"
GROUP_PREFIX = f"{DOMAIN}_"
RECHECK = timedelta(seconds=30)
BUILT_IN_DASHBOARDS = frozenset({"lovelace", "home", "light", "climate", "security"})
ALWAYS_PANELS = frozenset({"profile", "notfound"})  # the user's own page, and "no such page"
_MARK = "_airbnb_guests_guard"
_WS = "websocket_api"
_WEBHOOKS = "webhook"  # where Home Assistant keeps the registered webhooks
_APP = "mobile_app"

# --- who is a guest, and what is theirs -----------------------------------------------------------


def is_guest(user: User | None) -> bool:
    """Whether this user sits in a stay group right now."""
    if user is None or user.is_admin:
        return False
    return any(group.id.startswith(GROUP_PREFIX) for group in user.groups)


@dataclass(frozen=True, slots=True)
class Scope:
    """What belongs to a guest: the entities of the stay group, and what goes with them."""

    entities: frozenset[str]
    devices: frozenset[str]
    areas: frozenset[str]
    floors: frozenset[str]
    labels: frozenset[str]
    dashboards: frozenset[str]


def guest_scope(hass: HomeAssistant, user: User) -> Scope:
    """The entities in the guest's stay group, with their devices, areas, floors and labels."""
    entities: set[str] = set()
    dashboards: set[str] = set()
    managers = [
        entry.runtime_data
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
        if getattr(entry, "runtime_data", None) is not None
    ]
    for group in user.groups:
        if not group.id.startswith(GROUP_PREFIX):
            continue
        policy = group.policy if isinstance(group.policy, dict) else {}
        allowed = (policy.get("entities") or {}).get("entity_ids") or {}
        if isinstance(allowed, dict):
            entities.update(entity_id for entity_id, rights in allowed.items() if rights)
        for manager in managers:
            if (sub := manager.stay_of_group(group.id)) is not None:
                dashboards.update(manager.stay_value(sub, ST_DASHBOARDS))
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    area_reg = ar.async_get(hass)
    devices: set[str] = set()
    areas: set[str] = set()
    floors: set[str] = set()
    labels: set[str] = set()
    for entity_id in entities:
        if (entry := ent_reg.async_get(entity_id)) is None:
            continue
        labels.update(entry.labels)
        area_id = entry.area_id
        if entry.device_id and (device := dev_reg.async_get(entry.device_id)) is not None:
            devices.add(device.id)
            labels.update(device.labels)
            area_id = area_id or device.area_id
        if area_id:
            areas.add(area_id)
    for area_id in areas:
        if (area := area_reg.async_get_area(area_id)) is not None:
            labels.update(area.labels)
            if area.floor_id:
                floors.add(area.floor_id)
    return Scope(
        entities=frozenset(entities),
        devices=frozenset(devices),
        areas=frozenset(areas),
        floors=frozenset(floors),
        labels=frozenset(labels),
        # no dashboard chosen for the stay: Home Assistant's own overview pages only, which
        # the browser builds from the entities the guest can see
        dashboards=frozenset(dashboards or BUILT_IN_DASHBOARDS),
    )


# --- services a guest may call --------------------------------------------------------------------

_BROAD_TARGETS = ("area_id", "device_id", "floor_id", "label_id")
_TURN = ("turn_on", "turn_off", "toggle")


def _is_entity_service(hass: HomeAssistant, domain: str, service: str) -> bool:
    """Whether Home Assistant itself checks the caller's right to every entity of this call.

    That is true for the services registered as entity services, and only for those. A
    script, a notify service, mqtt.publish or a shell command run for anybody who calls them.
    """
    handler = hass.services.async_services_internal().get(domain, {}).get(service)
    target = getattr(getattr(handler, "job", None), "target", None)
    return isinstance(target, functools.partial) and target.func in (
        service_helper.entity_service_call,
        service_helper.batched_entity_service_call,
    )


def _named_entities(*sources: Any) -> set[str] | None:
    """The entity ids a call names one by one, or None if it selects in any other way."""
    named: set[str] = set()
    for source in sources:
        if source is None:
            continue
        if not isinstance(source, dict):
            return None
        if any(source.get(key) for key in _BROAD_TARGETS):
            return None
        value = source.get("entity_id")
        if value is None:
            continue
        items = [value] if isinstance(value, str) else value
        if not isinstance(items, (list, tuple, set)):
            return None
        for item in items:
            if not isinstance(item, str):
                return None
            named.update(part.strip() for part in item.split(","))
    return named or None


def guest_may_call(
    hass: HomeAssistant, scope: Scope, domain: str, service: str, data: Any, target: Any
) -> bool:
    """Whether a guest may call this service.

    Entity services are let through: Home Assistant refuses every entity that is not in the
    guest's group. Anything else runs without any check in Home Assistant, so it is refused,
    except turning on and off entities and scripts that are in the guest's group.
    """
    if _is_entity_service(hass, domain, service):
        return True
    named = _named_entities(data, target)
    mine = named is not None and named <= scope.entities
    if domain == "homeassistant" and service in _TURN:
        return mine
    if domain == "script":
        if service in _TURN:
            return mine and all(entity_id.startswith("script.") for entity_id in named or ())
        # script.<key> runs that script: allowed if the script itself is in the group
        entity_id = er.async_get(hass).async_get_entity_id("script", "script", service)
        return entity_id is not None and entity_id in scope.entities
    return False


def _service_shown(hass: HomeAssistant, scope: Scope, domain: str, service: str) -> bool:
    """Whether a service is listed for a guest: only what the guest could call."""
    domains = {entity_id.partition(".")[0] for entity_id in scope.entities}
    if domain == "homeassistant":
        return service in _TURN
    if domain not in domains:
        return False
    if _is_entity_service(hass, domain, service):
        return True
    if domain == "script":
        if service in _TURN:
            return True
        entity_id = er.async_get(hass).async_get_entity_id("script", "script", service)
        return entity_id is not None and entity_id in scope.entities
    return False


# --- websocket: the rules ---------------------------------------------------------------------

type _Handler = Callable[[HomeAssistant, Any, dict[str, Any]], Any]
type _Rule = Callable[[HomeAssistant, Any, dict[str, Any], _Handler, Scope], Any]

# Passed to Home Assistant untouched, for guests too. Each one either answers about the
# caller only, checks the entity permissions itself, or holds nothing about the house.
PASS: frozenset[str] = frozenset(
    {
        "ping",
        "supported_features",
        "unsubscribe_events",
        "auth/current_user",  # the caller's own user
        "auth/sign_path",  # signs a path; the path itself is checked by the HTTP guard
        "auth/refresh_tokens",  # the caller's own sessions
        "auth/delete_refresh_token",
        "auth/delete_all_refresh_tokens",
        "config/auth_provider/homeassistant/change_password",  # the caller's own password
        "get_config",  # name, location, units and version of the house
        "get_states",  # filtered by Home Assistant: commands.py _async_get_allowed_states
        "subscribe_entities",  # the same filter, checked again for every change
        "entity/source",  # filtered by Home Assistant: commands.py handle_entity_source
        "frontend/get_icons",
        "frontend/get_themes",
        "frontend/get_translations",
        "frontend/get_version",
        "frontend/get_user_data",  # the caller's own settings
        "frontend/set_user_data",
        "frontend/subscribe_user_data",
        "frontend/subscribe_extra_js",
        "lovelace/info",
        "lovelace/resources",  # the addresses of custom cards
        "labs/subscribe",  # whether one preview feature is on
        "recorder/info",  # whether recording runs
        "sensor/numeric_device_classes",
        "sensor/device_class_convertible_units",
        "number/device_class_convertible_units",
        "weather/convertible_units",
        "brands/access_token",  # key for integration logos
        "map_tiles/access_token",  # key for map tiles
        "usage_prediction/common_control",  # what the caller used most, from their own calls
    }
)

# Let through when every entity the message names is in the guest's group.
ENTITY_COMMANDS: frozenset[str] = frozenset(
    {
        "config/entity_registry/get",
        "config/entity_registry/get_entries",
        "history/history_during_period",
        "history/stream",
        "logbook/get_events",
        "logbook/event_stream",
        "recorder/statistics_during_period",
        "recorder/statistic_during_period",
        "recorder/get_statistics_metadata",
        "todo/item/list",
        "todo/item/subscribe",
        "todo/item/move",
        "weather/subscribe_forecast",
        "calendar/event/create",
        "calendar/event/delete",
        "calendar/event/update",
        "calendar/event/subscribe",
        "timer_list/item/list",
        "timer_list/item/subscribe",
        "camera/stream",
        "camera/capabilities",
        "camera/webrtc/offer",
        "camera/webrtc/candidate",
        "camera/webrtc/get_client_config",
        "media_player/browse_media",
        "media_player/search_media",
        "update/release_notes",
    }
)

_ID_KEYS = ("entity_id", "entity_ids", "statistic_id", "statistic_ids")
_OTHER_SELECTORS = ("device_id", "device_ids", "area_id", "floor_id", "label_id", "context_id")


def _refuse(connection: Any, msg: dict[str, Any]) -> None:
    connection.send_error(msg["id"], ERR_UNAUTHORIZED, "Unauthorized")


class _Capture:
    """Looks like the connection to a handler, but keeps the answer instead of sending it."""

    def __init__(self, connection: Any) -> None:
        self._connection = connection
        self.result: Any = None
        self.answered = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    def send_result(self, msg_id: int, result: Any = None) -> None:
        self.result, self.answered = result, True

    def send_message(self, message: Any) -> None:
        if isinstance(message, dict) and message.get("success") is True:
            self.result, self.answered = message.get("result"), True

    def send_error(self, *args: Any, **kwargs: Any) -> None:
        return

    def send_event(self, *args: Any, **kwargs: Any) -> None:
        return


def _captured(
    original: _Handler, hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> tuple[bool, Any]:
    capture = _Capture(connection)
    original(hass, capture, msg)
    return capture.answered, capture.result


def _rule_entities(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any], original: _Handler, scope: Scope
) -> None:
    named: set[str] = set()
    for key in _ID_KEYS:
        value = msg.get(key)
        if isinstance(value, str):
            named.add(value)
        elif isinstance(value, (list, tuple, set, frozenset)):
            named.update(str(item) for item in value)
    if (
        not named
        or not named <= scope.entities
        or any(msg.get(key) for key in _OTHER_SELECTORS)
        # a media player would hand on Home Assistant's own media folders and cameras
        or str(msg.get("media_content_id") or "").startswith("media-source://")
    ):
        _refuse(connection, msg)
        return
    original(hass, connection, msg)


def _rule_call_service(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any], original: _Handler, scope: Scope
) -> None:
    if not guest_may_call(
        hass, scope, msg["domain"], msg["service"], msg.get("service_data"), msg.get("target")
    ):
        _refuse(connection, msg)
        return
    original(hass, connection, msg)


@websocket_api.async_response
async def _guest_services(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
    scope = guest_scope(hass, connection.user)
    descriptions = await service_helper.async_get_all_descriptions(hass)
    result: dict[str, dict[str, Any]] = {}
    for domain, services in descriptions.items():
        kept = {
            name: description
            for name, description in services.items()
            if _service_shown(hass, scope, domain, name)
        }
        if kept:
            result[domain] = kept
    connection.send_result(msg["id"], result)


def _rule_get_services(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any], original: _Handler, scope: Scope
) -> None:
    _guest_services(hass, connection, msg)


def _rule_entity_list(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any], original: _Handler, scope: Scope
) -> None:
    registry = er.async_get(hass)
    entries = [registry.async_get(entity_id) for entity_id in sorted(scope.entities)]
    connection.send_result(
        msg["id"],
        [
            json_fragment(entry.partial_json_repr)
            for entry in entries
            if entry is not None and entry.partial_json_repr is not None
        ],
    )


def _rule_entity_display(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any], original: _Handler, scope: Scope
) -> None:
    registry = er.async_get(hass)
    wanted = set(msg.get("entity_ids") or scope.entities) & scope.entities
    entries = [registry.async_get(entity_id) for entity_id in sorted(wanted)]
    connection.send_result(
        msg["id"],
        {
            "entity_categories": er.ENTITY_CATEGORY_INDEX_TO_VALUE,
            "entities": [
                json_fragment(entry.display_json_repr)
                for entry in entries
                if entry is not None
                and entry.disabled_by is None
                and entry.display_json_repr is not None
            ],
        },
    )


def _rule_device_list(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any], original: _Handler, scope: Scope
) -> None:
    registry = dr.async_get(hass)
    devices = [registry.async_get(device_id) for device_id in sorted(scope.devices)]
    connection.send_result(
        msg["id"],
        [
            json_fragment(device.json_repr)
            for device in devices
            if device is not None and device.json_repr is not None
        ],
    )


def _rule_area_list(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any], original: _Handler, scope: Scope
) -> None:
    registry = ar.async_get(hass)
    areas = []
    for area_id in sorted(scope.areas):
        if (entry := registry.async_get_area(area_id)) is None:
            continue
        area = json_loads(json_bytes(entry.json_fragment))
        if not isinstance(area, dict):
            continue
        for key in ("temperature_entity_id", "humidity_entity_id"):
            if area.get(key) not in scope.entities:
                area[key] = None
        area["labels"] = [label for label in area.get("labels") or [] if label in scope.labels]
        if area.get("floor_id") not in scope.floors:
            area["floor_id"] = None
        areas.append(area)
    connection.send_result(msg["id"], areas)


def _rule_list_by(key: str, attribute: str) -> _Rule:
    """A list of plain dicts: Home Assistant's own answer, narrowed to the guest's ids."""

    def rule(
        hass: HomeAssistant,
        connection: Any,
        msg: dict[str, Any],
        original: _Handler,
        scope: Scope,
    ) -> None:
        answered, result = _captured(original, hass, connection, msg)
        if not answered or not isinstance(result, list):
            _refuse(connection, msg)
            return
        allowed = getattr(scope, attribute)
        connection.send_result(
            msg["id"],
            [item for item in result if isinstance(item, dict) and item.get(key) in allowed],
        )

    return rule


def _rule_panels(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any], original: _Handler, scope: Scope
) -> None:
    answered, result = _captured(original, hass, connection, msg)
    if not answered or not isinstance(result, dict):
        _refuse(connection, msg)
        return
    allowed = scope.dashboards | ALWAYS_PANELS
    connection.send_result(
        msg["id"], {key: panel for key, panel in result.items() if key in allowed}
    )


def _rule_lovelace_config(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any], original: _Handler, scope: Scope
) -> None:
    if (msg.get("url_path") or "lovelace") not in scope.dashboards:
        _refuse(connection, msg)
        return
    original(hass, connection, msg)


def _rule_fixed(result: Any) -> _Rule:
    """Answer a guest with an empty result, so the dashboard's own start-up does not fail."""

    def rule(
        hass: HomeAssistant,
        connection: Any,
        msg: dict[str, Any],
        original: _Handler,
        scope: Scope,
    ) -> None:
        connection.send_result(msg["id"], result() if callable(result) else result)

    return rule


def _rule_no_notifications(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any], original: _Handler, scope: Scope
) -> None:
    """A guest has no notifications: the house's own ones are not for guests."""
    connection.subscriptions[msg["id"]] = lambda: None
    connection.send_result(msg["id"])
    connection.send_message(
        messages.event_message(msg["id"], {"type": "current", "notifications": {}})
    )


def _rule_system_data(subscribe: bool) -> _Rule:
    """The house-wide frontend settings: a guest gets the start page setting only."""

    def rule(
        hass: HomeAssistant,
        connection: Any,
        msg: dict[str, Any],
        original: _Handler,
        scope: Scope,
    ) -> None:
        if msg.get("key") == "core":
            original(hass, connection, msg)
            return
        if subscribe:
            connection.subscriptions[msg["id"]] = lambda: None
            connection.send_message(messages.event_message(msg["id"], {"value": None}))
            connection.send_result(msg["id"])
        else:
            connection.send_result(msg["id"], {"value": None})

    return rule


# What a guest hears of each event type Home Assistant lets a non-administrator listen to.
# True: everything (Home Assistant filters state changes itself; the rest carries nothing
# about the house's entities). False: nothing. Otherwise: a check of the event's data.
def _event_entity(hass: HomeAssistant, scope: Scope, data: Any) -> bool:
    ids = {data.get("entity_id"), data.get("old_entity_id")} - {None}
    return bool(ids) and ids <= scope.entities


def _event_id(key: str, attribute: str) -> Callable[[HomeAssistant, Scope, Any], bool]:
    def check(hass: HomeAssistant, scope: Scope, data: Any) -> bool:
        return data.get(key) in getattr(scope, attribute)

    return check


def _event_dashboard(hass: HomeAssistant, scope: Scope, data: Any) -> bool:
    return (data.get("url_path") or "lovelace") in scope.dashboards


def _event_service(hass: HomeAssistant, scope: Scope, data: Any) -> bool:
    domain, service = str(data.get("domain") or ""), str(data.get("service") or "")
    if domain == "script" and service not in _TURN:
        entity_id = er.async_get(hass).async_get_entity_id("script", "script", service)
        return entity_id is not None and entity_id in scope.entities
    return domain in {entity_id.partition(".")[0] for entity_id in scope.entities}


EVENT_RULES: dict[str, Any] = {
    "state_changed": True,
    "component_loaded": True,
    "core_config_updated": True,
    "panels_updated": True,
    "themes_updated": True,
    "labs_updated": True,
    "recorder_5min_statistics_generated": True,
    "recorder_hourly_statistics_generated": True,
    "entity_registry_updated": _event_entity,
    "device_registry_updated": _event_id("device_id", "devices"),
    "area_registry_updated": _event_id("area_id", "areas"),
    "floor_registry_updated": _event_id("floor_id", "floors"),
    "label_registry_updated": _event_id("label_id", "labels"),
    "lovelace_updated": _event_dashboard,
    "service_registered": _event_service,
    "service_removed": _event_service,
    "repairs_issue_registry_updated": False,
    "shopping_list_updated": False,
    "category_registry_updated": False,
}


def _rule_subscribe_events(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any], original: _Handler, scope: Scope
) -> None:
    event_type = msg["event_type"]
    check = EVENT_RULES.get(event_type)
    if check is None:
        _refuse(connection, msg)
        return
    if check is True:
        original(hass, connection, msg)
        return
    if check is False:
        connection.subscriptions[msg["id"]] = lambda: None
        connection.send_result(msg["id"])
        return
    user = connection.user
    message_id = str(msg["id"]).encode()

    @callback
    def forward(event: Event) -> None:
        # the guest's entities are looked up again for every event: the group can change
        if check(hass, guest_scope(hass, user), event.data):
            connection.send_message(messages.cached_event_message(message_id, event))

    connection.subscriptions[msg["id"]] = hass.bus.async_listen(event_type, forward)
    connection.send_result(msg["id"])


RULES: dict[str, _Rule] = {
    **dict.fromkeys(ENTITY_COMMANDS, _rule_entities),
    "call_service": _rule_call_service,
    "get_services": _rule_get_services,
    "get_panels": _rule_panels,
    "subscribe_events": _rule_subscribe_events,
    "config/entity_registry/list": _rule_entity_list,
    "config/entity_registry/list_for_display": _rule_entity_display,
    "config/device_registry/list": _rule_device_list,
    "config/area_registry/list": _rule_area_list,
    "config/floor_registry/list": _rule_list_by("floor_id", "floors"),
    "config/label_registry/list": _rule_list_by("label_id", "labels"),
    "lovelace/config": _rule_lovelace_config,
    "lovelace/dashboards/list": _rule_list_by("url_path", "dashboards"),
    "persistent_notification/get": _rule_fixed(list),
    "persistent_notification/subscribe": _rule_no_notifications,
    "repairs/list_issues": _rule_fixed(lambda: {"issues": []}),
    "frontend/get_system_data": _rule_system_data(subscribe=False),
    "frontend/subscribe_system_data": _rule_system_data(subscribe=True),
}


class _Gate:
    """Stands between a handler and the connection of a user who is no administrator.

    Nothing is changed for a user who is not a guest. But a command like "send me every
    notification from now on" keeps running after it was asked. If the user is attached
    to a stay later, what such an old request still sends is dropped from then on.
    """

    __slots__ = ("__weakref__", "_connection")

    def __init__(self, connection: Any) -> None:
        object.__setattr__(self, "_connection", connection)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._connection, name, value)

    # a handler that keeps connections in a set or a dict must find the same one again
    def __hash__(self) -> int:
        return hash(self._connection)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _Gate):
            other = other._connection
        return self._connection is other

    def _open(self) -> bool:
        return not is_guest(self._connection.user)

    def send_message(self, message: Any) -> None:
        if self._open():
            self._connection.send_message(message)

    def send_result(self, msg_id: int, result: Any = None) -> None:
        if self._open():
            self._connection.send_result(msg_id, result)

    def send_event(self, msg_id: int, event: Any = None) -> None:
        if self._open():
            self._connection.send_event(msg_id, event)

    def send_error(self, *args: Any, **kwargs: Any) -> None:
        if self._open():
            self._connection.send_error(*args, **kwargs)


def _guard_command(command: str, original: _Handler) -> _Handler:
    rule = RULES.get(command)

    @callback
    def guarded(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> Any:
        user = connection.user
        if user.is_admin:
            return original(hass, connection, msg)
        if not is_guest(user):
            return original(hass, _Gate(connection), msg)
        if rule is None:
            _LOGGER.debug("Refused %s for a guest", command)
            _refuse(connection, msg)
            return None
        return rule(hass, connection, msg, original, guest_scope(hass, user))

    setattr(guarded, _MARK, original)
    return guarded


# --- HTTP -----------------------------------------------------------------------------------------

# What a signed-in guest may fetch. A path with {entity_id} is allowed for the guest's own
# entities only. Requests that carry no user (the sign-in pages, the frontend's own files,
# camera and picture addresses with their own key, webhooks, the invitation page) are not
# the guard's business and go straight to Home Assistant.
HTTP_READ: frozenset[str] = frozenset(
    {
        "/api/",
        "/api/websocket",  # the connection itself; every command on it is guarded above
        "/api/states",  # filtered by Home Assistant: api/__init__.py APIStatesView
        "/api/states/{entity_id}",
        "/api/calendars",  # filtered by Home Assistant: calendar/__init__.py CalendarListView
        "/api/calendars/{entity_id}",
        "/api/camera_proxy/{entity_id}",
        "/api/camera_proxy_stream/{entity_id}",
        "/api/image_proxy/{entity_id}",
        "/api/image_proxy_stream/{entity_id}",
        "/api/media_player_proxy/{entity_id}",
    }
)
HTTP_CALL_SERVICE = "/api/services/{domain}/{service}"


async def _http_allowed(hass: HomeAssistant, user: User, path: str, request: web.Request) -> bool:
    scope = guest_scope(hass, user)
    entity_id = request.match_info.get("entity_id")
    if entity_id is not None and entity_id not in scope.entities:
        return False
    if request.method in ("GET", "HEAD"):
        return path in HTTP_READ
    if request.method == "POST" and path == HTTP_CALL_SERVICE:
        data: Any = {}
        if request.can_read_body:
            try:
                data = await request.json()
            except ValueError:
                return False
        return guest_may_call(
            hass,
            scope,
            request.match_info.get("domain", ""),
            request.match_info.get("service", ""),
            data,
            None,
        )
    return False


def _guard_route(hass: HomeAssistant, route: AbstractRoute, original: Any) -> Any:
    path = route.resource.canonical if route.resource is not None else ""

    async def guarded(request: web.Request) -> web.StreamResponse:
        user = request.get(KEY_HASS_USER)
        if is_guest(user) and not await _http_allowed(hass, user, path, request):
            _LOGGER.debug("Refused %s %s for a guest", request.method, path)
            # 403, not 401: Home Assistant counts every 401 as a failed sign-in
            return web.Response(status=403, text="403: Forbidden")
        return await original(request)

    setattr(guarded, _MARK, original)
    return guarded


# --- the phone app's webhooks --------------------------------------------------------------------


def _app_user_id(hass: HomeAssistant, webhook_id: str) -> str | None:
    """Whose phone a webhook of the app belongs to."""
    for entry in hass.config_entries.async_entries(_APP):
        if entry.data.get("webhook_id") == webhook_id:
            return entry.data.get("user_id")
    return None


def _guard_webhook(original: Any) -> Any:
    async def guarded(hass: HomeAssistant, webhook_id: str, request: web.Request) -> Any:
        user_id = _app_user_id(hass, webhook_id)
        if user_id is not None and is_guest(await hass.auth.async_get_user(user_id)):
            _LOGGER.debug("Refused the phone app of a guest")
            return web.Response(status=403, text="403: Forbidden")
        return await original(hass, webhook_id, request)

    setattr(guarded, _MARK, original)
    return guarded


# --- installing and removing ----------------------------------------------------------------------


@dataclass
class _State:
    ws: dict[str, tuple[Any, tuple[Any, Any]]] = field(default_factory=dict)
    http: dict[AbstractRoute, tuple[Any, Any]] = field(default_factory=dict)
    hooks: dict[str, tuple[Any, Any]] = field(default_factory=dict)
    unsubs: list[CALLBACK_TYPE] = field(default_factory=list)
    warned: bool = False


def _routes(hass: HomeAssistant) -> Iterable[AbstractRoute]:
    app = getattr(getattr(hass, "http", None), "app", None)
    if app is None:
        return ()
    return [
        route for route in app.router.routes() if not isinstance(route.resource, StaticResource)
    ]


@callback
def async_refresh(hass: HomeAssistant, *_: Any) -> None:
    """Guard every command and route that is not guarded yet (new ones arrive all the time)."""
    state: _State | None = hass.data.get(DATA)
    if state is None:
        return
    handlers = hass.data.get(_WS)
    if isinstance(handlers, dict):
        for command, entry in list(handlers.items()):
            handler, schema = entry
            if command in PASS or getattr(handler, _MARK, None) is not None:
                continue
            guarded = _guard_command(command, handler)
            state.ws[command] = (guarded, entry)
            handlers[command] = (guarded, schema)
    hooks = hass.data.get(_WEBHOOKS)
    if isinstance(hooks, dict):
        for webhook_id, hook in list(hooks.items()):
            if hook.domain != _APP or getattr(hook.handler, _MARK, None) is not None:
                continue
            guarded_hook = replace(hook, handler=_guard_webhook(hook.handler))
            state.hooks[webhook_id] = (guarded_hook, hook)
            hooks[webhook_id] = guarded_hook
    for route in _routes(hass):
        original = getattr(route, "_handler", None)
        if original is None or route.handler is not original:
            # aiohttp no longer keeps a route's handler where it did: say so, loudly, once
            if not state.warned:
                state.warned = True
                _LOGGER.error(
                    "The guest guard cannot protect Home Assistant's web addresses on this "
                    "aiohttp version: guests are not guarded over HTTP"
                )
            continue
        if getattr(original, _MARK, None) is not None:
            continue
        guarded_route = _guard_route(hass, route, original)
        state.http[route] = (guarded_route, original)
        route._handler = guarded_route  # noqa: SLF001


@callback
def async_install(hass: HomeAssistant) -> None:
    """Put the guard in place. Safe to call again: nothing is wrapped twice."""
    if DATA not in hass.data:
        state = hass.data[DATA] = _State()
        refresh = functools.partial(async_refresh, hass)
        state.unsubs.append(hass.bus.async_listen(EVENT_COMPONENT_LOADED, refresh))
        state.unsubs.append(async_track_time_interval(hass, refresh, RECHECK))
    async_refresh(hass)


@callback
def async_uninstall(hass: HomeAssistant) -> None:
    """Put every original handler back."""
    state: _State | None = hass.data.pop(DATA, None)
    if state is None:
        return
    for unsub in state.unsubs:
        unsub()
    handlers = hass.data.get(_WS)
    if isinstance(handlers, dict):
        for command, (guarded, entry) in state.ws.items():
            current = handlers.get(command)
            if current is not None and current[0] is guarded:
                handlers[command] = entry
    hooks = hass.data.get(_WEBHOOKS)
    if isinstance(hooks, dict):
        for webhook_id, (guarded_hook, hook) in state.hooks.items():
            if hooks.get(webhook_id) is guarded_hook:
                hooks[webhook_id] = hook
    for route, (guarded_route, original) in state.http.items():
        if getattr(route, "_handler", None) is guarded_route:
            route._handler = original  # noqa: SLF001
