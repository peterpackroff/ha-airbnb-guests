"""The engine: turns bookings into stay groups, guest logins and lock codes, and tears them down."""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
import secrets
from collections.abc import Callable
from datetime import datetime, time, timedelta
from types import MappingProxyType
from typing import Any

from homeassistant.components.calendar.const import DATA_COMPONENT as CALENDAR_DATA
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_utc_time,
    async_track_time_interval,
)
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from . import access, locks, mail
from .const import (
    CALENDAR_FIELDS,
    CONF_AREAS,
    CONF_CALENDAR,
    CONF_CHECKIN_TIME,
    CONF_CHECKOUT_TIME,
    CONF_DASHBOARDS,
    CONF_END_OFFSET,
    CONF_ENTITIES,
    CONF_GUESTS,
    CONF_IGNORE_TITLES,
    CONF_INVITE_MAX,
    CONF_LOCAL_ONLY,
    CONF_LOCKS,
    CONF_LOOKAHEAD_DAYS,
    CONF_NOTIFY,
    CONF_ONLY_TITLES,
    CONF_PIN_LENGTH,
    CONF_PIN_MODE,
    CONF_SEND_MAIL,
    CONF_SLOT_COUNT,
    CONF_SLOT_FIRST,
    CONF_START_OFFSET,
    CONF_USER_PREFIX,
    DEFAULTS,
    DOMAIN,
    INVITE_PATH,
    MAIL_ATTEMPTS,
    MISSING_SYNCS_BEFORE_REMOVAL,
    PIN_MODE_PHONE,
    POLL_INTERVAL,
    RETRY_DELAY,
    SOURCE_CALENDAR,
    ST_AREAS,
    ST_DASHBOARDS,
    ST_EMAIL,
    ST_END_OFFSET,
    ST_ENTITIES,
    ST_GUESTS,
    ST_INVITE_MAX,
    ST_PHONE,
    ST_PIN,
    ST_SOURCE,
    ST_START_OFFSET,
    ST_USERS,
    STORAGE_VERSION,
    SUBENTRY_STAY,
)
from .models import (
    StayEvent,
    activation_window,
    guest_label,
    parse_event,
    parse_time,
    split_titles,
    stay_title,
)

_LOGGER = logging.getLogger(__name__)

STATUS_UPCOMING = "upcoming"
STATUS_ACTIVE = "active"

_USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,31}$")
MIN_PASSWORD = 8
MAX_PASSWORD = 128


