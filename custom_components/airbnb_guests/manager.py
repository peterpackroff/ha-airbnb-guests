"""The engine: turns bookings into stay groups, guest logins and lock codes, and tears them down."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import secrets
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from types import MappingProxyType
from typing import Any

from homeassistant.components.calendar.const import DATA_COMPONENT as CALENDAR_DATA
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_call_later,
    async_track_time_interval,
)
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from . import access, guard, locks, mail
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
    CONF_SEND_MAIL,
    CONF_SLOT_COUNT,
    CONF_SLOT_FIRST,
    CONF_START_OFFSET,
    CONF_USER_PREFIX,
    DEFAULTS,
    DISMISSED_KEEP,
    DOMAIN,
    INVITE_PATH,
    MAIL_ATTEMPTS,
    MISSING_SYNCS_BEFORE_REMOVAL,
    MISSING_TIME_BEFORE_REMOVAL,
    POLL_INTERVAL,
    REGISTRY_DELAY,
    RETRY_DELAY,
    RETRY_MAX,
    SHARED_NOTIFY,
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
    STOP_WAIT,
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

NOTE_PENDING_CLEARS = f"{DOMAIN}_pending_clears"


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
        "invite_http": (
            "Warning: this link is not encrypted (http), so the passwords typed on the page "
            "can be read on the network. Give Home Assistant an https address under "
            "Settings → System → Network."
        ),
        "invite_mailed": "The invitation was mailed to {email}.",
        "invite_failed": "The invitation could not be mailed to {email}. Send the link yourself.",
        "sent": "Logins, door code and invitation link were sent to your notify service.",
        "not_sent": (
            "Logins, door code and invitation link are not shown here, because guests can read "
            "this. Choose a notify service under Configure → Messages: new logins and the "
            "door code are then sent there."
        ),
        "send_failed": (
            "Logins, door code and invitation link could not be sent to {target}. "
            "Trying again. New passwords are sent when it works."
        ),
        "send_shared": (
            "Logins, door code and invitation link were not sent: {target} can reach other "
            "people than you. Choose the notify service of your own phone under "
            "Configure → Messages: new logins and the door code are then sent there."
        ),
        "missing_title": "Airbnb guests: booking gone from the calendar",
        "missing_empty": (
            "The booking for {stay} is no longer in the calendar, and the calendar is empty. "
            "That can be an error in the calendar, so the guests keep their access while the "
            "calendar is empty. If the booking was cancelled, delete the stay to remove the "
            "access now."
        ),
        "missing_gone": (
            "The booking for {stay} is no longer in the calendar. The guests keep their access "
            "until the booking has been gone for 24 hours. Delete the stay to remove the "
            "access now."
        ),
        "pending_title": "Airbnb guests: door codes not removed",
        "pending": (
            "These door codes could not be removed:\n\n{items}\n\n"
            "Airbnb Guests tries again when it is set up or enabled again. "
            "Until then, delete the codes on the lock yourself."
        ),
        "pending_item": "- {lock}, code slot {slot}",
    },
    "da": {
        "title": "Airbnb-gæster: {stay}",
        "period": "Adgang: {start} – {end}",
        "login": "Login til {name}: brugernavn `{username}`, adgangskode `{password}`",
        "pin": "Dørkode: `{pin}` (låseplads {slot}) på {locks}",
        "pin_pending": "Dørkoden `{pin}` kunne endnu ikke skrives til: {locks}. Prøver igen.",
        "no_login": "Der blev ikke oprettet nogen gæstelogin til dette ophold.",
        "reset": "Brug knappen *Nulstil adgangskoder* på opholdets enhed for at udstede nye.",
        "invite": (
            "Invitationslink (gæsten kan selv oprette op til {n} brugere mere, "
            "kun under opholdet): {url}"
        ),
        "invite_http": (
            "Advarsel: linket er ikke krypteret (http), så de adgangskoder, der skrives på "
            "siden, kan læses på netværket. Giv Home Assistant en https-adresse under "
            "Settings → System → Network."
        ),
        "invite_mailed": "Invitationen blev sendt på mail til {email}.",
        "invite_failed": "Invitationen kunne ikke sendes på mail til {email}. Send linket selv.",
        "sent": "Logins, dørkode og invitationslink er sendt til din notify-tjeneste.",
        "not_sent": (
            "Logins, dørkode og invitationslink vises ikke her, fordi gæster kan læse det. "
            "Vælg en notify-tjeneste under Configure → Messages: så sendes nye logins og "
            "dørkoden dertil."
        ),
        "send_failed": (
            "Logins, dørkode og invitationslink kunne ikke sendes til {target}. "
            "Prøver igen. Der sendes nye adgangskoder, når det lykkes."
        ),
        "send_shared": (
            "Logins, dørkode og invitationslink blev ikke sendt: {target} kan nå andre end dig. "
            "Vælg notify-tjenesten til din egen telefon under Configure → Messages: så sendes "
            "nye logins og dørkoden dertil."
        ),
        "missing_title": "Airbnb-gæster: booking væk fra kalenderen",
        "missing_empty": (
            "Bookingen for {stay} står ikke længere i kalenderen, og kalenderen er tom. "
            "Det kan være en fejl i kalenderen, så gæsterne beholder adgangen, så længe "
            "kalenderen er tom. Er bookingen aflyst, så slet opholdet for at fjerne adgangen nu."
        ),
        "missing_gone": (
            "Bookingen for {stay} står ikke længere i kalenderen. Gæsterne beholder adgangen, "
            "indtil bookingen har været væk i 24 timer. Slet opholdet for at fjerne "
            "adgangen nu."
        ),
        "pending_title": "Airbnb-gæster: dørkoder ikke fjernet",
        "pending": (
            "Disse dørkoder kunne ikke fjernes:\n\n{items}\n\n"
            "Airbnb Guests prøver igen, når den sættes op eller slås til igen. "
            "Slet indtil da selv koderne på låsen."
        ),
        "pending_item": "- {lock}, kodeplads {slot}",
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
        "pin_random": False,
        "locks": {},
        "missing": 0,
        "missing_since": None,
        "missing_counted": None,
        "missing_notified": False,
        "uid": None,
        "source": None,
        "invite_token": None,
        "invited": [],
        "invite_sent_to": None,
        "mail_attempts": 0,
        "unsent": False,
    }


def retry_delay(failures: int) -> int:
    """Seconds to wait before the next try: 1 minute, then double each time, at most an hour."""
    return min(RETRY_DELAY * 2 ** max(failures - 1, 0), RETRY_MAX)


def repair_double_attached(stays: dict[str, dict[str, Any]]) -> None:
    """A user may be attached to one stay only (older versions allowed two at once).

    The stay that holds the user's real groups keeps the user. The other one took its copy
    while the user already sat in a stay group, so restoring from it would give wrong rights.
    """
    holders: dict[str, list[dict[str, Any]]] = {}
    for info in stays.values():
        for user_id in info.get("attached", {}):
            holders.setdefault(user_id, []).append(info)
    for user_id, infos in holders.items():
        if len(infos) < 2:
            continue

        def real(info: dict[str, Any], user_id: str = user_id) -> bool:
            groups = info["attached"][user_id].get("group_ids", [])
            return not any(str(group).startswith(f"{DOMAIN}_") for group in groups)

        keeper = next((info for info in infos if real(info)), infos[0])
        for info in infos:
            if info is not keeper:
                info["attached"].pop(user_id, None)


class GuestManager:
    """Owns all state for one Airbnb Guests config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, DOMAIN, private=True)
        self.data: dict[str, Any] = {
            "stays": {},
            "pending_clears": [],
            "dismissed": [],
            "dismissed_at": {},
        }
        self._saved: str | None = None  # what is on disk, to skip writes that change nothing
        self._run_lock = asyncio.Lock()
        self._dirty = False
        self._debounce: CALLBACK_TYPE | None = None
        self._debounce_at: float | None = None
        self._rights_debounce: CALLBACK_TYPE | None = None
        self._boundary: CALLBACK_TYPE | None = None
        self._unsubs: list[CALLBACK_TYPE] = []
        self._calendar_ok = False
        self.listeners: list[Callable[[], None]] = []
        self._stopped = False
        # lock entity -> (failures in a row, do not try again before)
        self._lock_backoff: dict[str, tuple[int, datetime]] = {}
        # stay -> the same, for the message to the owner that could not be sent
        self._send_backoff: dict[str, tuple[int, datetime]] = {}
        self._failures = 0  # passes in a row in which something else asked for a retry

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
            ids.update(self._members(info))
        return ids

    @staticmethod
    def _members(info: dict[str, Any]) -> list[str]:
        return (
            [rec["user_id"] for rec in info["created"]]
            + [rec["user_id"] for rec in info["invited"]]
            + list(info["attached"])
        )

    def stay_of_group(self, group_id: str) -> ConfigSubentry | None:
        """The stay a permission group belongs to."""
        for sid, info in self.data["stays"].items():
            if info.get("group_id") == group_id:
                return self.stays().get(sid)
        return None

    @staticmethod
    def _ref(sub: ConfigSubentry | None) -> str:
        """How a stay is named in the log: by its dates, never by the guest's name."""
        if sub is not None:
            start = dt_util.parse_datetime(str(sub.data.get("start") or ""))
            end = dt_util.parse_datetime(str(sub.data.get("end") or ""))
            if start is not None and end is not None:
                return f"the stay {start:%d/%m}–{end:%d/%m}"
        return "a stay"

    # --- lifecycle ----------------------------------------------------------------------------

    async def async_load(self) -> None:
        stored = await self._store.async_load()
        if isinstance(stored, dict):
            self.data["stays"] = stored.get("stays", {})
            self.data["pending_clears"] = stored.get("pending_clears", [])
            self.data["dismissed"] = list(stored.get("dismissed", []))
            self.data["dismissed_at"] = dict(stored.get("dismissed_at", {}))
            for info in self.data["stays"].values():
                for key, value in _new_info().items():
                    info.setdefault(key, value)
            repair_double_attached(self.data["stays"])

    async def _save(self) -> None:
        """Write the state to disk, unless it is what is there already."""
        snapshot = json.dumps(self.data, sort_keys=True, default=str)
        if snapshot == self._saved:
            return
        await self._store.async_save(self.data)
        self._saved = snapshot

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
        self._unsubs.append(hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, self._ha_stopping))
        self._unsubs.append(
            async_track_time_interval(hass, self._poll, POLL_INTERVAL, name="Airbnb Guests poll")
        )
        if (cancel := async_at_started(hass, self._started)) is not None:
            self._unsubs.append(cancel)

    @callback
    def _started(self, _hass: HomeAssistant) -> None:
        self.async_request_reconcile()

    @callback
    def _cancel_timers(self) -> None:
        for name in ("_debounce", "_rights_debounce", "_boundary"):
            if (cancel := getattr(self, name)) is not None:
                cancel()
                setattr(self, name, None)
        self._debounce_at = None

    async def _wait_idle(self) -> None:
        """Let a pass that is running finish its current work."""
        try:
            async with asyncio.timeout(STOP_WAIT):
                async with self._run_lock:
                    pass
        except TimeoutError:
            _LOGGER.warning("Airbnb Guests was still working after %s seconds", STOP_WAIT)

    async def _ha_stopping(self, _event: Event) -> None:
        """Home Assistant is shutting down: start nothing new and let running work finish.

        Every login and code is saved the moment it is made, so nothing is lost even if
        Home Assistant does not wait this long.
        """
        self._stopped = True
        self._cancel_timers()
        await self._wait_idle()

    async def async_stop(self) -> None:
        """Stop listening. Guest logins and lock codes are left alone (a reload must not wipe them)."""
        self._stopped = True
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._cancel_timers()
        await self._wait_idle()

    async def async_remove_access(self) -> None:
        """The integration was disabled: nothing would end the access any more, so end it now.

        The stays and their settings are kept, so access is created again (with new
        passwords and a new code) when the integration is enabled.
        """
        async with self._run_lock:
            self._lock_backoff.clear()
            for sid in list(self.data["stays"]):
                try:
                    await self._deactivate(sid)
                except Exception:
                    _LOGGER.exception("Could not remove the access of a stay")
            await self._retry_pending_clears(self._now())
            await self._save()
        self._tell_pending_clears()

    async def async_teardown_all(self) -> None:
        """Remove every login, group and lock code this integration made (entry deleted)."""
        async with self._run_lock:
            self._lock_backoff.clear()
            for sid in list(self.data["stays"]):
                try:
                    await self._teardown(sid, remove_subentry=False)
                except Exception:
                    _LOGGER.exception("Could not remove everything of a stay")
                    if (left := self.data["stays"].get(sid)) is not None:
                        left["source"] = None  # so a new install does not take it as dismissed
            await self._retry_pending_clears(self._now())
            self.data["dismissed"] = []
            self.data["dismissed_at"] = {}
            if self.data["pending_clears"] or self.data["stays"]:
                # A code is still on a lock. Keep the list: a new install goes on trying.
                await self._save()
            else:
                await self._store.async_remove()
        self._tell_pending_clears()

    # --- triggers -----------------------------------------------------------------------------

    @callback
    def async_request_reconcile(self, delay: float = 0) -> None:
        """Run a reconcile pass soon. Requests collapse into one; the earliest time wins."""
        if self._stopped:
            return
        due = self.hass.loop.time() + delay
        if self._debounce is not None:
            if self._debounce_at is not None and self._debounce_at <= due:
                return
            self._debounce()

        @callback
        def _fire(_now: datetime) -> None:
            self._debounce = None
            self._debounce_at = None
            if self._stopped:
                return
            # A normal task, not a background one: Home Assistant cancels background tasks
            # the moment it starts to shut down, in the middle of whatever they are doing.
            self.entry.async_create_task(
                self.hass, self.async_reconcile(), "airbnb_guests_reconcile"
            )

        self._debounce_at = due
        self._debounce = async_call_later(self.hass, delay, _fire)

    @callback
    def _poll(self, _now: datetime) -> None:
        self.async_request_reconcile()

    @callback
    def _registry_changed(self, _event: Event) -> None:
        """A device, entity or area changed: only the groups' rights can be affected."""
        if self._stopped or not self.data["stays"] or self._rights_debounce is not None:
            return
        self._rights_debounce = async_call_later(self.hass, REGISTRY_DELAY, self._refresh_rights)

    @callback
    def _refresh_rights(self, _now: datetime | None = None) -> None:
        """Bring every stay group's rights in line with the areas. Nothing is read or written
        elsewhere: no calendar, no lock, and the auth store only if a group really changed."""
        self._rights_debounce = None
        if self._stopped:
            return
        try:
            for sid, sub in self.stays().items():
                info = self.data["stays"].get(sid)
                if info and info["group_id"] and access.group_exists(self.hass, info["group_id"]):
                    access.async_ensure_group(
                        self.hass, info["group_id"], self._group_name(sub), self._entity_ids(sub)
                    )
        except Exception:
            _LOGGER.exception("Airbnb Guests could not update the groups' rights")
        self._notify()

    @callback
    def _user_changed(self, event: Event) -> None:
        if event.data.get("user_id") in self.managed_user_ids():
            self.async_request_reconcile(delay=1)

    @callback
    def _notify(self) -> None:
        for listener in list(self.listeners):
            listener()

    # --- the pass -----------------------------------------------------------------------------

    async def async_refresh(self) -> None:
        """The owner asked for it: try everything now, also locks that are being rested."""
        self._lock_backoff.clear()
        self._send_backoff.clear()
        self._failures = 0
        await self.async_reconcile()

    async def async_reconcile(self) -> None:
        """Bring HA in line with the calendar and the stay settings. Safe to run any time."""
        if self._stopped:
            return
        if self._run_lock.locked():
            # Whoever is working is told to go round again; wait so callers can rely on the
            # result. If the worker was not a pass (a reset, an invitation), nobody went
            # round, so the pass is run here: a request is never dropped.
            self._dirty = True
            async with self._run_lock:
                if self._dirty and not self._stopped:
                    await self._run_passes()
        else:
            async with self._run_lock:
                await self._run_passes()
        self._notify()

    async def _run_passes(self) -> None:
        for _ in range(3):
            self._dirty = False
            try:
                await self._reconcile_once()
            except Exception:
                _LOGGER.exception("Airbnb Guests reconcile failed")
                self._failures += 1
                self.async_request_reconcile(delay=retry_delay(self._failures))
                return
            if not self._dirty or self._stopped:
                return
        # still being asked: go round again shortly instead of forgetting the request
        self.async_request_reconcile(delay=1)

    def _now(self) -> datetime:
        return dt_util.utcnow()

    async def _reconcile_once(self) -> None:
        """One pass. Every stay is handled on its own: an error in one never stops the
        others, and what was done is always saved."""
        now = self._now()
        settings = self.settings
        failed = False
        guard.async_refresh(self.hass)  # commands that other integrations added since

        # Stays deleted in the UI go first: a booking that is still in the calendar must not
        # be created again by the sync below.
        for sid in [sid for sid in self.data["stays"] if sid not in self.stays()]:
            info = self.data["stays"][sid]
            if info.get("source") == SOURCE_CALENDAR and info.get("uid"):
                self._remember_dismissed(info["uid"], now)
            try:
                await self._teardown(sid, remove_subentry=False)
            except Exception:
                _LOGGER.exception("Airbnb Guests could not remove a deleted stay")
                failed = True
        gone: set[str] = set()
        try:
            gone = await self._sync_calendar(now, settings)
        except Exception:
            _LOGGER.exception("Airbnb Guests could not apply the calendar")
            failed = True
        try:
            await self._retry_pending_clears(now)
        except Exception:
            _LOGGER.exception("Airbnb Guests could not retry the door codes to remove")
            failed = True
        for sid, sub in self.stays().items():
            if self._stopped:
                break
            try:
                failed |= await self._reconcile_stay(sid, sub, settings, now, sid in gone)
            except Exception:
                _LOGGER.exception("Airbnb Guests could not handle %s", self._ref(sub))
                failed = True
        try:
            await self._save()
        except Exception:
            _LOGGER.exception("Airbnb Guests could not save its state")
            failed = True
        self._schedule_boundary(now)
        self._schedule_retry(now, settings, failed)

    def _schedule_retry(self, now: datetime, settings: dict[str, Any], failed: bool) -> None:
        """Come back for what did not work: later and later, and only for what failed."""
        pending = {item["lock"] for item in self.data["pending_clears"]}
        for info in self.data["stays"].values():
            if info["status"] == STATUS_ACTIVE and info["pin"]:
                pending.update(
                    lock for lock in settings[CONF_LOCKS] if info["locks"].get(lock) != info["pin"]
                )
        self._lock_backoff = {
            lock: state for lock, state in self._lock_backoff.items() if lock in pending
        }
        self._send_backoff = {
            sid: state
            for sid, state in self._send_backoff.items()
            if (self.data["stays"].get(sid) or {}).get("unsent")
        }
        waiting = [*self._lock_backoff.values(), *self._send_backoff.values()]
        delays = [max((until - now).total_seconds(), 1) for _, until in waiting]
        if failed:
            self._failures += 1
            delays.append(retry_delay(self._failures))
        else:
            self._failures = 0
        if delays:
            self.async_request_reconcile(delay=min(delays))

    # --- resting a lock that does not answer --------------------------------------------------

    def _lock_ready(self, lock: str, now: datetime) -> bool:
        state = self._lock_backoff.get(lock)
        return state is None or now >= state[1]

    def _lock_failed(self, lock: str, now: datetime) -> None:
        failures = self._lock_backoff.get(lock, (0, now))[0] + 1
        self._lock_backoff[lock] = (failures, now + timedelta(seconds=retry_delay(failures)))

    def _lock_ok(self, lock: str) -> None:
        self._lock_backoff.pop(lock, None)

    # --- calendar -----------------------------------------------------------------------------

    def _remember_dismissed(self, uid: str, now: datetime) -> None:
        if uid not in self.data["dismissed"]:
            self.data["dismissed"].append(uid)
        self.data["dismissed_at"][uid] = now.date().isoformat()

    def _forget_dismissed(self, found: dict[str, StayEvent], now: datetime) -> None:
        """Forget deleted bookings that have not been in the calendar for a long time.

        One bad calendar read must not bring a deleted stay back, so a booking is not
        forgotten the first time it is missing, only after DISMISSED_KEEP without it.
        """
        today = now.date()
        seen: dict[str, str] = self.data["dismissed_at"]
        keep = []
        for uid in self.data["dismissed"]:
            last = None
            try:
                last = date.fromisoformat(seen.get(uid, ""))
            except ValueError:
                pass
            if uid in found or last is None:
                last = today
            if today - last >= DISMISSED_KEEP:
                seen.pop(uid, None)
                continue
            if seen.get(uid) != last.isoformat():
                seen[uid] = last.isoformat()
            keep.append(uid)
        self.data["dismissed"] = keep
        for uid in [uid for uid in seen if uid not in keep]:
            seen.pop(uid, None)

    @staticmethod
    def _count_miss(info: dict[str, Any], now: datetime) -> None:
        """Count that a booking was not in the calendar: at most once per poll interval,
        however many passes run in that time."""
        last = dt_util.parse_datetime(info["missing_counted"] or "")
        if last is not None and now - last < POLL_INTERVAL - timedelta(minutes=1):
            return
        info["missing"] += 1
        info["missing_counted"] = now.isoformat()
        if not info["missing_since"]:
            info["missing_since"] = now.isoformat()

    async def _sync_calendar(self, now: datetime, settings: dict[str, Any]) -> set[str]:
        """Create and update stays from the calendar.

        Returns the stays whose booking is really gone: missing from enough reads, for long
        enough, and not just because the whole calendar came back empty.
        """
        entity_id = settings[CONF_CALENDAR]
        self._calendar_ok = False
        if not entity_id:
            return set()
        component = self.hass.data.get(CALENDAR_DATA)
        entity = component.get_entity(entity_id) if component else None
        if entity is None:
            _LOGGER.warning("Calendar %s is not available yet", entity_id)
            return set()
        try:
            events = await entity.async_get_events(
                self.hass,
                now - timedelta(days=7),
                now + timedelta(days=int(settings[CONF_LOOKAHEAD_DAYS])),
            )
        except Exception as err:
            _LOGGER.warning("Could not read calendar %s: %s", entity_id, err)
            return set()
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
        active = {
            sid for sid, info in self.data["stays"].items() if info["status"] == STATUS_ACTIVE
        }
        # a blank feed while guests are in the house can be a glitch, not a cancellation
        feed_looks_empty = not found and bool(active)
        self._forget_dismissed(found, now)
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
            info = self.data["stays"].setdefault(sub.subentry_id, _new_info())
            info.update(missing=0, missing_since=None, missing_counted=None)
            if info["missing_notified"]:
                info["missing_notified"] = False
                self._dismiss_note(self._missing_note(sub.subentry_id))
            changed = {k: derived[k] for k in CALENDAR_FIELDS if sub.data.get(k) != derived[k]}
            if changed:
                self.hass.config_entries.async_update_subentry(
                    self.entry,
                    sub,
                    data={**sub.data, **changed},
                    title=stay_title({**sub.data, **changed}),
                )

        gone: set[str] = set()
        for key, sub in existing.items():
            if key in found:
                continue
            sid = sub.subentry_id
            if feed_looks_empty and sid not in active:
                continue
            info = self.data["stays"].setdefault(sid, _new_info())
            self._count_miss(info, now)
            if info["missing"] < MISSING_SYNCS_BEFORE_REMOVAL:
                continue
            since = dt_util.parse_datetime(info["missing_since"] or "") or now
            if not feed_looks_empty and now - since >= MISSING_TIME_BEFORE_REMOVAL:
                gone.add(sid)
            elif sid in active and not info["missing_notified"]:
                # Guests are in the house and their booking has disappeared: tell the owner.
                info["missing_notified"] = True
                self._tell_missing(sub, empty=feed_looks_empty)
        return gone

    # --- one stay -----------------------------------------------------------------------------

    def _chosen(self, areas: list[str], extra: list[str]) -> set[str]:
        """The entities the owner picked: everything in the areas plus the extra entities."""
        return access.entities_in_areas(self.hass, areas) | set(extra)

    def _entity_ids(self, sub: ConfigSubentry) -> set[str]:
        """What the stay's guests may read and control.

        A real lock is never among them: a guest who may control it could also write door
        codes to it. Each one is swapped for its guest door, which only locks and unlocks.
        The booking calendar and the entities of other stays are never among them either:
        they say who comes next.
        """
        chosen = self._chosen(self.stay_value(sub, ST_AREAS), self.stay_value(sub, ST_ENTITIES))
        chosen.discard(self.settings[CONF_CALENDAR])
        allowed: set[str] = set()
        for entity_id in chosen:
            if access.is_real_lock(self.hass, entity_id):
                allowed.add(access.async_guest_door(self.hass, self.entry, entity_id))
            elif not access.is_stay_entity(self.hass, entity_id):
                allowed.add(entity_id)
        return allowed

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
        self,
        sid: str,
        sub: ConfigSubentry,
        settings: dict[str, Any],
        now: datetime,
        gone: bool,
    ) -> bool:
        """Returns True if something other than a lock should be retried."""
        info = self.data["stays"].setdefault(sid, _new_info())
        info["uid"] = sub.unique_id
        info["source"] = sub.data.get(ST_SOURCE)
        window = self.window(sub)
        if window is None:
            _LOGGER.warning("%s has an empty or invalid access window", self._ref(sub))
            return False
        begin, finish = window
        if now >= finish or gone:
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
                await self._deactivate(sid)
            info["status"] = STATUS_UPCOMING
            return False
        return await self._activate(sub, info, settings, now)

    async def _activate(
        self, sub: ConfigSubentry, info: dict[str, Any], settings: dict[str, Any], now: datetime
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
        elsewhere = {
            user_id
            for other in self.data["stays"].values()
            if other is not info
            for user_id in self._members(other)
        }
        for user_id in desired - set(info["attached"]):
            if user_id in elsewhere:
                # One stay at a time: this one takes the user over when the other lets go.
                _LOGGER.warning(
                    "A user chosen for %s belongs to another stay right now and is not moved",
                    self._ref(sub),
                )
                continue
            user = await self.hass.auth.async_get_user(user_id)
            if user is None:
                continue
            try:
                info["attached"][user_id] = await access.async_attach_user(
                    self.hass, user, group_id
                )
            except access.AccessError as err:
                _LOGGER.warning("Cannot attach a user to %s: %s", self._ref(sub), err)
            else:
                await self._save()

        # 3. keep everybody in the stay group only, and show only the chosen dashboards
        dashboards = list(self.stay_value(sub, ST_DASHBOARDS))
        for user_id in self._members(info):
            await access.async_set_groups(self.hass, user_id, group_id)
            if dashboards:
                await access.async_apply_panels(self.hass, user_id, dashboards)

        # 4. the door code
        code_changed = await self._sync_locks(sub, info, settings, now)

        # 5. the invitation mail (once per address)
        retry = await self._send_invite(sub, info, settings)

        # 6. tell the owner. A message that never got through is tried again, but with
        # growing pauses: every try gives the logins new passwords.
        _, state = self._notify_target(settings)
        waiting = self._send_backoff.get(sub.subentry_id)
        owed = (
            info["unsent"]
            and state in ("ok", "unavailable")
            and (waiting is None or now >= waiting[1])
        )
        if fresh or code_changed or not was_active or owed:
            await self._deliver(sub, info, settings, fresh, now)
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
        info["created"].append(
            {"user_id": user.id, "username": username, "index": index, "sent": False}
        )
        # Saved at once: a login that is not on record would never be removed again.
        await self._save()
        return {"name": name, "username": username, "password": password}

    async def _remove_created(self, info: dict[str, Any], rec: dict[str, Any]) -> None:
        try:
            await access.async_remove_guest(self.hass, rec["user_id"])
        except access.AccessError as err:
            _LOGGER.error("Not removing a guest login: %s", err)
        info["created"] = [r for r in info["created"] if r is not rec]

    async def _remove_invited(self, info: dict[str, Any], rec: dict[str, Any]) -> None:
        try:
            await access.async_remove_guest(self.hass, rec["user_id"])
        except access.AccessError as err:
            _LOGGER.error("Not removing an invited login: %s", err)
        info["invited"] = [r for r in info["invited"] if r is not rec]

    async def _deactivate(self, sid: str) -> None:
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
        info["unsent"] = False
        for user_id, backup in list(info["attached"].items()):
            await access.async_restore_user(self.hass, user_id, backup)
            info["attached"].pop(user_id, None)
        await self._release_locks(info, self._now())
        info["status"] = STATUS_UPCOMING
        self._dismiss_note(f"{DOMAIN}_{sid}")

    async def _teardown(self, sid: str, *, remove_subentry: bool) -> None:
        """The stay is over (or gone): delete logins, restore users, wipe codes, drop the group."""
        info = self.data["stays"].get(sid)
        if info is not None:
            await self._deactivate(sid)
            if info.get("group_id"):
                access.async_remove_group(self.hass, info["group_id"])
            self.data["stays"].pop(sid, None)
            self._dismiss_note(self._missing_note(sid))
            await self._save()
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
        self,
        sub: ConfigSubentry,
        info: dict[str, Any],
        settings: dict[str, Any],
        now: datetime,
        avoid: frozenset[str] = frozenset(),
    ) -> bool:
        """Write the stay's PIN to every configured lock. Returns True if the code changed
        or reached one more lock. A lock that fails is rested and tried again later."""
        wanted_locks = list(settings[CONF_LOCKS])
        changed = False
        if not wanted_locks:
            if info["locks"] or info["slot"] is not None:
                await self._release_locks(info, now)
            return False

        if info["slot"] is None:
            info["slot"] = self._allocate_slot(settings, info)
            if info["slot"] is None:
                _LOGGER.error("No free lock slot for %s: widen the slot range", self._ref(sub))
                return False

        manual = str(self.stay_value(sub, ST_PIN) or "").strip()
        pin = manual or info["pin"]
        if not pin:
            taken = {i["pin"] for i in self.data["stays"].values() if i["pin"]} | avoid
            pin = locks.choose_pin(
                settings, sub.data.get(ST_PHONE), taken, random_only=bool(info["pin_random"])
            )
        if pin != info["pin"]:
            info["pin"] = pin
            changed = True

        name = f"{settings[CONF_USER_PREFIX]} {guest_label(dict(sub.data))}"
        for lock in wanted_locks:
            if info["locks"].get(lock) == pin or not self._lock_ready(lock, now):
                continue
            # The lock goes on record before the write. If its answer never arrives, the
            # code may be on the door all the same, and the record is what gets it wiped.
            info["locks"].setdefault(lock, None)
            await self._save()
            try:
                await locks.async_set_code(self.hass, settings, lock, info["slot"], pin, name)
            except locks.LockError as err:
                self._lock_failed(lock, now)
                _LOGGER.warning(
                    "Door code for %s not written to %s yet: %s", self._ref(sub), lock, err
                )
            else:
                self._lock_ok(lock)
                info["locks"][lock] = pin
                changed = True
                await self._save()
        for lock in [lk for lk in info["locks"] if lk not in wanted_locks]:
            await self._clear_lock(lock, info["slot"], now)
            info["locks"].pop(lock, None)
        return changed

    async def _clear_lock(self, lock: str, slot: int, now: datetime) -> None:
        """Wipe a code. If the lock does not answer, the wipe is queued and tried again."""
        item = {"lock": lock, "slot": slot}
        if self._lock_ready(lock, now):
            try:
                await locks.async_clear_code(self.hass, self.settings, lock, slot)
            except locks.LockError as err:
                self._lock_failed(lock, now)
                _LOGGER.warning("Door code in slot %s not removed from %s yet: %s", slot, lock, err)
            else:
                self._lock_ok(lock)
                return
        if item not in self.data["pending_clears"]:
            self.data["pending_clears"].append(item)

    async def _release_locks(self, info: dict[str, Any], now: datetime) -> None:
        """Wipe the stay's code from every lock it was written to, or may have been."""
        if info["slot"] is not None:
            for lock in list(info["locks"]):
                await self._clear_lock(lock, info["slot"], now)
        info["locks"] = {}
        info["slot"] = None
        info["pin"] = None

    async def _retry_pending_clears(self, now: datetime) -> None:
        had = bool(self.data["pending_clears"])
        remaining = []
        for item in list(self.data["pending_clears"]):
            lock = item["lock"]
            if not self._lock_ready(lock, now):
                remaining.append(item)
                continue
            try:
                await locks.async_clear_code(self.hass, self.settings, lock, item["slot"])
            except locks.LockError:
                self._lock_failed(lock, now)
                remaining.append(item)
            else:
                self._lock_ok(lock)
        self.data["pending_clears"] = remaining
        if had and not remaining:
            self._dismiss_note(NOTE_PENDING_CLEARS)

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
        """The full link to give a guest: an encrypted (https) address if there is one."""
        token = info.get("invite_token")
        if not token:
            return None
        base = ""
        for require_ssl in (True, False):
            try:
                base = get_url(
                    self.hass,
                    require_ssl=require_ssl,
                    prefer_external=True,
                    allow_cloud=True,
                    allow_internal=True,
                )
            except NoURLAvailableError:
                continue
            break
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
                _LOGGER.warning("Invitation login for %s refused: %s", self._ref(sub), err)
                raise InviteError("closed") from err
            info["invited"].append({"user_id": user.id, "username": username})
            await self._save()
            if dashboards := list(self.stay_value(sub, ST_DASHBOARDS)):
                await access.async_apply_panels(self.hass, user.id, dashboards)
        self._notify()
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
                self._ref(sub),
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
            # the reason can hold the guest's address, so it goes to the debug log only
            _LOGGER.warning(
                "Invitation for %s not mailed (attempt %s of %s)",
                self._ref(sub),
                info["mail_attempts"],
                MAIL_ATTEMPTS,
            )
            _LOGGER.debug("Mail error: %s", err)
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
            await self._save()
        self._notify()

    # --- credentials --------------------------------------------------------------------------

    async def _new_password(self, rec: dict[str, Any]) -> dict[str, str] | None:
        """Give a created login a new password and sign it out everywhere."""
        user = await self.hass.auth.async_get_user(rec["user_id"])
        if user is None:
            return None
        password = access.generate_password()
        await access.async_change_password(self.hass, rec["username"], password)
        for token in list(user.refresh_tokens.values()):
            self.hass.auth.async_remove_refresh_token(token)
        rec["sent"] = False
        return {"name": user.name or "", "username": rec["username"], "password": password}

    async def async_reset_credentials(self, sid: str) -> None:
        """New passwords and a new door code for a running stay (old sessions are signed out)."""
        async with self._run_lock:
            sub = self.stays().get(sid)
            info = self.data["stays"].get(sid)
            if sub is None or info is None or info["status"] != STATUS_ACTIVE:
                return
            now = self._now()
            self._lock_backoff.clear()  # the owner asked: try every lock now
            fresh = []
            for rec in info["created"]:
                if (item := await self._new_password(rec)) is not None:
                    fresh.append(item)
            # logins made on the invitation page have passwords only their owners know: delete
            # them, so nobody stays signed in; the guest can create new ones with the new link
            for rec in list(info["invited"]):
                await self._remove_invited(info, rec)
            old_pin = info["pin"]
            if not str(self.stay_value(sub, ST_PIN) or "").strip():
                # always random from here on: the phone digits would give the same code again
                info["pin"] = None
                info["pin_random"] = True
            await self._sync_locks(
                sub, info, self.settings, now, avoid=frozenset({old_pin} if old_pin else ())
            )
            # the old invitation link stops working; the guest gets a new one
            info["invite_token"] = secrets.token_urlsafe(24)
            info["invite_sent_to"] = None
            info["mail_attempts"] = 0
            await self._save()
            again = await self._send_invite(sub, info, self.settings)
            self._send_backoff.pop(sid, None)
            await self._deliver(sub, info, self.settings, fresh, now)
            await self._save()
            self._schedule_retry(now, self.settings, again)
        self._notify()

    # --- messages -----------------------------------------------------------------------------

    def _text(self) -> dict[str, str]:
        return _TEXT["da" if str(self.hass.config.language).startswith("da") else "en"]

    def _dismiss_note(self, notification_id: str) -> None:
        from homeassistant.components import persistent_notification  # noqa: PLC0415

        persistent_notification.async_dismiss(self.hass, notification_id)

    def _create_note(self, notification_id: str, title: str, message: str) -> None:
        from homeassistant.components import persistent_notification  # noqa: PLC0415

        persistent_notification.async_create(
            self.hass, message, title=title, notification_id=notification_id
        )

    @staticmethod
    def _missing_note(sid: str) -> str:
        return f"{DOMAIN}_missing_{sid}"

    def _tell_missing(self, sub: ConfigSubentry, *, empty: bool) -> None:
        """Guests are in the house and their booking is gone from the calendar."""
        text = self._text()
        self._create_note(
            self._missing_note(sub.subentry_id),
            text["missing_title"],
            text["missing_empty" if empty else "missing_gone"].format(stay=sub.title),
        )

    def _tell_pending_clears(self) -> None:
        """Say which codes are still on which lock (never the code itself)."""
        if not self.data["pending_clears"]:
            return
        text = self._text()
        items = "\n".join(
            text["pending_item"].format(lock=item["lock"], slot=item["slot"])
            for item in self.data["pending_clears"]
        )
        self._create_note(
            NOTE_PENDING_CLEARS, text["pending_title"], text["pending"].format(items=items)
        )

    def _notify_target(self, settings: dict[str, Any]) -> tuple[str, str]:
        """Where logins and codes are sent, and whether that works: (target, state).

        state is "none" (nothing chosen), "shared" (reaches other people than the owner),
        "unavailable" (the service does not exist right now) or "ok".
        """
        target = str(settings[CONF_NOTIFY] or "").strip()
        domain, _, service = target.partition(".")
        if domain != "notify" or not service:
            return target, "none"
        if target in SHARED_NOTIFY or "persistent_notification" in service:
            return target, "shared"
        if not self.hass.services.has_service(domain, service):
            return target, "unavailable"
        return target, "ok"

    async def _deliver(
        self,
        sub: ConfigSubentry,
        info: dict[str, Any],
        settings: dict[str, Any],
        fresh: list[dict[str, str]],
        now: datetime,
    ) -> str:
        """Send the logins and the code to the owner and remember whether they arrived.

        A password is only known at the moment it is made. One that never reached the owner
        cannot be read back, so when sending works again such a login gets a new password.
        """
        sid = sub.subentry_id
        _, state = self._notify_target(settings)
        if state == "ok":
            known = {item["username"] for item in fresh}
            for rec in info["created"]:
                if rec.get("sent", True) or rec["username"] in known:
                    continue
                if (item := await self._new_password(rec)) is not None:
                    fresh.append(item)
        outcome = await self._announce(sub, info, settings, fresh)
        if outcome == "sent":
            for rec in info["created"]:
                rec["sent"] = True
            info["unsent"] = False
            self._send_backoff.pop(sid, None)
        else:
            info["unsent"] = True
            if outcome == "send_failed":
                failures = self._send_backoff.get(sid, (0, now))[0] + 1
                self._send_backoff[sid] = (
                    failures,
                    now + timedelta(seconds=retry_delay(failures)),
                )
        return outcome

    async def _announce(
        self,
        sub: ConfigSubentry,
        info: dict[str, Any],
        settings: dict[str, Any],
        fresh: list[dict[str, str]],
    ) -> str:
        """Send the host the logins and the door code (the only time passwords are visible).

        Every signed-in user can read Home Assistant's notifications, so the secrets go to
        the notify service only and the notification just says what happened. Returns
        "sent", "not_sent" (no service chosen), "send_shared" or "send_failed".
        """
        text = self._text()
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
            if link.startswith("http://"):
                lines.append(text["invite_http"])
            address = str(self.stay_value(sub, ST_EMAIL) or "").strip()
            if address and info["invite_sent_to"] == address:
                lines.append(text["invite_mailed"].format(email=address))
            elif address and info["mail_attempts"] >= MAIL_ATTEMPTS:
                lines.append(text["invite_failed"].format(email=address))
        lines.append(text["reset"])
        title = text["title"].format(stay=sub.title)
        message = "\n\n".join(lines)
        target, state = self._notify_target(settings)
        outcome = {"none": "not_sent", "shared": "send_shared"}.get(state, "send_failed")
        if state == "ok":
            domain, _, service = target.partition(".")
            try:
                await self.hass.services.async_call(
                    domain, service, {"title": title, "message": message}, blocking=True
                )
                outcome = "sent"
            except Exception as err:
                _LOGGER.warning("Could not send credentials via %s: %s", target, err)
        public = [text["period"].format(**period)] if period else []
        public.append(text[outcome].format(target=target))
        self._create_note(f"{DOMAIN}_{sub.subentry_id}", title, "\n\n".join(public))
        return outcome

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

        # Counted from the same clock as everything else in the pass (`now`), not from a
        # second look at the time: the two must never disagree about what is still ahead.
        delay = (min(upcoming) - now).total_seconds() + 1
        self._boundary = async_call_later(self.hass, delay, _wake)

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
            "locks": [lock for lock, pin in info["locks"].items() if pin],
        }