class InviteError(Exception):
    """A guest's attempt to create a login was refused. `code` says why."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


_TEXT = {
    "en": {
        "title": "Airbnb guests: {stay}",
        "period": "Access: {start} – {end}",
        "login": "Login for {name}: username `{username}`, password `{password}`",
        "pin": "Door code: `{pin}` (lock slot {slot}) on {locks}",
        "pin_pending": "Door code `{pin}` could not be written yet to: {locks}. Retrying.",
        "no_login": "No guest login was created for this stay.",
        "reset": "Use the *Reset credentials* button on the stay's device to issue new ones.",
        "invite": (
            "Invitation link (the guest can create up to {n} more logins, "
            "only during the stay): {url}"
        ),
        "invite_mailed": "The invitation was mailed to {email}.",
        "invite_failed": "The invitation could not be mailed to {email}. Send the link yourself.",
        "sent": "Logins, door code and invitation link were sent to your notify service.",
        "not_sent": (
            "Logins, door code and invitation link are not shown here, because guests can read "
            "this. Choose a notify service under Configure → Messages, then press "
            "*Reset credentials* on the stay."
        ),
    },
    "da": {
        "title": "Airbnb-gæster: {stay}",
        "period": "Adgang: {start} – {end}",
        "login": "Login til {name}: brugernavn `{username}`, adgangskode `{password}`",
        "pin": "Dørkode: `{pin}` (låseplads {slot}) på {locks}",
        "pin_pending": "Dørkoden `{pin}` kunne endnu ikke skrives til: {locks}. Prøver igen.",
        "no_login": "Der blev ikke oprettet nogen gæstelogin til dette ophold.",
        "reset": "Brug knappen *Reset credentials* på opholdets enhed for at udstede nye.",
        "invite": (
            "Invitationslink (gæsten kan selv oprette op til {n} brugere mere, "
            "kun under opholdet): {url}"
        ),
        "invite_mailed": "Invitationen blev sendt på mail til {email}.",
        "invite_failed": "Invitationen kunne ikke sendes på mail til {email}. Send linket selv.",
        "sent": "Logins, dørkode og invitationslink er sendt til din notify-tjeneste.",
        "not_sent": (
            "Logins, dørkode og invitationslink vises ikke her, fordi gæster kan læse det. "
            "Vælg en notify-tjeneste under Configure → Messages, og tryk så "
            "*Reset credentials* på opholdet."
        ),
    },
}

_MAIL = {
    "en": (
        "Hello!\n\n"
        "You are invited to the house's Home Assistant for your stay ({begin} – {end}).\n\n"
        "Create your own login here:\n{url}\n\n"
        "You can create up to {n} logins, for example for the people you travel with. "
        "The link works only during your stay, and every login is deleted when it ends."
    ),
    "da": (
        "Hej!\n\n"
        "Du er inviteret til husets Home Assistant under dit ophold ({begin} – {end}).\n\n"
        "Opret din egen bruger her:\n{url}\n\n"
        "Du kan oprette op til {n} brugere, fx til dem, du rejser med. "
        "Linket virker kun under dit ophold, og alle brugere slettes, når det slutter."
    ),
}
MAIL_SUBJECT = "Adgang til huset / Access to the house"


def stay_defaults(settings: dict[str, Any]) -> dict[str, Any]:
    """Per-stay editable values start as a copy of the global defaults."""
    return {
        ST_GUESTS: int(settings[CONF_GUESTS]),
        ST_USERS: [],
        ST_AREAS: list(settings[CONF_AREAS]),
        ST_DASHBOARDS: list(settings[CONF_DASHBOARDS]),
        ST_ENTITIES: list(settings[CONF_ENTITIES]),
        ST_START_OFFSET: int(settings[CONF_START_OFFSET]),
        ST_END_OFFSET: int(settings[CONF_END_OFFSET]),
        ST_PIN: "",
        ST_EMAIL: "",
        ST_INVITE_MAX: int(settings[CONF_INVITE_MAX]),
    }


def _new_info() -> dict[str, Any]:
    return {
        "group_id": None,
        "status": STATUS_UPCOMING,
        "created": [],
        "attached": {},
        "slot": None,
        "pin": None,
        "locks": {},
        "missing": 0,
        "uid": None,
        "source": None,
        "invite_token": None,
        "invited": [],
        "invite_sent_to": None,
        "mail_attempts": 0,
    }


class GuestManager:
    """Owns all state for one Airbnb Guests config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, DOMAIN, private=True)
        self.data: dict[str, Any] = {"stays": {}, "pending_clears": [], "dismissed": []}
        self._run_lock = asyncio.Lock()
        self._dirty = False
        self._debounce: CALLBACK_TYPE | None = None
        self._boundary: CALLBACK_TYPE | None = None
        self._unsubs: list[CALLBACK_TYPE] = []
        self._fresh: dict[str, list[dict[str, str]]] = {}
        self._calendar_ok = False
        self.listeners: list[Callable[[], None]] = []
        self._stopped = False

    # --- settings -----------------------------------------------------------------------------

    @property
    def settings(self) -> dict[str, Any]:
        return {**DEFAULTS, **self.entry.options}

    def stay_value(self, sub: ConfigSubentry, key: str) -> Any:
        """A per-stay value, falling back to the global default if it was never stored."""
        defaults = stay_defaults(self.settings)
        value = sub.data.get(key)
        return defaults[key] if value is None else value

    def window(self, sub: ConfigSubentry) -> tuple[datetime, datetime] | None:
        """When this stay's guests have access (stay dates plus the start/end offsets)."""
        start = dt_util.parse_datetime(sub.data.get("start", ""))
        end = dt_util.parse_datetime(sub.data.get("end", ""))
        if start is None or end is None:
            return None
        return activation_window(
            start,
            end,
            int(self.stay_value(sub, ST_START_OFFSET)),
            int(self.stay_value(sub, ST_END_OFFSET)),
        )

    def stays(self) -> dict[str, ConfigSubentry]:
        return {
            sid: sub
            for sid, sub in self.entry.subentries.items()
            if sub.subentry_type == SUBENTRY_STAY
        }

    def info(self, sid: str) -> dict[str, Any]:
        return self.data["stays"].get(sid) or _new_info()

    def managed_user_ids(self) -> set[str]:
        """Logins this integration created or has attached to a stay."""
        ids: set[str] = set()
        for info in self.data["stays"].values():
            ids.update(rec["user_id"] for rec in info["created"])
            ids.update(rec["user_id"] for rec in info["invited"])
            ids.update(info["attached"])
        return ids

    # --- lifecycle ----------------------------------------------------------------------------

    async def async_load(self) -> None:
        stored = await self._store.async_load()
        if isinstance(stored, dict):
            self.data["stays"] = stored.get("stays", {})
            self.data["pending_clears"] = stored.get("pending_clears", [])
            self.data["dismissed"] = stored.get("dismissed", [])
            for info in self.data["stays"].values():
                for key, value in _new_info().items():
                    info.setdefault(key, value)

    async def async_start(self) -> None:
        """Listen for everything that can change who may do what, then run the first pass."""
        hass = self.hass
        self._unsubs.append(
            hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_changed)
        )
        self._unsubs.append(
            hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, self._registry_changed)
        )
        self._unsubs.append(
            hass.bus.async_listen(ar.EVENT_AREA_REGISTRY_UPDATED, self._registry_changed)
        )
        self._unsubs.append(hass.bus.async_listen("user_updated", self._user_changed))
        self._unsubs.append(
            async_track_time_interval(hass, self._poll, POLL_INTERVAL, name="Airbnb Guests poll")
        )
        if (cancel := async_at_started(hass, self._started)) is not None:
            self._unsubs.append(cancel)

    @callback
    def _started(self, _hass: HomeAssistant) -> None:
        self.async_request_reconcile()

    async def async_stop(self) -> None:
        """Stop listening. Guest logins and lock codes are left alone (a reload must not wipe them)."""
        self._stopped = True
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._debounce:
            self._debounce()
            self._debounce = None
        if self._boundary:
            self._boundary()
            self._boundary = None

    async def async_teardown_all(self) -> None:
        """Remove every login, group and lock code this integration made (entry deleted)."""
        async with self._run_lock:
            for sid in list(self.data["stays"]):
                await self._teardown(sid, remove_subentry=False)
            await self._retry_pending_clears()
            await self._store.async_save(self.data)
        await self._store.async_remove()

    # --- triggers -----------------------------------------------------------------------------

    @callback
    def async_request_reconcile(self, delay: float = 0) -> None:
        """Run a reconcile pass soon; repeated requests collapse into one."""
        if self._stopped:
            return
        if self._debounce is not None:
            return

        @callback
        def _fire(_now: datetime) -> None:
            self._debounce = None
            self.entry.async_create_background_task(
                self.hass, self.async_reconcile(), "airbnb_guests_reconcile"
            )

        self._debounce = async_call_later(self.hass, delay, _fire)

    @callback
    def _poll(self, _now: datetime) -> None:
        self.async_request_reconcile()

    @callback
    def _registry_changed(self, _event: Event) -> None:
        if self.data["stays"]:
            self.async_request_reconcile(delay=5)

    @callback
    def _user_changed(self, event: Event) -> None:
        if event.data.get("user_id") in self.managed_user_ids():
            self.async_request_reconcile(delay=1)

    # --- the pass -----------------------------------------------------------------------------

    async def async_reconcile(self) -> None:
        """Bring HA in line with the calendar and the stay settings. Safe to run any time."""
        if self._run_lock.locked():
            # The pass that is running will go round again; wait for it so callers can rely
            # on the result.
            self._dirty = True
            async with self._run_lock:
                return
        async with self._run_lock:
            for _ in range(3):
                self._dirty = False
                try:
                    await self._reconcile_once()
                except Exception:
                    _LOGGER.exception("Airbnb Guests reconcile failed")
                    self.async_request_reconcile(delay=RETRY_DELAY)
                    break
                if not self._dirty:
                    break
        for listener in list(self.listeners):
            listener()

    def _now(self) -> datetime:
        return dt_util.utcnow()

    async def _reconcile_once(self) -> None:
        now = self._now()
        settings = self.settings
        retry = False

        # Stays deleted in the UI go first: a booking that is still in the calendar must not
        # be created again by the sync below.
        for sid in [sid for sid in self.data["stays"] if sid not in self.stays()]:
            info = self.data["stays"][sid]
            if info.get("source") == SOURCE_CALENDAR and info.get("uid"):
                if info["uid"] not in self.data["dismissed"]:
                    self.data["dismissed"].append(info["uid"])
            await self._teardown(sid, remove_subentry=False)
        await self._sync_calendar(now, settings)
        stays = self.stays()
        retry |= await self._retry_pending_clears()
        for sid, sub in stays.items():
            retry |= await self._reconcile_stay(sid, sub, settings, now)
        await self._store.async_save(self.data)
        self._schedule_boundary(now)
        if retry:
            self.async_request_reconcile(delay=RETRY_DELAY)

    # --- calendar -----------------------------------------------------------------------------

    async def _sync_calendar(self, now: datetime, settings: dict[str, Any]) -> None:
        entity_id = settings[CONF_CALENDAR]
        self._calendar_ok = False
        if not entity_id:
            return
        component = self.hass.data.get(CALENDAR_DATA)
        entity = component.get_entity(entity_id) if component else None
        if entity is None:
            _LOGGER.warning("Calendar %s is not available yet", entity_id)
            return
        try:
            events = await entity.async_get_events(
                self.hass,
                now - timedelta(days=7),
                now + timedelta(days=int(settings[CONF_LOOKAHEAD_DAYS])),
            )
        except Exception as err:
            _LOGGER.warning("Could not read calendar %s: %s", entity_id, err)
            return
        self._calendar_ok = True

        checkin = parse_time(settings[CONF_CHECKIN_TIME], time(15, 0))
        checkout = parse_time(settings[CONF_CHECKOUT_TIME], time(11, 0))
        only = split_titles(settings[CONF_ONLY_TITLES])
        ignore = split_titles(settings[CONF_IGNORE_TITLES])
        found: dict[str, StayEvent] = {}
        for event in events:
            parsed = parse_event(
                event, checkin=checkin, checkout=checkout, only=only, ignore=ignore
            )
            if parsed:
                found[parsed.key] = parsed

        existing = {
            sub.unique_id: sub
            for sub in self.stays().values()
            if sub.data.get(ST_SOURCE) == SOURCE_CALENDAR and sub.unique_id
        }
        feed_looks_empty = not found and any(
            info["status"] == STATUS_ACTIVE for info in self.data["stays"].values()
        )
        if found:  # forget dismissed bookings once Airbnb has dropped them
            self.data["dismissed"] = [k for k in self.data["dismissed"] if k in found]
        for key, parsed in found.items():
            derived = parsed.as_data()
            sub = existing.get(key)
            if sub is None:
                if key in self.data["dismissed"]:
                    continue
                data = {**derived, **stay_defaults(settings)}
                window = activation_window(
                    parsed.start,
                    parsed.end,
                    int(data[ST_START_OFFSET]),
                    int(data[ST_END_OFFSET]),
                )
                if window is None or window[1] <= now:
                    continue  # already over, never create it
                self.hass.config_entries.async_add_subentry(
                    self.entry,
                    ConfigSubentry(
                        data=MappingProxyType(data),
                        subentry_type=SUBENTRY_STAY,
                        title=stay_title(derived),
                        unique_id=key,
                    ),
                )
                continue
            self.data["stays"].setdefault(sub.subentry_id, _new_info())["missing"] = 0
            changed = {k: derived[k] for k in CALENDAR_FIELDS if sub.data.get(k) != derived[k]}
            if changed:
                self.hass.config_entries.async_update_subentry(
                    self.entry,
                    sub,
                    data={**sub.data, **changed},
                    title=stay_title({**sub.data, **changed}),
                )
        if feed_looks_empty:
            return  # a blank feed while guests are in the house is a glitch, not a cancellation
        for key, sub in existing.items():
            if key not in found:
                info = self.data["stays"].setdefault(sub.subentry_id, _new_info())
                info["missing"] += 1

    # --- one stay -----------------------------------------------------------------------------

    def _chosen(self, areas: list[str], extra: list[str]) -> set[str]:
        """The entities the owner picked: everything in the areas plus the extra entities."""
        return access.entities_in_areas(self.hass, areas) | set(extra)

    def _entity_ids(self, sub: ConfigSubentry) -> set[str]:
        """What the stay's guests may read and control.

        A real lock is never among them: a guest who may control it could also write door
        codes to it. Each one is swapped for its guest door, which only locks and unlocks.
        """
        chosen = self._chosen(self.stay_value(sub, ST_AREAS), self.stay_value(sub, ST_ENTITIES))
        return {
            access.async_guest_door(self.hass, self.entry, entity_id)
            if access.is_real_lock(self.hass, entity_id)
            else entity_id
            for entity_id in chosen
        }

    def guest_locks(self) -> set[str]:
        """Real locks that the defaults or a stay hand to guests: each one gets a guest door."""
        settings = self.settings
        chosen = self._chosen(settings[CONF_AREAS], settings[CONF_ENTITIES])
        for sub in self.stays().values():
            chosen |= self._chosen(
                self.stay_value(sub, ST_AREAS), self.stay_value(sub, ST_ENTITIES)
            )
        return {entity_id for entity_id in chosen if access.is_real_lock(self.hass, entity_id)}

    def _group_name(self, sub: ConfigSubentry) -> str:
        return f"Airbnb: {stay_title(dict(sub.data))}"

    async def _reconcile_stay(
        self, sid: str, sub: ConfigSubentry, settings: dict[str, Any], now: datetime
    ) -> bool:
        """Returns True if something should be retried shortly."""
        info = self.data["stays"].setdefault(sid, _new_info())
        info["uid"] = sub.unique_id
        info["source"] = sub.data.get(ST_SOURCE)
        window = self.window(sub)
        if window is None:
            _LOGGER.warning("Stay %s has an empty or invalid access window", sub.title)
            return False
        begin, finish = window
        calendar_stay = sub.data.get(ST_SOURCE) == SOURCE_CALENDAR
        if now >= finish or (calendar_stay and info["missing"] >= MISSING_SYNCS_BEFORE_REMOVAL):
            await self._teardown(sid, remove_subentry=True)
            return False

        info["group_id"] = info["group_id"] or f"{DOMAIN}_{sid}"
        if not info["invite_token"]:
            info["invite_token"] = secrets.token_urlsafe(24)
        access.async_ensure_group(
            self.hass, info["group_id"], self._group_name(sub), self._entity_ids(sub)
        )
        if now < begin:
            if info["status"] == STATUS_ACTIVE:
                await self._deactivate(sid, sub)
            info["status"] = STATUS_UPCOMING
            return False
        return await self._activate(sid, sub, info, settings)

    async def _activate(
        self, sid: str, sub: ConfigSubentry, info: dict[str, Any], settings: dict[str, Any]
    ) -> bool:
        group_id = info["group_id"]
        fresh: list[dict[str, str]] = []
        was_active = info["status"] == STATUS_ACTIVE
        info["status"] = STATUS_ACTIVE

        # 1. logins created for this stay
        wanted = int(self.stay_value(sub, ST_GUESTS))
        alive = []
        for rec in info["created"]:
            if await self.hass.auth.async_get_user(rec["user_id"]) is not None:
                alive.append(rec)
        info["created"] = alive
        info["invited"] = [
            rec
            for rec in info["invited"]
            if await self.hass.auth.async_get_user(rec["user_id"]) is not None
        ]
        for rec in sorted(alive, key=lambda r: r["index"], reverse=True):
            if rec["index"] > wanted:
                await self._remove_created(info, rec)
        have = {rec["index"] for rec in info["created"]}
        for index in range(1, wanted + 1):
            if index not in have:
                fresh.append(await self._create_login(sub, info, settings, index, wanted))

        # 2. existing users the owner attached to the stay
        desired = set(self.stay_value(sub, ST_USERS))
        for user_id in list(info["attached"]):
            if user_id not in desired:
                await access.async_restore_user(self.hass, user_id, info["attached"].pop(user_id))
        for user_id in desired - set(info["attached"]):
            user = await self.hass.auth.async_get_user(user_id)
            if user is None:
                continue
            try:
                info["attached"][user_id] = await access.async_attach_user(
                    self.hass, user, group_id
                )
            except access.AccessError as err:
                _LOGGER.warning("Cannot attach %s to %s: %s", user.name, sub.title, err)

        # 3. keep everybody in the stay group only, and show only the chosen dashboards
        member_ids = (
            [rec["user_id"] for rec in info["created"]]
            + [rec["user_id"] for rec in info["invited"]]
            + list(info["attached"])
        )
        dashboards = list(self.stay_value(sub, ST_DASHBOARDS))
        for user_id in member_ids:
            await access.async_set_groups(self.hass, user_id, group_id)
            if dashboards:
                await access.async_apply_panels(self.hass, user_id, dashboards)

        # 4. the door code
        retry, code_changed = await self._sync_locks(sub, info, settings)

        # 5. the invitation mail (once per address)
        retry |= await self._send_invite(sub, info, settings)

        if fresh or code_changed or not was_active:
            await self._announce(sub, info, settings, fresh)
        return retry

    async def _create_login(
        self,
        sub: ConfigSubentry,
        info: dict[str, Any],
        settings: dict[str, Any],
        index: int,
        total: int,
    ) -> dict[str, str]:
        prefix = str(settings[CONF_USER_PREFIX]).strip() or "Airbnb"
        label = guest_label(dict(sub.data))
        username = slugify(f"{prefix} {label}", separator="-")
        if total > 1:
            username = f"{username}-{index}"
        base = username
        counter = 2
        while access.username_taken(self.hass, username):
            username = f"{base}-{counter}"
            counter += 1
        name = f"{prefix} {label}" + (f" {index}" if total > 1 else "")
        password = access.generate_password()
        user = await access.async_create_guest(
            self.hass,
            name=name,
            username=username,
            password=password,
            group_id=info["group_id"],
            local_only=bool(settings[CONF_LOCAL_ONLY]),
        )
        info["created"].append({"user_id": user.id, "username": username, "index": index})
        return {"name": name, "username": username, "password": password}

    async def _remove_created(self, info: dict[str, Any], rec: dict[str, Any]) -> None:
        try:
            await access.async_remove_guest(self.hass, rec["user_id"])
        except access.AccessError as err:
            _LOGGER.error("Not removing %s: %s", rec["username"], err)
        info["created"] = [r for r in info["created"] if r is not rec]

    async def _remove_invited(self, info: dict[str, Any], rec: dict[str, Any]) -> None:
        try:
            await access.async_remove_guest(self.hass, rec["user_id"])
        except access.AccessError as err:
            _LOGGER.error("Not removing %s: %s", rec["username"], err)
        info["invited"] = [r for r in info["invited"] if r is not rec]

    async def _deactivate(self, sid: str, sub: ConfigSubentry | None) -> None:
        """Remove everything that gives access, but keep the stay and its group."""
        info = self.data["stays"].get(sid)
        if info is None:
            return
        for rec in list(info["created"]):
            await self._remove_created(info, rec)
        for rec in list(info["invited"]):
            await self._remove_invited(info, rec)
        info["invite_sent_to"] = None
        info["mail_attempts"] = 0
        for user_id, backup in list(info["attached"].items()):
            await access.async_restore_user(self.hass, user_id, backup)
            info["attached"].pop(user_id, None)
        await self._release_locks(info)
        info["status"] = STATUS_UPCOMING
        self._dismiss(sid)

    async def _teardown(self, sid: str, *, remove_subentry: bool) -> None:
        """The stay is over (or gone): delete logins, restore users, wipe codes, drop the group."""
        info = self.data["stays"].get(sid)
        if info is not None:
            await self._deactivate(sid, None)
            if info.get("group_id"):
                access.async_remove_group(self.hass, info["group_id"])
            self.data["stays"].pop(sid, None)
        self._fresh.pop(sid, None)
        if remove_subentry and sid in self.entry.subentries:
            self.hass.config_entries.async_remove_subentry(self.entry, sid)

    # --- door codes ---------------------------------------------------------------------------

    def _allocate_slot(self, settings: dict[str, Any], sid_info: dict[str, Any]) -> int | None:
        used = {
            info["slot"]
            for info in self.data["stays"].values()
            if info is not sid_info and info["slot"] is not None
        } | {item["slot"] for item in self.data["pending_clears"]}
        first = int(settings[CONF_SLOT_FIRST])
        for slot in range(first, first + int(settings[CONF_SLOT_COUNT])):
            if slot not in used:
                return slot
        return None

    async def _sync_locks(
        self, sub: ConfigSubentry, info: dict[str, Any], settings: dict[str, Any]
    ) -> tuple[bool, bool]:
        """Write the stay's PIN to every configured lock. Returns (retry, code_changed)."""
        wanted_locks = list(settings[CONF_LOCKS])
        retry = False
        changed = False
        if not wanted_locks:
            if info["locks"]:
                retry |= await self._release_locks(info)
            return retry, changed

        if info["slot"] is None:
            info["slot"] = self._allocate_slot(settings, info)
            if info["slot"] is None:
                _LOGGER.error("No free lock slot for %s: widen the slot range", sub.title)
                return False, False

        manual = str(self.stay_value(sub, ST_PIN) or "").strip()
        pin = manual or info["pin"]
        if not pin:
            taken = {i["pin"] for i in self.data["stays"].values() if i["pin"]}
            phone = sub.data.get(ST_PHONE)
            if settings[CONF_PIN_MODE] == PIN_MODE_PHONE and phone and phone not in taken:
                pin = str(phone)
            else:
                pin = locks.generate_pin(settings[CONF_PIN_LENGTH], taken)
        if pin != info["pin"]:
            info["pin"] = pin
            changed = True

        name = f"{settings[CONF_USER_PREFIX]} {guest_label(dict(sub.data))}"
        for lock in wanted_locks:
            if info["locks"].get(lock) == pin:
                continue
            try:
                await locks.async_set_code(self.hass, settings, lock, info["slot"], pin, name)
            except locks.LockError as err:
                _LOGGER.warning("Door code for %s not written to %s: %s", sub.title, lock, err)
                retry = True
            else:
                info["locks"][lock] = pin
                changed = True
        for lock in [lk for lk in info["locks"] if lk not in wanted_locks]:
            retry |= await self._clear_lock(lock, info["slot"])
            info["locks"].pop(lock, None)
        return retry, changed

    async def _clear_lock(self, lock: str, slot: int) -> bool:
        """Wipe a code. If the lock is unreachable it is queued and retried. Returns retry."""
        try:
            await locks.async_clear_code(self.hass, self.settings, lock, slot)
        except locks.LockError as err:
            _LOGGER.warning("Door code in slot %s not removed from %s yet: %s", slot, lock, err)
            item = {"lock": lock, "slot": slot}
            if item not in self.data["pending_clears"]:
                self.data["pending_clears"].append(item)
            return True
        return False

    async def _release_locks(self, info: dict[str, Any]) -> bool:
        retry = False
        if info["slot"] is not None:
            for lock in list(info["locks"]):
                retry |= await self._clear_lock(lock, info["slot"])
        info["locks"] = {}
        info["slot"] = None
        info["pin"] = None
        return retry

    async def _retry_pending_clears(self) -> bool:
        remaining = []
        for item in self.data["pending_clears"]:
            try:
                await locks.async_clear_code(self.hass, self.settings, item["lock"], item["slot"])
            except locks.LockError:
                remaining.append(item)
        self.data["pending_clears"] = remaining
        return bool(remaining)

    # --- invitations --------------------------------------------------------------------------

    def find_invite(self, token: str) -> str | None:
        """The stay an invitation link belongs to (compared in constant time)."""
        wanted = token.encode()
        found = None
        for sid in self.stays():
            stored = (self.data["stays"].get(sid) or {}).get("invite_token")
            if stored and hmac.compare_digest(stored.encode(), wanted):
                found = sid
        return found

    def invite_link(self, info: dict[str, Any]) -> str | None:
        """The full link to give a guest (the address Home Assistant can be reached on)."""
        token = info.get("invite_token")
        if not token:
            return None
        try:
            base = get_url(self.hass, prefer_external=True, allow_cloud=True, allow_internal=True)
        except NoURLAvailableError:
            base = ""
        return f"{base}{INVITE_PATH}/{token}"

    def invite_status(self, sid: str) -> dict[str, Any]:
        """Whether a guest can create logins on this stay's invitation page right now."""
        sub = self.stays().get(sid)
        info = self.data["stays"].get(sid)
        window = self.window(sub) if sub else None
        limit = int(self.stay_value(sub, ST_INVITE_MAX)) if sub else 0
        used = len(info["invited"]) if info else 0
        now = self._now()
        if sub is None or info is None or window is None or limit <= 0 or now >= window[1]:
            state = "off"
        elif (
            now < window[0]
            or not info["group_id"]
            or not access.group_exists(self.hass, info["group_id"])
        ):
            state = "not_yet"
        elif used >= limit:
            state = "full"
        else:
            state = "open"
        return {
            "state": state,
            "begins": window[0] if window else None,
            "ends": window[1] if window else None,
            "remaining": max(limit - used, 0),
        }

    async def async_register_invited(
        self, sid: str, username: str, password: str, password2: str
    ) -> dict[str, Any]:
        """A guest creates one more login for their own stay. Raises InviteError if refused."""
        username = username.strip().lower()
        if not _USERNAME_RE.match(username):
            raise InviteError("username")
        if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
            raise InviteError("password_short")
        if password != password2:
            raise InviteError("password_mismatch")
        async with self._run_lock:
            status = self.invite_status(sid)
            if status["state"] in ("off", "full"):
                raise InviteError(status["state"])
            if status["state"] != "open":
                raise InviteError("closed")
            if access.username_taken(self.hass, username):
                raise InviteError("taken")
            sub = self.stays()[sid]
            info = self.data["stays"][sid]
            settings = self.settings
            prefix = str(settings[CONF_USER_PREFIX]).strip() or "Airbnb"
            try:
                user = await access.async_create_guest(
                    self.hass,
                    name=f"{prefix} {guest_label(dict(sub.data))} ({username})",
                    username=username,
                    password=password,
                    group_id=info["group_id"],
                    local_only=bool(settings[CONF_LOCAL_ONLY]),
                )
            except access.AccessError as err:
                _LOGGER.warning("Invitation login for %s refused: %s", sub.title, err)
                raise InviteError("closed") from err
            info["invited"].append({"user_id": user.id, "username": username})
            if dashboards := list(self.stay_value(sub, ST_DASHBOARDS)):
                await access.async_apply_panels(self.hass, user.id, dashboards)
            await self._store.async_save(self.data)
        for listener in list(self.listeners):
            listener()
        return {"username": username, "local_only": bool(settings[CONF_LOCAL_ONLY])}

    async def _send_invite(
        self, sub: ConfigSubentry, info: dict[str, Any], settings: dict[str, Any]
    ) -> bool:
        """Mail the invitation link to the guest's address. Returns True if it should be retried."""
        address = str(self.stay_value(sub, ST_EMAIL) or "").strip()
        if (
            not address
            or not settings[CONF_SEND_MAIL]
            or int(self.stay_value(sub, ST_INVITE_MAX)) <= 0
            or info["invite_sent_to"] == address
            or info["mail_attempts"] >= MAIL_ATTEMPTS
        ):
            return False
        link = self.invite_link(info)
        window = self.window(sub)
        if not mail.available(self.hass) or link is None or not link.startswith("http"):
            _LOGGER.warning(
                "Invitation for %s not mailed: set up the SMTP integration and a web address "
                "for Home Assistant (Settings → System → Network)",
                sub.title,
            )
            return False
        if window is None:
            return False
        local = "da" if str(self.hass.config.language).startswith("da") else "en"
        other = "en" if local == "da" else "da"
        fields = {
            "begin": dt_util.as_local(window[0]).strftime("%d/%m %H:%M"),
            "end": dt_util.as_local(window[1]).strftime("%d/%m %H:%M"),
            "url": link,
            "n": int(self.stay_value(sub, ST_INVITE_MAX)),
        }
        body = "\n\n---\n\n".join(_MAIL[lang].format(**fields) for lang in (local, other))
        try:
            await mail.async_send(self.hass, address, MAIL_SUBJECT, body)
        except mail.MailError as err:
            info["mail_attempts"] += 1
            _LOGGER.warning("Invitation for %s not mailed: %s", sub.title, err)
            return info["mail_attempts"] < MAIL_ATTEMPTS
        info["invite_sent_to"] = address
        info["mail_attempts"] = 0
        return False

    async def async_resend_invite(self, sid: str) -> None:
        """Mail the invitation again (the button on the stay)."""
        async with self._run_lock:
            sub = self.stays().get(sid)
            info = self.data["stays"].get(sid)
            if sub is None or info is None or info["status"] != STATUS_ACTIVE:
                return
            info["invite_sent_to"] = None
            info["mail_attempts"] = 0
            await self._send_invite(sub, info, self.settings)
            await self._store.async_save(self.data)
        for listener in list(self.listeners):
            listener()

    # --- credentials --------------------------------------------------------------------------

    async def async_reset_credentials(self, sid: str) -> None:
        """New passwords and a new door code for a running stay (old sessions are signed out)."""
        async with self._run_lock:
            sub = self.stays().get(sid)
            info = self.data["stays"].get(sid)
            if sub is None or info is None or info["status"] != STATUS_ACTIVE:
                return
            fresh = []
            for rec in info["created"]:
                user = await self.hass.auth.async_get_user(rec["user_id"])
                if user is None:
                    continue
                password = access.generate_password()
                await access.async_change_password(self.hass, rec["username"], password)
                for token in list(user.refresh_tokens.values()):
                    self.hass.auth.async_remove_refresh_token(token)
                fresh.append({"name": user.name, "username": rec["username"], "password": password})
            # logins made on the invitation page have passwords only their owners know: delete
            # them, so nobody stays signed in; the guest can create new ones with the new link
            for rec in list(info["invited"]):
                await self._remove_invited(info, rec)
            if not str(self.stay_value(sub, ST_PIN) or "").strip():
                info["pin"] = None
            _, _ = await self._sync_locks(sub, info, self.settings)
            # the old invitation link stops working; the guest gets a new one
            info["invite_token"] = secrets.token_urlsafe(24)
            info["invite_sent_to"] = None
            info["mail_attempts"] = 0
            await self._send_invite(sub, info, self.settings)
            await self._announce(sub, info, self.settings, fresh)
            await self._store.async_save(self.data)
        for listener in list(self.listeners):
            listener()

    # --- messages -----------------------------------------------------------------------------

    def _dismiss(self, sid: str) -> None:
        from homeassistant.components import persistent_notification  # noqa: PLC0415

        persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_{sid}")

    async def _announce(
        self,
        sub: ConfigSubentry,
        info: dict[str, Any],
        settings: dict[str, Any],
        fresh: list[dict[str, str]],
    ) -> None:
        """Send the host the logins and the door code (the only time passwords are visible).

        Every signed-in user, guests too, can read Home Assistant's notifications, so the
        secrets go to the notify service only and the notification just says what happened.
        """
        from homeassistant.components import persistent_notification  # noqa: PLC0415

        text = _TEXT["da" if str(self.hass.config.language).startswith("da") else "en"]
        window = self.window(sub)
        lines = []
        period: dict[str, str] = {}
        if window:
            period = {
                "start": dt_util.as_local(window[0]).strftime("%d/%m %H:%M"),
                "end": dt_util.as_local(window[1]).strftime("%d/%m %H:%M"),
            }
            lines.append(text["period"].format(**period))
        lines += [text["login"].format(**item) for item in fresh]
        if not fresh and not info["created"]:
            lines.append(text["no_login"])
        if info["pin"] and settings[CONF_LOCKS]:
            done = [lk for lk in settings[CONF_LOCKS] if info["locks"].get(lk) == info["pin"]]
            waiting = [lk for lk in settings[CONF_LOCKS] if lk not in done]
            if done:
                lines.append(
                    text["pin"].format(pin=info["pin"], slot=info["slot"], locks=", ".join(done))
                )
            if waiting:
                lines.append(text["pin_pending"].format(pin=info["pin"], locks=", ".join(waiting)))
        invite_max = int(self.stay_value(sub, ST_INVITE_MAX))
        if invite_max > 0 and (link := self.invite_link(info)):
            lines.append(text["invite"].format(n=invite_max, url=link))
            address = str(self.stay_value(sub, ST_EMAIL) or "").strip()
            if address and info["invite_sent_to"] == address:
                lines.append(text["invite_mailed"].format(email=address))
            elif address and info["mail_attempts"] >= MAIL_ATTEMPTS:
                lines.append(text["invite_failed"].format(email=address))
        lines.append(text["reset"])
        title = text["title"].format(stay=sub.title)
        message = "\n\n".join(lines)
        target = str(settings[CONF_NOTIFY] or "").strip()
        domain, _, service = target.partition(".")
        outcome = "not_sent"
        if (
            service
            and domain != "persistent_notification"
            and service != "persistent_notification"
            and self.hass.services.has_service(domain, service)
        ):
            try:
                await self.hass.services.async_call(
                    domain, service, {"title": title, "message": message}, blocking=True
                )
                outcome = "sent"
            except Exception as err:
                _LOGGER.warning("Could not send credentials via %s: %s", target, err)
        public = [text["period"].format(**period)] if period else []
        public.append(text[outcome])
        persistent_notification.async_create(
            self.hass,
            "\n\n".join(public),
            title=title,
            notification_id=f"{DOMAIN}_{sub.subentry_id}",
        )

    # --- timing -------------------------------------------------------------------------------

    def _schedule_boundary(self, now: datetime) -> None:
        """Wake up exactly when the next access window opens or closes."""
        if self._boundary:
            self._boundary()
            self._boundary = None
        upcoming = []
        for sub in self.stays().values():
            window = self.window(sub)
            if window:
                upcoming += [t for t in window if t > now]
        if not upcoming or self._stopped:
            return

        @callback
        def _wake(_when: datetime) -> None:
            self._boundary = None
            self.async_request_reconcile()

        self._boundary = async_track_point_in_utc_time(
            self.hass, _wake, min(upcoming) + timedelta(seconds=1)
        )

    # --- for the entities ---------------------------------------------------------------------

    def summary(self, sid: str) -> dict[str, Any]:
        """Facts about a stay that are safe to show (never passwords or codes)."""
        sub = self.stays().get(sid)
        info = self.info(sid)
        window = self.window(sub) if sub else None
        return {
            "status": info["status"],
            "begins": window[0] if window else None,
            "ends": window[1] if window else None,
            "group": self._group_name(sub) if sub else None,
            "guests": [rec["username"] for rec in info["created"]],
            "invited": [rec["username"] for rec in info["invited"]],
            "invite_mailed": bool(info["invite_sent_to"]),
            "attached_users": list(info["attached"]),
            "lock_slot": info["slot"],
            "locks": list(info["locks"]),
        }
