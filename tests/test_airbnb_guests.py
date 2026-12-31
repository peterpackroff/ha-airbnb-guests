"""Run against real Home Assistant in local Docker; no hardware or real guests are touched."""

import asyncio
import contextlib
import copy
import json
import logging
import re
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web
from aiohttp.web_urldispatcher import StaticResource

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from custom_components.airbnb_guests import access, guard, locks, mail
from custom_components.airbnb_guests.const import DOMAIN, INVITE_PATH
from custom_components.airbnb_guests.manager import (
    NOTE_PENDING_CLEARS,
    GuestManager,
    repair_double_attached,
    retry_delay,
)
from custom_components.airbnb_guests.models import (
    activation_window,
    parse_event,
    split_titles,
)
from homeassistant import bootstrap, loader
from homeassistant.auth.auth_store import AuthStore
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_READ_ONLY, GROUP_ID_USER
from homeassistant.auth.providers.homeassistant import InvalidAuth, async_get_provider
from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.components.calendar.const import DATA_COMPONENT as CALENDAR_DATA
from homeassistant.components.frontend.storage import async_user_store
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.lock import DATA_COMPONENT as LOCK_DATA
from homeassistant.components.lock import LockEntity
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import Context, HomeAssistant, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.setup import async_setup_component

TZ = ZoneInfo("Europe/Copenhagen")
UTC = ZoneInfo("UTC")
STRINGS = Path(__file__).resolve().parents[1] / "custom_components" / "airbnb_guests"
CAL = "calendar.airbnb_test"
DESCRIPTION = (
    "Reservation URL: https://www.airbnb.com/hosting/reservations/details/HMABC12345\n"
    "Phone Number (Last 4 Digits): 4321"
)


async def _no_catalogue(manager) -> None:
    """Stands in for Home Assistant's own download of its integration catalogue."""


def at(day: int, hour: int = 0, minute: int = 0, month: int = 12) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=TZ)


def booking(uid="abc@airbnb.com", start=(24, 12), end=(28, 12), summary="Reserved"):
    return CalendarEvent(
        start=date(2026, start[1], start[0]),
        end=date(2026, end[1], end[0]),
        summary=summary,
        description=DESCRIPTION,
        uid=uid,
    )


class FakeCalendar(CalendarEntity):
    _attr_name = "Airbnb test"
    _attr_unique_id = "airbnb_test"

    def __init__(self):
        self.entity_id = CAL
        self.events = []
        self.broken = False
        self.reads = 0

    @property
    def event(self):
        return None

    async def async_get_events(self, hass, start_date, end_date):
        self.reads += 1
        if self.broken:
            raise HomeAssistantError("feed down")
        return list(self.events)


class FakeLock(LockEntity):
    """A real lock entity of another integration; it records who operated it."""

    _attr_name = "Back door"
    _attr_unique_id = "back_door"

    def __init__(self):
        self.entity_id = "lock.back_door"
        self._attr_is_locked = True
        self.operated = []

    async def async_lock(self, **kwargs):
        self.operated.append(("lock", self._context.user_id))
        self._attr_is_locked = True
        self.async_write_ha_state()

    async def async_unlock(self, **kwargs):
        self.operated.append(("unlock", self._context.user_id))
        self._attr_is_locked = False
        self.async_write_ha_state()


class ParsingTests(unittest.TestCase):
    def setUp(self):
        from homeassistant.util import dt as dt_util

        dt_util.set_default_time_zone(TZ)

    def parse(self, event, only=(), ignore=("not available",)):
        from datetime import time

        return parse_event(
            event, checkin=time(15), checkout=time(11), only=list(only), ignore=list(ignore)
        )

    def test_airbnb_all_day_booking_gets_check_in_and_out_times(self):
        stay = self.parse(booking())
        self.assertEqual(stay.start, at(24, 15))
        self.assertEqual(stay.end, at(28, 11))
        self.assertEqual(stay.reservation_code, "HMABC12345")
        self.assertEqual(stay.phone_last4, "4321")
        self.assertTrue(stay.all_day)
        self.assertEqual(stay.key, "abc@airbnb.com")

    def test_blocked_days_and_filters(self):
        self.assertIsNone(self.parse(booking(summary="Airbnb (Not available)")))
        self.assertIsNone(self.parse(booking(summary="Maintenance"), only=["reserved"]))
        self.assertIsNotNone(self.parse(booking(summary="Reserved"), only=["reserved"]))

    def test_event_without_uid_gets_a_stable_key(self):
        first = self.parse(booking(uid=None))
        second = self.parse(booking(uid=None))
        self.assertEqual(first.key, second.key)
        self.assertTrue(first.key.startswith("hash-"))

    def test_offsets_move_the_window_both_ways(self):
        start, end = at(24, 15), at(28, 11)
        self.assertEqual(activation_window(start, end, -120, 60), (at(24, 13), at(28, 12)))
        self.assertEqual(activation_window(start, end, 30, -30), (at(24, 15, 30), at(28, 10, 30)))
        self.assertIsNone(activation_window(start, end, 6000, 0))

    def test_split_titles(self):
        self.assertEqual(
            split_titles(" Not available, Blocked ;Other"), ["not available", "blocked", "other"]
        )
        self.assertEqual(split_titles(""), [])


class HaCase(unittest.IsolatedAsyncioTestCase):
    """A real Home Assistant with the real frontend, calendar, auth and storage."""

    extra_config: dict = {}  # more integrations for the tests of one class
    real_notifications = False  # True: Home Assistant's notifications are not caught

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.hass = HomeAssistant(self.temp.name)
        self.hass.loop.set_debug(False)
        loader.async_setup(self.hass)
        config = {
            "homeassistant": {
                "name": "Test",
                "time_zone": "Europe/Copenhagen",
                "latitude": 55.0,
                "longitude": 12.0,
                "elevation": 0,
                "unit_system": "metric",
                "country": "DK",
            },
            "persistent_notification": {},
            "calendar": {},
            "frontend": {},
            "http": {"server_port": 18123},
            **self.extra_config,
        }
        # Home Assistant fetches its catalogue of integrations from the internet at start-up
        # and waits for the answer. The tests must not depend on the network, so that one
        # start-up job is skipped; nothing in these tests uses the catalogue.
        offline = patch(
            "homeassistant.components.marketplace.base.MarketplaceManager.startup_tasks",
            _no_catalogue,
        )
        offline.start()
        self.addCleanup(offline.stop)
        self.assertIsNotNone(await bootstrap.async_from_config_dict(config, self.hass))
        await self.hass.async_start()
        await self.hass.async_block_till_done()

        self.clock = {"now": at(23, 12).astimezone(ZoneInfo("UTC"))}
        patcher = patch.object(GuestManager, "_now", lambda manager: self.clock["now"])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.notes = []
        self.dismissed = []
        if not self.real_notifications:
            notifier = patch(
                "homeassistant.components.persistent_notification.async_create",
                lambda hass, message, title=None, notification_id=None: self.notes.append(
                    {"id": notification_id, "title": title, "message": message}
                ),
            )
            notifier.start()
            self.addCleanup(notifier.stop)
            dismisser = patch(
                "homeassistant.components.persistent_notification.async_dismiss",
                lambda hass, notification_id: self.dismissed.append(notification_id),
            )
            dismisser.start()
            self.addCleanup(dismisser.stop)

        self.owner = await self.hass.auth.async_create_user("Owner", group_ids=[GROUP_ID_ADMIN])
        self.assertTrue(self.owner.is_owner)

        # two areas with one lamp each, plus a lock that is in no area
        areas = ar.async_get(self.hass)
        self.living = areas.async_create("Living room").id
        self.bedroom = areas.async_create("Bedroom").id
        ent_reg = er.async_get(self.hass)
        self.lamp_living = self._entity("light", "living_lamp", self.living)
        self.lamp_bedroom = self._entity("light", "bedroom_lamp", self.bedroom)
        self.lock = ent_reg.async_get_or_create(
            "lock", "zwave_js", "front", suggested_object_id="front_door"
        ).entity_id
        self.hass.states.async_set(self.lock, "locked")

        self.calendar = FakeCalendar()
        await self.hass.data[CALENDAR_DATA].async_add_entities([self.calendar])
        self.zwave_calls = []

        async def set_code(call):
            self.zwave_calls.append(("set", dict(call.data)))

        async def clear_code(call):
            self.zwave_calls.append(("clear", dict(call.data)))

        self.hass.services.async_register("zwave_js", "set_lock_usercode", set_code)
        self.hass.services.async_register("zwave_js", "clear_lock_usercode", clear_code)
        self.pushed = []  # what reaches the host's phone

        async def push(call):
            self.pushed.append(call.data["message"])

        self.hass.services.async_register("notify", "phone", push)

    async def asyncTearDown(self):
        await self.hass.async_stop()
        self.temp.cleanup()

    def _entity(self, domain, name, area_id):
        ent_reg = er.async_get(self.hass)
        entry = ent_reg.async_get_or_create(domain, "test", name, suggested_object_id=name)
        ent_reg.async_update_entity(entry.entity_id, area_id=area_id)
        self.hass.states.async_set(entry.entity_id, "off")
        return entry.entity_id

    async def setup_entry(self, **options):
        result = await self.hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        self.assertEqual(result["step_id"], "user")
        result = await self.hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "calendar": CAL,
                "checkin_time": "15:00:00",
                "checkout_time": "11:00:00",
                "start_offset": options.pop("start_offset", 0),
                "end_offset": options.pop("end_offset", 0),
                "guests": options.pop("guests", 1),
            },
        )
        self.assertEqual(result["type"], "create_entry")
        self.entry = result["result"]
        await self.hass.async_block_till_done()
        defaults = {
            "area_ids": [self.living],
            "dashboards": ["lovelace", "calendar"],
            "extra_entities": [self.lock],
            "notify": "notify.phone",
        }
        defaults.update(options)
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, **defaults}
        )
        await self.hass.async_block_till_done()
        self.manager = self.entry.runtime_data
        return self.entry

    async def sync(self, when=None):
        if when is not None:
            self.clock["now"] = when.astimezone(ZoneInfo("UTC"))
        await self.manager.async_reconcile()
        await self.hass.async_block_till_done()

    def stay(self):
        stays = self.manager.stays()
        self.assertEqual(len(stays), 1, stays)
        return next(iter(stays.values()))

    async def guests(self):
        users = await self.hass.auth.async_get_users()
        return [u for u in users if u.id != self.owner.id and not u.system_generated]

    def credentials(self):
        message = self.pushed[-1]
        return {
            "username": re.search(r"username `([^`]+)`", message).group(1),
            "password": re.search(r"password `([^`]+)`", message).group(1),
        }

    def pin(self):
        match = re.search(r"Door code: `(\d+)`", self.pushed[-1])
        return match.group(1) if match else None

    def record_saves(self):
        """Every state the integration writes to disk from now on, oldest first."""
        saved = []
        original = Store.async_save

        async def keep(store, data):
            if store.key == DOMAIN:
                saved.append(copy.deepcopy(data))
            await original(store, data)

        patcher = patch.object(Store, "async_save", keep)
        patcher.start()
        self.addCleanup(patcher.stop)
        return saved

    def booked(self, uid="abc@airbnb.com"):
        return next((s for s in self.manager.stays().values() if s.unique_id == uid), None)

    def note(self, notification_id):
        """The latest Home Assistant notification with this id, if any."""
        return next((n for n in reversed(self.notes) if n["id"] == notification_id), None)

    async def settle(self):
        """Let the short timers of earlier work run out, so that later counts are exact."""
        await asyncio.sleep(1.3)
        await self.hass.async_block_till_done()

    async def reload(self):
        await self.hass.config_entries.async_reload(self.entry.entry_id)
        await self.hass.async_block_till_done()
        self.manager = self.entry.runtime_data

    @property
    def door(self):
        """The guest door that stands in for the lock: the only lock entity a guest gets."""
        entity_id = er.async_get(self.hass).async_get_entity_id(
            "lock", DOMAIN, access.door_unique_id(self.lock)
        )
        self.assertIsNotNone(entity_id)
        return entity_id


class StayLifecycleTests(HaCase):
    async def test_booking_becomes_a_stay_group_before_arrival_without_any_logins(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(23, 12))
        sub = self.stay()
        self.assertEqual(sub.unique_id, "abc@airbnb.com")
        self.assertIn("HMABC12345", sub.title)
        self.assertEqual(await self.guests(), [])
        info = self.manager.info(sub.subentry_id)
        self.assertEqual(info["status"], "upcoming")
        self.assertTrue(access.group_exists(self.hass, info["group_id"]))
        policy = self.hass.auth._store._groups[info["group_id"]].policy
        allowed = set(policy["entities"]["entity_ids"])
        self.assertEqual(allowed, {self.lamp_living, self.door})

    async def test_login_exists_only_inside_the_window_with_offsets_in_both_directions(self):
        await self.setup_entry(start_offset=-120, end_offset=60)
        self.calendar.events = [booking()]
        await self.sync(at(24, 12, 59))
        self.assertEqual(await self.guests(), [])
        await self.sync(at(24, 13, 1))  # check-in 15:00 minus 2 hours
        (guest,) = await self.guests()
        self.assertFalse(guest.is_admin)
        self.assertTrue(guest.local_only)
        group_id = self.manager.info(self.stay().subentry_id)["group_id"]
        self.assertEqual([g.id for g in guest.groups], [group_id])
        creds = self.credentials()
        await async_get_provider(self.hass).async_validate_login(
            creds["username"], creds["password"]
        )
        await self.sync(at(28, 11, 59))  # check-out 11:00 plus 1 hour
        self.assertEqual(len(await self.guests()), 1)
        await self.sync(at(28, 12, 1))
        self.assertEqual(await self.guests(), [])
        self.assertEqual(self.manager.stays(), {})
        self.assertFalse(access.group_exists(self.hass, group_id))
        with self.assertRaises(InvalidAuth):
            await async_get_provider(self.hass).async_validate_login(
                creds["username"], creds["password"]
            )

    async def test_negative_end_offset_ends_access_before_check_out(self):
        await self.setup_entry(end_offset=-60)
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        self.assertEqual(len(await self.guests()), 1)
        await self.sync(at(28, 10, 1))
        self.assertEqual(await self.guests(), [])

    async def test_several_guest_logins_get_distinct_names_and_passwords(self):
        await self.setup_entry(guests=3)
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        guests = await self.guests()
        self.assertEqual(len(guests), 3)
        self.assertEqual(len({g.name for g in guests}), 3)
        sub = self.stay()
        self.assertEqual(len(self.manager.info(sub.subentry_id)["created"]), 3)
        # lowering the number removes the surplus login again
        self.hass.config_entries.async_update_subentry(
            self.entry, sub, data={**sub.data, "guests": 1}
        )
        await self.sync()
        self.assertEqual(len(await self.guests()), 1)

    async def test_cancelled_booking_goes_only_after_three_reads_and_a_whole_day(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(20, 12))
        sub = self.booked()
        self.hass.config_entries.async_update_subentry(
            self.entry, sub, data={**sub.data, "guests": 2}
        )
        other = booking(uid="other@airbnb.com", start=(10, 1), end=(12, 1))
        self.calendar.events = [other]
        # many passes within seconds are one read: nothing is counted three times
        for _ in range(6):
            await self.sync()
        self.assertEqual(self.manager.info(sub.subentry_id)["missing"], 1)
        # three more reads a quarter of an hour apart, but not gone for a day yet
        for minutes in (15, 30, 45):
            await self.sync(at(20, 12, minutes))
        self.assertEqual(self.manager.info(sub.subentry_id)["missing"], 4)
        self.assertIsNotNone(self.booked())
        await self.sync(at(21, 11, 59))
        self.assertEqual(self.booked().data["guests"], 2)  # the owner's edit is still there
        await self.sync(at(21, 12, 1))
        self.assertIsNone(self.booked())

    async def test_one_faulty_calendar_read_never_removes_a_stay(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(20, 12))
        other = booking(uid="other@airbnb.com", start=(10, 1), end=(12, 1))
        self.calendar.events = [other]  # one bad fetch, served for most of a day
        for hours in range(23):
            await self.sync(at(20, 12) + timedelta(hours=hours))
        self.assertIsNotNone(self.booked())
        self.calendar.events = [booking(), other]  # the next fetch is right again
        await self.sync(at(21, 11, 30))
        info = self.manager.info(self.booked().subentry_id)
        self.assertEqual((info["missing"], info["missing_since"]), (0, None))
        await self.sync(at(22, 13))
        self.assertIsNotNone(self.booked())

    async def test_blank_feed_or_failed_read_keeps_active_guests(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        self.calendar.events = []
        for _ in range(5):
            await self.sync()
        self.assertEqual(len(await self.guests()), 1)
        self.calendar.broken = True
        for _ in range(5):
            await self.sync()
        self.assertEqual(len(await self.guests()), 1)

    async def test_extended_booking_moves_the_end_without_touching_the_guest(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        (before,) = await self.guests()
        self.calendar.events = [booking(end=(30, 12))]
        await self.sync(at(28, 12))  # past the original check-out
        (after,) = await self.guests()
        self.assertEqual(before.id, after.id)
        await self.sync(at(30, 11, 5))
        self.assertEqual(await self.guests(), [])

    async def test_booking_already_over_is_never_created(self):
        await self.setup_entry()
        self.calendar.events = [booking(start=(10, 12), end=(12, 12))]
        await self.sync(at(23, 12))
        self.assertEqual(self.manager.stays(), {})

    async def test_state_survives_a_reload_without_duplicating_logins(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        (guest,) = await self.guests()
        await self.hass.config_entries.async_reload(self.entry.entry_id)
        await self.hass.async_block_till_done()
        self.manager = self.entry.runtime_data
        await self.sync(at(25, 11))
        (again,) = await self.guests()
        self.assertEqual(guest.id, again.id)


class AccessTests(HaCase):
    async def test_guests_can_only_use_entities_in_the_chosen_areas(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        (guest,) = await self.guests()
        check = guest.permissions.check_entity
        self.assertTrue(check(self.lamp_living, "read"))
        self.assertTrue(check(self.lamp_living, "control"))
        self.assertTrue(check(self.door, "control"))
        self.assertFalse(check(self.lock, "read"))
        self.assertFalse(check(self.lock, "control"))
        self.assertFalse(check(self.lamp_bedroom, "read"))
        self.assertFalse(check(self.lamp_bedroom, "control"))
        self.assertFalse(check("sensor.unrelated", "read"))
        self.assertFalse(guest.permissions.check_entity(self.lamp_living, "edit"))

    async def test_moving_a_device_between_areas_updates_the_group(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        (guest,) = await self.guests()
        self.assertFalse(guest.permissions.check_entity(self.lamp_bedroom, "control"))
        er.async_get(self.hass).async_update_entity(self.lamp_bedroom, area_id=self.living)
        await self.sync()
        self.assertTrue(guest.permissions.check_entity(self.lamp_bedroom, "control"))
        er.async_get(self.hass).async_update_entity(self.lamp_living, area_id=self.bedroom)
        await self.sync()
        self.assertFalse(guest.permissions.check_entity(self.lamp_living, "control"))

    async def test_no_areas_means_no_access(self):
        await self.setup_entry(area_ids=[], extra_entities=[])
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        (guest,) = await self.guests()
        self.assertFalse(guest.permissions.check_entity(self.lamp_living, "read"))

    async def test_sidebar_shows_only_the_chosen_dashboards(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        (guest,) = await self.guests()
        store = await async_user_store(self.hass, guest.id)
        sidebar = store.data["sidebar"]
        self.assertEqual(sidebar["panelOrder"], ["lovelace", "calendar"])
        self.assertNotIn("lovelace", sidebar["hiddenPanels"])
        self.assertNotIn("calendar", sidebar["hiddenPanels"])
        self.assertIn("profile", sidebar["hiddenPanels"])
        self.assertEqual(store.data["core"]["default_panel"], "lovelace")

    async def test_admin_editing_a_guest_in_the_ui_cannot_widen_access(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        (guest,) = await self.guests()
        group_id = self.manager.info(self.stay().subentry_id)["group_id"]
        await self.hass.auth.async_update_user(guest, group_ids=[GROUP_ID_USER])
        self.assertTrue(guest.permissions.check_entity(self.lamp_bedroom, "control"))
        await self.sync()
        self.assertEqual([g.id for g in guest.groups], [group_id])
        self.assertFalse(guest.permissions.check_entity(self.lamp_bedroom, "control"))

    async def test_existing_user_is_restricted_for_the_stay_and_restored_afterwards(self):
        await self.setup_entry()
        anna = await self.hass.auth.async_create_user("Anna", group_ids=[GROUP_ID_USER])
        self.assertTrue(anna.permissions.check_entity(self.lamp_bedroom, "control"))
        store = await async_user_store(self.hass, anna.id)
        await store.async_set_item("core", {"default_panel": "map"})
        self.calendar.events = [booking()]
        await self.sync(at(23, 12))
        sub = self.stay()
        self.hass.config_entries.async_update_subentry(
            self.entry, sub, data={**sub.data, "extra_user_ids": [anna.id]}
        )
        await self.sync()
        self.assertTrue(
            anna.permissions.check_entity(self.lamp_bedroom, "control")
        )  # not active yet
        await self.sync(at(25, 10))
        self.assertFalse(anna.permissions.check_entity(self.lamp_bedroom, "control"))
        self.assertTrue(anna.permissions.check_entity(self.lamp_living, "control"))
        self.assertEqual(store.data["core"]["default_panel"], "lovelace")
        await self.sync(at(28, 12))
        self.assertEqual([g.id for g in anna.groups], [GROUP_ID_USER])
        self.assertTrue(anna.permissions.check_entity(self.lamp_bedroom, "control"))
        self.assertEqual(store.data["core"], {"default_panel": "map"})
        self.assertIsNotNone(await self.hass.auth.async_get_user(anna.id))

    async def test_administrators_can_never_be_attached(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(23, 12))
        sub = self.stay()
        self.hass.config_entries.async_update_subentry(
            self.entry, sub, data={**sub.data, "extra_user_ids": [self.owner.id]}
        )
        await self.sync(at(25, 10))
        self.assertEqual([g.id for g in self.owner.groups], [GROUP_ID_ADMIN])
        self.assertTrue(self.owner.permissions.check_entity(self.lamp_bedroom, "control"))
        with self.assertRaises(access.AccessError):
            await access.async_remove_guest(self.hass, self.owner.id)


class DoorCodeTests(HaCase):
    async def test_code_is_written_at_check_in_and_wiped_at_check_out(self):
        await self.setup_entry(locks=[self.lock])
        self.calendar.events = [booking()]
        await self.sync(at(23, 12))
        self.assertEqual(self.zwave_calls, [])
        await self.sync(at(24, 15, 1))
        (kind, data) = self.zwave_calls[-1]
        self.assertEqual(kind, "set")
        self.assertEqual(data["entity_id"], self.lock)
        self.assertEqual(data["code_slot"], 10)
        self.assertRegex(data["usercode"], r"^\d{6}$")
        self.assertEqual(self.pin(), data["usercode"])
        await self.sync(at(28, 10, 59))
        self.assertEqual(self.zwave_calls[-1][0], "set")
        await self.sync(at(28, 11, 1))
        self.assertEqual(self.zwave_calls[-1], ("clear", {"entity_id": self.lock, "code_slot": 10}))

    async def test_phone_digits_and_fixed_code_are_respected(self):
        await self.setup_entry(pin_mode="phone_last4", locks=[self.lock])
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        self.assertEqual(self.zwave_calls[-1][1]["usercode"], "4321")
        sub = self.stay()
        self.hass.config_entries.async_update_subentry(
            self.entry, sub, data={**sub.data, "pin": "987654"}
        )
        await self.sync()
        self.assertEqual(self.zwave_calls[-1][1]["usercode"], "987654")
        self.assertEqual(self.pin(), "987654")

    async def test_unreachable_lock_is_retried_and_a_failed_wipe_is_never_forgotten(self):
        await self.setup_entry(locks=[self.lock])
        fail = {"set": True, "clear": True}

        async def flaky_set(call):
            if fail["set"]:
                raise HomeAssistantError("lock asleep")
            self.zwave_calls.append(("set", dict(call.data)))

        async def flaky_clear(call):
            if fail["clear"]:
                raise HomeAssistantError("lock asleep")
            self.zwave_calls.append(("clear", dict(call.data)))

        self.hass.services.async_register("zwave_js", "set_lock_usercode", flaky_set)
        self.hass.services.async_register("zwave_js", "clear_lock_usercode", flaky_clear)
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        self.assertEqual(self.zwave_calls, [])
        # tried but not confirmed: on record so that it gets wiped, not counted as written
        sid = self.stay().subentry_id
        self.assertEqual(self.manager.info(sid)["locks"], {self.lock: None})
        self.assertEqual(self.manager.summary(sid)["locks"], [])
        fail["set"] = False
        await self.sync()  # the lock is being rested: not tried again within the minute
        self.assertEqual(self.zwave_calls, [])
        await self.sync(at(25, 10, 1))
        self.assertEqual(self.zwave_calls[-1][0], "set")
        # the lock is asleep when the stay ends: the stay is gone but the wipe is queued
        await self.sync(at(28, 12))
        self.assertEqual(self.manager.stays(), {})
        self.assertEqual(self.manager.data["pending_clears"], [{"lock": self.lock, "slot": 10}])
        fail["clear"] = False
        await self.sync(at(28, 12, 1))
        self.assertEqual(self.zwave_calls[-1], ("clear", {"entity_id": self.lock, "code_slot": 10}))
        self.assertEqual(self.manager.data["pending_clears"], [])

    async def test_overlapping_stays_get_their_own_slot_and_code(self):
        await self.setup_entry(locks=[self.lock])
        self.calendar.events = [
            booking(uid="a@airbnb.com", start=(24, 12), end=(28, 12)),
            booking(uid="b@airbnb.com", start=(26, 12), end=(30, 12)),
        ]
        await self.sync(at(27, 10))
        sets = [data for kind, data in self.zwave_calls if kind == "set"]
        self.assertEqual({d["code_slot"] for d in sets}, {10, 11})
        self.assertEqual(len({d["usercode"] for d in sets}), 2)

    async def test_a_matter_lock_gets_its_code_through_the_response_only_service(self):
        matter = (
            er.async_get(self.hass)
            .async_get_or_create("lock", "matter", "m1", suggested_object_id="matter_door")
            .entity_id
        )
        calls = []

        def stand_in(name, answer=None):
            async def handler(call):
                calls.append((name, dict(call.data)))
                return answer

            return handler

        # as in homeassistant/components/matter/services.py: only set_lock_credential must
        # be called for its response, and it refuses any call that does not ask for one
        register = self.hass.services.async_register
        register("matter", "set_lock_user", stand_in("set_lock_user"))
        register(
            "matter",
            "set_lock_credential",
            stand_in("set_lock_credential", {matter: {"credential_index": 10, "user_index": 10}}),
            supports_response=SupportsResponse.ONLY,
        )
        register("matter", "clear_lock_credential", stand_in("clear_lock_credential"))
        register("matter", "clear_lock_user", stand_in("clear_lock_user"))
        await self.setup_entry(locks=[matter])
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        name, data = calls[-1]
        self.assertEqual(name, "set_lock_credential")
        self.assertEqual(
            data,
            {
                "entity_id": matter,
                "credential_type": "pin",
                "credential_data": self.pin(),
                "credential_index": 10,
                "user_index": 10,
            },
        )
        self.assertEqual(calls[0][0], "set_lock_user")
        self.assertEqual(calls[0][1]["user_index"], 10)
        self.assertEqual(self.manager.summary(self.stay().subentry_id)["locks"], [matter])
        await self.sync(at(28, 12))
        self.assertEqual(
            [name for name, _ in calls[-2:]], ["clear_lock_credential", "clear_lock_user"]
        )
        self.assertEqual(
            calls[-2][1],
            {"entity_id": matter, "credential_type": "pin", "credential_index": 10},
        )
        self.assertEqual(self.manager.data["pending_clears"], [])

    async def test_any_other_lock_is_driven_by_the_two_scripts(self):
        other = (
            er.async_get(self.hass)
            .async_get_or_create("lock", "yale", "back", suggested_object_id="back_door")
            .entity_id
        )
        calls = []

        async def set_script(call):
            calls.append(("set", dict(call.data)))

        async def clear_script(call):
            calls.append(("clear", dict(call.data)))

        self.hass.services.async_register("script", "guest_set", set_script)
        self.hass.services.async_register("script", "guest_clear", clear_script)
        await self.setup_entry(set_script="script.guest_set", clear_script="script.guest_clear")
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, "locks": [other]}
        )
        await self.hass.async_block_till_done()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        kind, data = calls[-1]
        self.assertEqual((kind, data["lock_entity"], data["slot"]), ("set", other, 10))
        self.assertRegex(data["code"], r"^\d{6}$")
        await self.sync(at(28, 12))
        self.assertEqual(calls[-1], ("clear", {"lock_entity": other, "slot": 10}))
        self.assertEqual(locks.describe_backend(self.hass, other, {}), "unsupported")


class CredentialTests(HaCase):
    async def test_reset_button_issues_new_password_and_code_and_signs_guests_out(self):
        await self.setup_entry(locks=[self.lock])
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        first = self.credentials()
        first_pin = self.pin()
        (guest,) = await self.guests()
        await self.hass.auth.async_create_refresh_token(guest, "https://example.test/")
        self.assertEqual(len(guest.refresh_tokens), 1)

        ent_reg = er.async_get(self.hass)
        button = next(
            e.entity_id
            for e in ent_reg.entities.values()
            if e.unique_id.endswith("_reset_credentials")
        )
        await self.hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
        await self.hass.async_block_till_done()

        second = self.credentials()
        self.assertEqual(first["username"], second["username"])
        self.assertNotEqual(first["password"], second["password"])
        self.assertNotEqual(first_pin, self.pin())
        self.assertEqual(guest.refresh_tokens, {})
        provider = async_get_provider(self.hass)
        await provider.async_validate_login(second["username"], second["password"])
        with self.assertRaises(InvalidAuth):
            await provider.async_validate_login(first["username"], first["password"])
        self.assertEqual(self.zwave_calls[-1][1]["usercode"], self.pin())

    async def test_reset_gives_a_random_code_also_when_codes_come_from_the_phone_number(self):
        await self.setup_entry(pin_mode="phone_last4", locks=[self.lock])
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        self.assertEqual(self.pin(), "4321")
        await self.manager.async_reset_credentials(self.stay().subentry_id)
        fresh = self.pin()
        self.assertNotEqual(fresh, "4321")
        self.assertRegex(fresh, r"^\d{6}$")
        self.assertEqual(self.zwave_calls[-1][1]["usercode"], fresh)
        await self.sync(at(25, 11))
        await self.reload()
        await self.sync(at(25, 12))
        self.assertEqual(self.zwave_calls[-1][1]["usercode"], fresh)  # it stays the new one

    async def test_status_sensor_never_exposes_secrets(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        ent_reg = er.async_get(self.hass)
        sensor = next(
            e.entity_id for e in ent_reg.entities.values() if e.unique_id.endswith("_status")
        )
        state = self.hass.states.get(sensor)
        self.assertEqual(state.state, "active")
        # login names and the group name can hold a guest's name: never kept in the history
        self.assertLessEqual(
            {"group", "guest_logins", "invited_logins"},
            set(state.state_info["unrecorded_attributes"]),
        )
        creds = self.credentials()
        self.assertNotIn(creds["password"], str(state.attributes))
        self.assertIn(creds["username"], state.attributes["guest_logins"])
        await self.sync(at(28, 12))
        self.assertIsNone(
            next(
                (
                    e
                    for e in er.async_get(self.hass).entities.values()
                    if e.unique_id.endswith("_status")
                ),
                None,
            )
        )


class FlowTests(HaCase):
    async def test_setup_options_and_duplicate_protection(self):
        entry = await self.setup_entry()
        again = await self.hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        self.assertEqual(again["type"], "abort")
        flow = await self.hass.config_entries.options.async_init(entry.entry_id)
        self.assertEqual(flow["type"], "menu")
        flow = await self.hass.config_entries.options.async_configure(
            flow["flow_id"], {"next_step_id": "general"}
        )
        flow = await self.hass.config_entries.options.async_configure(
            flow["flow_id"],
            {
                "calendar": CAL,
                "checkin_time": "16:00:00",
                "checkout_time": "10:00:00",
                "start_offset": -90,
                "end_offset": 45,
                "lookahead_days": 60,
                "guests": 2,
                "invite_max_users": 3,
                "user_prefix": "Gæst",
                "local_only": False,
            },
        )
        self.assertEqual(flow["type"], "create_entry")
        self.assertEqual(entry.options["start_offset"], -90)
        self.assertEqual(entry.options["end_offset"], 45)
        self.assertEqual(entry.options["guests"], 2)
        self.assertEqual(entry.options["invite_max_users"], 3)
        self.assertFalse(entry.options["local_only"])
        self.assertEqual(entry.options["ignore_titles"], "")  # cleared field stays cleared
        self.assertEqual(entry.options["area_ids"], [self.living])  # other pages untouched

    async def options_page(self, page, form):
        flow = await self.hass.config_entries.options.async_init(self.entry.entry_id)
        flow = await self.hass.config_entries.options.async_configure(
            flow["flow_id"], {"next_step_id": page}
        )
        return await self.hass.config_entries.options.async_configure(flow["flow_id"], form)

    async def test_lock_page_checks_the_new_values_when_the_scripts_are_cleared(self):
        entry = await self.setup_entry(
            set_script="script.guest_set", clear_script="script.guest_clear"
        )
        other = (
            er.async_get(self.hass)
            .async_get_or_create("lock", "yale", "back", suggested_object_id="back_door")
            .entity_id
        )
        form = {
            "locks": [other],
            "slot_first": 5,
            "slot_count": 4,
            "pin_mode": "random",
            "pin_length": 6,
        }
        # both scripts cleared in the same step: this lock has no way to get a code any more
        result = await self.options_page("locks", form)
        self.assertEqual(result["errors"], {"base": "unsupported_lock"})
        self.assertEqual(entry.options["set_script"], "script.guest_set")
        result = await self.options_page("locks", {**form, "set_script": "script.guest_set"})
        self.assertEqual(result["errors"], {"base": "unsupported_lock"})  # one script is not enough
        result = await self.options_page(
            "locks",
            {**form, "set_script": "script.guest_set", "clear_script": "script.guest_clear"},
        )
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(entry.options["locks"], [other])

    async def test_logins_and_codes_never_go_to_a_notify_target_that_others_can_read(self):
        entry = await self.setup_entry(locks=[self.lock])
        everyone = []

        async def broadcast(call):
            everyone.append(call.data["message"])

        self.hass.services.async_register("notify", "notify", broadcast)
        for target, error in (
            ("notify.notify", "notify_shared"),
            ("notify.persistent_notification", "notify_shared"),
            ("persistent_notification.create", "notify_shared"),
            ("notify.nobody_at_all", "notify_unknown"),
            ("light.turn_on", "notify_unknown"),
        ):
            result = await self.options_page("notifications", {"notify": target, "send_mail": True})
            self.assertEqual(result["errors"], {"notify": error}, target)
        self.assertEqual(entry.options["notify"], "notify.phone")
        result = await self.options_page(
            "notifications", {"notify": " notify.phone ", "send_mail": True}
        )
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(entry.options["notify"], "notify.phone")
        # a target stored by an older version is not used either, and the owner is told why
        self.hass.config_entries.async_update_entry(
            entry, options={**entry.options, "notify": "notify.notify"}
        )
        await self.hass.async_block_till_done()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        self.assertEqual(everyone, [])
        self.assertEqual(self.pushed, [])
        self.assertIn("notify.notify can reach other people", self.notes[-1]["message"])
        # the owner picks his own phone: new logins and the code are sent there by themselves
        self.hass.config_entries.async_update_entry(
            entry, options={**entry.options, "notify": "notify.phone"}
        )
        await self.hass.async_block_till_done()
        await self.sync(at(25, 10, 5))
        creds = self.credentials()
        await async_get_provider(self.hass).async_validate_login(
            creds["username"], creds["password"]
        )
        self.assertEqual(self.pin(), self.zwave_calls[-1][1]["usercode"])

    async def test_lock_page_rejects_unsupported_locks_without_scripts(self):
        entry = await self.setup_entry()
        other = (
            er.async_get(self.hass)
            .async_get_or_create("lock", "yale", "back", suggested_object_id="back_door")
            .entity_id
        )
        flow = await self.hass.config_entries.options.async_init(entry.entry_id)
        flow = await self.hass.config_entries.options.async_configure(
            flow["flow_id"], {"next_step_id": "locks"}
        )
        form = {
            "locks": [other],
            "slot_first": 5,
            "slot_count": 4,
            "pin_mode": "random",
            "pin_length": 6,
        }
        flow = await self.hass.config_entries.options.async_configure(flow["flow_id"], form)
        self.assertEqual(flow["errors"], {"base": "unsupported_lock"})
        flow = await self.hass.config_entries.options.async_configure(
            flow["flow_id"], {**form, "locks": [self.lock]}
        )
        self.assertEqual(flow["type"], "create_entry")
        self.assertEqual(entry.options["slot_first"], 5)

    async def test_a_stay_can_be_added_by_hand_and_edited(self):
        entry = await self.setup_entry()
        flow = await self.hass.config_entries.subentries.async_init(
            (entry.entry_id, "stay"), context={"source": "user"}
        )
        self.assertEqual(flow["step_id"], "user")
        base = {
            "name": "Family visit",
            "start": "2026-12-26 14:00:00",
            "end": "2026-12-29 10:00:00",
            "guests": 1,
            "area_ids": [self.bedroom],
            "dashboards": ["calendar"],
            "start_offset": 0,
            "end_offset": 0,
            "pin": "12",
        }
        bad = await self.hass.config_entries.subentries.async_configure(flow["flow_id"], base)
        self.assertEqual(bad["errors"], {"pin": "invalid_pin"})
        bad = await self.hass.config_entries.subentries.async_configure(
            flow["flow_id"], {**base, "pin": "", "end": "2026-12-26 13:00:00"}
        )
        self.assertEqual(bad["errors"], {"base": "invalid_period"})
        done = await self.hass.config_entries.subentries.async_configure(
            flow["flow_id"], {**base, "pin": "4455"}
        )
        self.assertEqual(done["type"], "create_entry")
        await self.hass.async_block_till_done()
        await self.sync(at(23, 12))
        sub = self.stay()
        self.assertEqual(sub.data["source"], "manual")
        self.assertEqual(sub.data["pin"], "4455")
        self.assertTrue(
            self.hass.auth._store._groups[self.manager.info(sub.subentry_id)["group_id"]]
            .policy["entities"]["entity_ids"]
            .get(self.lamp_bedroom)
        )
        await self.sync(at(26, 14, 5))
        self.assertEqual(len(await self.guests()), 1)

        # edit: swap the area. The group follows immediately.
        edit = await self.hass.config_entries.subentries.async_init(
            (entry.entry_id, "stay"),
            context={"source": "reconfigure", "subentry_id": sub.subentry_id},
        )
        self.assertEqual(edit["step_id"], "reconfigure")
        done = await self.hass.config_entries.subentries.async_configure(
            edit["flow_id"], {**base, "area_ids": [self.living], "pin": ""}
        )
        self.assertEqual(done["type"], "abort")
        self.assertEqual(done["reason"], "reconfigure_successful")
        await self.sync()
        (guest,) = await self.guests()
        self.assertTrue(guest.permissions.check_entity(self.lamp_living, "control"))
        self.assertFalse(guest.permissions.check_entity(self.lamp_bedroom, "control"))

    async def test_calendar_stay_can_be_edited_without_losing_its_booking_data(self):
        entry = await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(23, 12))
        sub = self.stay()
        edit = await self.hass.config_entries.subentries.async_init(
            (entry.entry_id, "stay"),
            context={"source": "reconfigure", "subentry_id": sub.subentry_id},
        )
        self.assertNotIn("start", {k.schema for k in edit["data_schema"].schema})
        done = await self.hass.config_entries.subentries.async_configure(
            edit["flow_id"],
            {"guests": 2, "area_ids": [self.bedroom], "start_offset": -30, "end_offset": 30},
        )
        self.assertEqual(done["type"], "abort")
        changed = self.stay()
        self.assertEqual(changed.data["guests"], 2)
        self.assertEqual(changed.data["uid"], "abc@airbnb.com")
        self.assertEqual(changed.data["reservation_code"], "HMABC12345")
        await self.sync()
        self.assertEqual(self.manager.window(changed)[0], at(24, 14, 30))
        await self.sync(at(25, 10))
        self.assertEqual(len(await self.guests()), 2)

    async def test_the_guest_email_is_validated_saved_and_can_be_cleared(self):
        entry = await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(23, 12))
        sub = self.stay()

        async def submit(values):
            edit = await self.hass.config_entries.subentries.async_init(
                (entry.entry_id, "stay"),
                context={"source": "reconfigure", "subentry_id": sub.subentry_id},
            )
            return await self.hass.config_entries.subentries.async_configure(
                edit["flow_id"],
                {"guests": 1, "start_offset": 0, "end_offset": 0, **values},
            )

        bad = await submit({"guest_email": "not an address"})
        self.assertEqual(bad["errors"], {"guest_email": "invalid_email"})
        done = await submit({"guest_email": " guest@example.test ", "invite_max_users": 2})
        self.assertEqual(done["type"], "abort")
        self.assertEqual(self.stay().data["guest_email"], "guest@example.test")
        self.assertEqual(self.stay().data["invite_max_users"], 2)
        done = await submit({})  # field left empty = cleared; the limit is kept
        self.assertEqual(done["type"], "abort")
        self.assertEqual(self.stay().data["guest_email"], "")
        self.assertEqual(self.stay().data["invite_max_users"], 2)
        # a calendar sync must never wipe what the owner typed
        await submit({"guest_email": "guest@example.test"})
        await self.sync()
        self.assertEqual(self.stay().data["guest_email"], "guest@example.test")


class RemovalTests(HaCase):
    async def test_deleting_the_integration_removes_logins_groups_and_codes_and_restores_users(
        self,
    ):
        await self.setup_entry(locks=[self.lock])
        anna = await self.hass.auth.async_create_user("Anna", group_ids=[GROUP_ID_USER])
        self.calendar.events = [booking()]
        await self.sync(at(23, 12))
        sub = self.stay()
        self.hass.config_entries.async_update_subentry(
            self.entry, sub, data={**sub.data, "extra_user_ids": [anna.id]}
        )
        await self.sync(at(25, 10))
        group_id = self.manager.info(sub.subentry_id)["group_id"]
        self.assertEqual(len(await self.guests()), 2)
        await self.hass.config_entries.async_remove(self.entry.entry_id)
        await self.hass.async_block_till_done()
        remaining = await self.guests()
        self.assertEqual([u.id for u in remaining], [anna.id])
        self.assertEqual([g.id for g in anna.groups], [GROUP_ID_USER])
        self.assertFalse(access.group_exists(self.hass, group_id))
        self.assertEqual(self.zwave_calls[-1][0], "clear")
        self.assertEqual(async_get_provider(self.hass).data.users, [])

    async def test_deleting_a_stay_in_the_ui_removes_its_guests(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        sub = self.stay()
        group_id = self.manager.info(sub.subentry_id)["group_id"]
        self.hass.config_entries.async_remove_subentry(self.entry, sub.subentry_id)
        await self.hass.async_block_till_done()
        await self.sync()
        self.assertEqual(await self.guests(), [])
        self.assertFalse(access.group_exists(self.hass, group_id))
        # the booking is still in the calendar but the owner deleted it: it must not come back
        for _ in range(2):
            await self.sync()
        self.assertEqual(self.manager.stays(), {})
        self.assertEqual(await self.guests(), [])
        # a different booking still appears
        self.calendar.events.append(booking(uid="new@airbnb.com", start=(26, 12), end=(29, 12)))
        await self.sync()
        self.assertEqual([s.unique_id for s in self.manager.stays().values()], ["new@airbnb.com"])


BASE_URL = "http://127.0.0.1:18123"


class EndToEndTests(HaCase):
    """A real guest talks to the real HTTP and WebSocket API."""

    async def token_for(self, user):
        refresh = await self.hass.auth.async_create_refresh_token(user, "http://127.0.0.1/")
        return self.hass.auth.async_create_access_token(refresh)

    async def ws_call(self, token, message):
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(f"{BASE_URL}/api/websocket") as ws:
                self.assertEqual((await ws.receive_json())["type"], "auth_required")
                await ws.send_json({"type": "auth", "access_token": token})
                self.assertEqual((await ws.receive_json())["type"], "auth_ok")
                await ws.send_json({"id": 1, **message})
                return await ws.receive_json()

    async def rest_status(self, token, entity_id):
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"{BASE_URL}/api/states/{entity_id}",
                headers={"Authorization": f"Bearer {token}"},
            ) as response:
                return response.status

    async def test_a_guest_sees_and_reads_only_what_the_group_allows(self):
        await self.setup_entry()
        self.hass.states.async_set("sensor.house_secret", "42")
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        (guest,) = await self.guests()
        token = await self.token_for(guest)

        reply = await self.ws_call(token, {"type": "get_states"})
        seen = {state["entity_id"] for state in reply["result"]}
        self.assertEqual(seen, {self.lamp_living, self.door})

        self.assertEqual(await self.rest_status(token, self.lamp_living), 200)
        self.assertEqual(await self.rest_status(token, self.lamp_bedroom), 403)
        self.assertEqual(await self.rest_status(token, "sensor.house_secret"), 403)

        reply = await self.ws_call(token, {"type": "config/auth/list"})
        self.assertFalse(reply["success"])
        self.assertEqual(reply["error"]["code"], "unauthorized")

    async def test_a_guest_can_lock_and_unlock_the_door_but_never_reach_the_lock_itself(self):
        back = FakeLock()
        await self.hass.data[LOCK_DATA].async_add_entities([back])
        await self.setup_entry(extra_entities=[back.entity_id])
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        (guest,) = await self.guests()
        token = await self.token_for(guest)
        door = er.async_get(self.hass).async_get_entity_id(
            "lock", DOMAIN, access.door_unique_id(back.entity_id)
        )
        self.assertEqual(door, "lock.back_door_guests")
        self.assertEqual(self.hass.states.get(door).state, "locked")

        # the lock itself: no state, no unlocking, and none of the lock's own services
        reply = await self.ws_call(token, {"type": "get_states"})
        seen = {state["entity_id"] for state in reply["result"]}
        self.assertEqual(seen, {self.lamp_living, door})
        self.assertEqual(await self.rest_status(token, back.entity_id), 403)
        direct = {"type": "call_service", "domain": "lock", "service": "unlock"}
        reply = await self.ws_call(token, {**direct, "target": {"entity_id": back.entity_id}})
        self.assertFalse(reply["success"])
        self.assertIn("Unauthorized", reply["error"]["message"])
        self.assertEqual(back.operated, [])
        self.assertFalse(guest.permissions.check_entity(back.entity_id, "control"))
        self.assertFalse(guest.permissions.check_entity(back.entity_id, "read"))

        # the guest door: unlocks and locks the real lock, as Home Assistant itself
        reply = await self.ws_call(token, {**direct, "target": {"entity_id": door}})
        self.assertTrue(reply["success"], reply)
        await self.hass.async_block_till_done()
        self.assertEqual(back.operated, [("unlock", None)])
        self.assertEqual(self.hass.states.get(door).state, "unlocked")
        reply = await self.ws_call(
            token, {**direct, "service": "lock", "target": {"entity_id": door}}
        )
        self.assertTrue(reply["success"], reply)
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(door).state, "locked")

    async def test_a_lock_in_an_allowed_area_is_swapped_for_its_guest_door(self):
        er.async_get(self.hass).async_update_entity(self.lock, area_id=self.living)
        await self.setup_entry(extra_entities=[])
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        (guest,) = await self.guests()
        self.assertTrue(guest.permissions.check_entity(self.door, "control"))
        self.assertFalse(guest.permissions.check_entity(self.lock, "control"))
        self.assertEqual(self.hass.states.get(self.door).state, "locked")
        self.hass.states.async_set(self.lock, "unlocked")
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(self.door).state, "unlocked")

    async def test_the_guest_door_goes_when_no_guest_is_given_the_lock_any_more(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        door = self.door
        self.assertIsNotNone(self.hass.states.get(door))
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, "extra_entities": []}
        )
        sub = self.stay()
        self.hass.config_entries.async_update_subentry(
            self.entry, sub, data={**sub.data, "extra_entities": []}
        )
        await self.hass.async_block_till_done()
        await self.sync()
        self.assertIsNone(er.async_get(self.hass).async_get(door))
        self.assertIsNone(self.hass.states.get(door))
        (guest,) = await self.guests()
        self.assertFalse(guest.permissions.check_entity(door, "control"))

    async def test_guest_is_locked_out_the_moment_the_stay_ends(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        (guest,) = await self.guests()
        token = await self.token_for(guest)
        self.assertEqual(await self.rest_status(token, self.lamp_living), 200)
        await self.sync(at(28, 11, 1))
        self.assertEqual(await self.rest_status(token, self.lamp_living), 401)


class FakeSmtpClient:
    """Stands in for the SMTP integration's connection."""

    def __init__(self):
        self.sent = []
        self.fail = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send_message(self, message):
        if self.fail:
            raise OSError("mail server down")
        self.sent.append(message)


class InviteTests(HaCase):
    """The guest's own link: create extra logins for this stay only."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.hass.config.internal_url = "http://ha.test:8123"
        self.smtp = FakeSmtpClient()
        entry = SimpleNamespace(
            data={"sender": "house@example.test", "sender_name": "The house"},
            runtime_data=self.smtp,
        )
        patcher = patch.object(mail, "_smtp_entry", lambda hass: entry)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def open_stay(self, when=None, **options):
        await self.setup_entry(**options)
        self.calendar.events = [booking()]
        await self.sync(when or at(25, 10))
        sub = self.stay()
        return sub, self.manager.info(sub.subentry_id)

    def link(self, token):
        return f"{BASE_URL}{INVITE_PATH}/{token}"

    async def call(self, method, url, data=None, language="en"):
        async with aiohttp.ClientSession() as session:
            async with session.request(
                method, url, data=data, headers={"Accept-Language": language}
            ) as response:
                return response.status, await response.text()

    async def register(self, info, username="mum", password="correct horse", repeat=None):
        return await self.call(
            "POST",
            self.link(info["invite_token"]),
            {"username": username, "password": password, "password2": repeat or password},
        )

    async def set_stay(self, sub, **values):
        self.hass.config_entries.async_update_subentry(self.entry, sub, data={**sub.data, **values})
        await self.hass.async_block_till_done()
        await self.sync()

    async def test_the_link_shows_a_form_during_the_stay_and_nothing_before(self):
        sub, info = await self.open_stay(at(23, 12))
        self.assertEqual(info["status"], "upcoming")
        status, page = await self.call("GET", self.link(info["invite_token"]))
        self.assertEqual(status, 200)
        self.assertNotIn("<form", page)
        self.assertIn("opens", page)
        status, _ = await self.register(info)
        self.assertEqual(status, 200)  # the "not open yet" page, no login made
        self.assertEqual(await self.guests(), [])

        await self.sync(at(25, 10))
        status, page = await self.call("GET", self.link(info["invite_token"]))
        self.assertEqual(status, 200)
        self.assertIn("<form", page)
        self.assertIn("You can create 4 more", page)
        status, page = await self.call("GET", self.link(info["invite_token"]), language="da-DK")
        self.assertIn("Opret bruger", page)

    async def test_a_guest_creates_logins_that_can_only_use_the_stay_group(self):
        sub, info = await self.open_stay()
        status, page = await self.register(info, "Mum", "correct horse")
        self.assertEqual(status, 200, page)
        self.assertIn("Login created", page)
        self.assertIn("mum", page)
        invited = [u for u in await self.guests() if u.name.endswith("(mum)")]
        self.assertEqual(len(invited), 1)
        (mum,) = invited
        self.assertEqual([g.id for g in mum.groups], [info["group_id"]])
        self.assertFalse(mum.is_admin)
        self.assertTrue(mum.local_only)
        self.assertTrue(mum.permissions.check_entity(self.lamp_living, "control"))
        self.assertFalse(mum.permissions.check_entity(self.lamp_bedroom, "read"))
        await async_get_provider(self.hass).async_validate_login("mum", "correct horse")
        with self.assertRaises(InvalidAuth):
            await async_get_provider(self.hass).async_validate_login("mum", "wrong password")
        sidebar = (await async_user_store(self.hass, mum.id)).data["sidebar"]
        self.assertEqual(sidebar["panelOrder"], ["lovelace", "calendar"])

        token = await EndToEndTests.token_for(self, mum)
        reply = await EndToEndTests.ws_call(self, token, {"type": "get_states"})
        self.assertEqual({s["entity_id"] for s in reply["result"]}, {self.lamp_living, self.door})

    async def test_the_limit_is_enforced(self):
        sub, info = await self.open_stay()
        await self.set_stay(sub, invite_max_users=2)
        self.assertEqual((await self.register(info, "one"))[0], 200)
        self.assertEqual((await self.register(info, "two"))[0], 200)
        before = len(await self.guests())
        status, page = await self.register(info, "three")
        self.assertEqual(status, 200)
        self.assertIn("maximum", page)
        self.assertEqual(len(await self.guests()), before)
        status, page = await self.call("GET", self.link(info["invite_token"]))
        self.assertNotIn("<form", page)

    async def test_turned_off_with_zero(self):
        sub, info = await self.open_stay()
        await self.set_stay(sub, invite_max_users=0)
        status, page = await self.call("GET", self.link(info["invite_token"]))
        self.assertIn("turned off", page)
        before = len(await self.guests())
        await self.register(info, "sneaky")
        self.assertEqual(len(await self.guests()), before)

    async def test_bad_input_creates_nothing(self):
        sub, info = await self.open_stay()
        (auto,) = await self.guests()
        taken = info["created"][0]["username"]
        before = len(await self.guests())
        cases = [
            ("ab", "correct horse", None, "3 to 32"),  # username too short
            ("has space", "correct horse", None, "3 to 32"),
            ("fine", "short", None, "at least 8"),
            ("fine", "correct horse", "different one", "not the same"),
            (taken, "correct horse", None, "taken"),
            (taken.upper(), "correct horse", None, "taken"),
        ]
        for username, password, repeat, message in cases:
            status, page = await self.register(info, username, password, repeat)
            self.assertEqual(status, 400, (username, page))
            self.assertIn(message, page)
        self.assertEqual(len(await self.guests()), before)
        self.assertIsNotNone(auto)

    async def test_a_wrong_link_is_refused_and_guessing_is_throttled(self):
        sub, info = await self.open_stay()
        status, _ = await self.call("GET", self.link("not-a-real-token"))
        self.assertEqual(status, 404)
        status, _ = await self.call("POST", self.link("x"), {"username": "a"})
        self.assertEqual(status, 404)
        for _ in range(18):
            self.assertEqual((await self.call("GET", self.link("guess")))[0], 404)
        status, _ = await self.call("GET", self.link("guess"))
        self.assertEqual(status, 429)
        # the real guest behind the same address (a shared proxy) is not shut out
        status, page = await self.call("GET", self.link(info["invite_token"]))
        self.assertEqual(status, 200)
        self.assertIn("<form", page)
        self.assertEqual((await self.register(info, "mum"))[0], 200)
        self.assertEqual((await self.call("GET", self.link("guess")))[0], 429)

    async def test_everything_disappears_when_the_stay_ends(self):
        sub, info = await self.open_stay()
        token = info["invite_token"]
        await self.register(info, "mum")
        self.assertEqual(len(await self.guests()), 2)
        await self.sync(at(28, 11, 1))
        self.assertEqual(await self.guests(), [])
        status, _ = await self.call("GET", self.link(token))
        self.assertEqual(status, 404)

    async def test_the_window_closing_blocks_the_link_even_before_the_pass_runs(self):
        sub, info = await self.open_stay()
        self.clock["now"] = at(28, 11, 5).astimezone(ZoneInfo("UTC"))
        status, page = await self.call("GET", self.link(info["invite_token"]))
        self.assertIn("turned off", page)
        await self.register(info, "late")
        self.assertEqual(len(await self.guests()), 1)

    async def test_an_admin_cannot_move_an_invited_login_to_a_wider_group(self):
        sub, info = await self.open_stay()
        await self.register(info, "mum")
        (mum,) = [u for u in await self.guests() if u.name.endswith("(mum)")]
        await self.hass.auth.async_update_user(mum, group_ids=[GROUP_ID_USER])
        self.assertTrue(mum.permissions.check_entity(self.lamp_bedroom, "control"))
        await self.sync()
        self.assertEqual([g.id for g in mum.groups], [info["group_id"]])
        self.assertFalse(mum.permissions.check_entity(self.lamp_bedroom, "control"))

    async def test_the_link_is_the_encrypted_address_and_the_owner_is_warned_when_it_is_not(self):
        sub, info = await self.open_stay()
        self.assertIn(f"http://ha.test:8123{INVITE_PATH}/", self.pushed[-1])
        self.assertIn("not encrypted", self.pushed[-1])
        self.hass.config.external_url = "https://house.example.test"
        await self.manager.async_reset_credentials(sub.subentry_id)
        self.assertIn(f"https://house.example.test{INVITE_PATH}/", self.pushed[-1])
        self.assertNotIn("not encrypted", self.pushed[-1])
        self.assertNotIn("http://ha.test", self.pushed[-1])

    async def test_names_and_addresses_stay_out_of_the_log(self):
        await self.setup_entry(locks=[self.lock])

        async def no_answer(call):
            raise HomeAssistantError("lock asleep")

        self.hass.services.async_register("zwave_js", "set_lock_usercode", no_answer)
        self.smtp.fail = True
        self.calendar.events = [booking(summary="Jane Example")]
        await self.sync(at(23, 12))
        sub = self.stay()
        self.assertIn("Jane Example", sub.title)
        self.hass.config_entries.async_update_subentry(
            self.entry, sub, data={**sub.data, "guest_email": "jane@example.test"}
        )
        await self.hass.async_block_till_done()
        with self.assertLogs("custom_components.airbnb_guests", logging.INFO) as logs:
            await self.sync(at(25, 10))
            await self.sync(at(25, 10, 5))
        text = "\n".join(logs.output)
        self.assertIn("not mailed", text)
        self.assertIn("not written to", text)
        (guest,) = await self.guests()
        for private in ("Jane", "jane", "example.test", guest.name):
            self.assertNotIn(private, text)

    async def test_only_the_host_gets_the_link_and_the_password(self):
        sub, info = await self.open_stay()
        message = self.pushed[-1]
        self.assertIn(f"{INVITE_PATH}/{info['invite_token']}", message)
        self.assertIn("up to 4 more", message)
        shown = self.notes[-1]["message"]
        self.assertIn("sent to your notify service", shown)
        for secret in (info["invite_token"], self.credentials()["password"]):
            self.assertNotIn(secret, shown)

    async def test_without_a_notify_service_no_secret_is_shown(self):
        await self.setup_entry(notify="")
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        await self.sync(at(25, 16))
        self.assertEqual(self.pushed, [])
        shown = self.notes[-1]["message"]
        self.assertIn("not shown here", shown)
        self.assertNotIn("password `", shown)
        self.assertNotIn(INVITE_PATH, shown)

    async def test_invited_logins_survive_a_reload_of_the_integration(self):
        sub, info = await self.open_stay()
        await self.register(info, "mum")
        await self.hass.config_entries.async_reload(self.entry.entry_id)
        await self.hass.async_block_till_done()
        self.manager = self.entry.runtime_data
        await self.sync()
        self.assertEqual(len(await self.guests()), 2)
        again = self.manager.info(sub.subentry_id)
        self.assertEqual([r["username"] for r in again["invited"]], ["mum"])
        self.assertEqual(again["invite_token"], info["invite_token"])

    # --- mail ---------------------------------------------------------------------------------

    async def test_the_invitation_is_mailed_once_when_access_begins(self):
        sub, info = await self.open_stay(at(23, 12))
        await self.set_stay(sub, guest_email="guest@example.test")
        self.assertEqual(self.smtp.sent, [])  # nothing before the stay starts
        await self.sync(at(25, 10))
        (message,) = self.smtp.sent
        self.assertEqual(message["To"], "guest@example.test")
        self.assertIn("house@example.test", message["From"])
        body = message.get_content()
        self.assertIn(
            self.link(info["invite_token"]).replace(BASE_URL, "http://ha.test:8123"), body
        )
        self.assertIn("Hej!", body)
        self.assertIn("Hello!", body)
        self.assertIn("4", body)
        self.assertIn("mailed to guest@example.test", self.pushed[-1])
        await self.sync()
        await self.sync()
        self.assertEqual(len(self.smtp.sent), 1)
        self.assertTrue(self.manager.summary(sub.subentry_id)["invite_mailed"])

    async def test_a_new_address_gets_a_new_mail(self):
        sub, info = await self.open_stay()
        await self.set_stay(sub, guest_email="first@example.test")
        await self.set_stay(self.stay(), guest_email="second@example.test")
        self.assertEqual(
            [m["To"] for m in self.smtp.sent], ["first@example.test", "second@example.test"]
        )

    async def test_no_mail_without_an_address_or_when_switched_off(self):
        sub, info = await self.open_stay()
        await self.sync()
        self.assertEqual(self.smtp.sent, [])
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, "send_mail": False}
        )
        await self.hass.async_block_till_done()
        await self.set_stay(self.stay(), guest_email="guest@example.test")
        self.assertEqual(self.smtp.sent, [])

    async def test_a_failing_mail_server_is_retried_a_few_times_then_the_host_is_told(self):
        sub, info = await self.open_stay()
        self.smtp.fail = True
        await self.set_stay(sub, guest_email="guest@example.test")
        for _ in range(8):
            await self.sync()
        self.assertEqual(self.manager.info(sub.subentry_id)["mail_attempts"], 5)
        self.smtp.fail = False
        await self.sync()
        self.assertEqual(self.smtp.sent, [])  # given up, not hammering the server
        await self.manager.async_resend_invite(sub.subentry_id)  # the button starts over
        self.assertEqual(len(self.smtp.sent), 1)

    async def test_resetting_credentials_gives_a_new_link_and_mails_it(self):
        sub, info = await self.open_stay()
        await self.set_stay(sub, guest_email="guest@example.test")
        old = info["invite_token"]
        self.assertEqual(len(self.smtp.sent), 1)
        await self.manager.async_reset_credentials(sub.subentry_id)
        new = self.manager.info(sub.subentry_id)["invite_token"]
        self.assertNotEqual(old, new)
        self.assertEqual((await self.call("GET", self.link(old)))[0], 404)
        self.assertEqual((await self.call("GET", self.link(new)))[0], 200)
        self.assertEqual(len(self.smtp.sent), 2)
        self.assertIn(new, self.smtp.sent[1].get_content())

    async def test_resetting_credentials_deletes_the_logins_made_on_the_invitation_page(self):
        sub, info = await self.open_stay()
        await self.register(info, "mum")
        self.assertEqual(len(await self.guests()), 2)
        await self.manager.async_reset_credentials(sub.subentry_id)
        self.assertEqual(len(await self.guests()), 1)
        self.assertEqual(self.manager.info(sub.subentry_id)["invited"], [])
        self.assertEqual(self.manager.invite_status(sub.subentry_id)["state"], "open")

    async def test_without_the_smtp_integration_nothing_is_sent_and_nothing_breaks(self):
        sub, info = await self.open_stay()
        with patch.object(mail, "_smtp_entry", lambda hass: None):
            await self.set_stay(sub, guest_email="guest@example.test")
        self.assertEqual(self.smtp.sent, [])
        self.assertEqual(self.manager.info(sub.subentry_id)["mail_attempts"], 0)
        await self.sync()  # SMTP is available again: the mail goes out now
        self.assertEqual(len(self.smtp.sent), 1)


class PersistenceTests(HaCase):
    async def test_group_policy_and_membership_survive_a_home_assistant_restart(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        group_id = self.manager.info(self.stay().subentry_id)["group_id"]
        live = self.hass.auth._store
        await live._store.async_save(live._data_to_save())

        reloaded = AuthStore(self.hass)
        await reloaded.async_load()
        group = await reloaded.async_get_group(group_id)
        self.assertIsNotNone(group)
        self.assertFalse(group.system_generated)
        self.assertEqual(group.policy, live._groups[group_id].policy)
        guest = next(u for u in await reloaded.async_get_users() if u.name.startswith("Airbnb"))
        self.assertEqual([g.id for g in guest.groups], [group_id])
        self.assertTrue(guest.permissions.check_entity(self.lamp_living, "control"))
        self.assertFalse(guest.permissions.check_entity(self.lamp_bedroom, "read"))
        self.assertFalse(guest.is_admin)


class TextTests(unittest.TestCase):
    """The texts the owner reads in the forms."""

    def load(self, name):
        return json.loads((STRINGS / name).read_text(encoding="utf-8"))

    def keys(self, value, prefix=""):
        if not isinstance(value, dict):
            return {prefix}
        return set().union(*(self.keys(v, f"{prefix}/{k}") for k, v in value.items()))

    def test_both_translations_have_every_text_and_the_danish_buttons_are_danish(self):
        strings, english, danish = (
            self.load("strings.json"),
            self.load("translations/en.json"),
            self.load("translations/da.json"),
        )
        self.assertEqual(strings, english)
        self.assertEqual(self.keys(strings), self.keys(danish))
        for key in ("reset_credentials", "send_invite"):
            self.assertNotEqual(
                danish["entity"]["button"][key]["name"], english["entity"]["button"][key]["name"]
            )

    def test_pauses_between_retries_grow_and_stop_at_an_hour(self):
        self.assertEqual(
            [retry_delay(n) for n in (1, 2, 3, 4, 7, 30)], [60, 120, 240, 480, 3600, 3600]
        )

    def test_a_user_stored_in_two_stays_by_an_older_version_stays_in_one(self):
        stays = {
            "a": {"attached": {"u1": {"group_ids": ["system-read-only"]}}},
            "b": {"attached": {"u1": {"group_ids": [f"{DOMAIN}_a"]}, "u2": {"group_ids": []}}},
        }
        repair_double_attached(stays)
        self.assertEqual(stays["a"]["attached"], {"u1": {"group_ids": ["system-read-only"]}})
        self.assertEqual(stays["b"]["attached"], {"u2": {"group_ids": []}})


class EngineTests(HaCase):
    """What happens when a lock, the calendar, a message or Home Assistant itself fails."""

    async def test_a_login_and_a_code_are_on_disk_before_the_next_step(self):
        await self.setup_entry(locks=[self.lock])
        saved = self.record_saves()
        seen = {}

        async def set_code(call):
            seen["disk"] = copy.deepcopy(saved[-1])  # what a restart right now would find
            self.zwave_calls.append(("set", dict(call.data)))

        self.hass.services.async_register("zwave_js", "set_lock_usercode", set_code)
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        (guest,) = await self.guests()
        (info,) = seen["disk"]["stays"].values()
        self.assertEqual([rec["user_id"] for rec in info["created"]], [guest.id])
        self.assertEqual(info["slot"], 10)
        self.assertEqual(info["locks"], {self.lock: None})  # on record before the write

    async def test_a_reload_waits_for_work_in_progress(self):
        await self.setup_entry(locks=[self.lock])
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_set(call):
            started.set()
            await release.wait()
            self.zwave_calls.append(("set", dict(call.data)))

        self.hass.services.async_register("zwave_js", "set_lock_usercode", slow_set)
        self.calendar.events = [booking()]
        self.clock["now"] = at(25, 10).astimezone(UTC)
        work = asyncio.create_task(self.manager.async_reconcile())
        await started.wait()
        reload = asyncio.create_task(self.hass.config_entries.async_reload(self.entry.entry_id))
        await asyncio.sleep(0.3)
        self.assertFalse(reload.done())  # the code is still on its way to the lock
        release.set()
        await work
        await reload
        await self.hass.async_block_till_done()
        (info,) = self.entry.runtime_data.data["stays"].values()
        self.assertEqual(info["locks"], {self.lock: self.zwave_calls[-1][1]["usercode"]})

    async def test_a_code_that_cannot_be_removed_at_uninstall_is_remembered_and_reported(self):
        await self.setup_entry(locks=[self.lock])
        fail = {"clear": True}

        async def flaky_clear(call):
            if fail["clear"]:
                raise HomeAssistantError("lock asleep")
            self.zwave_calls.append(("clear", dict(call.data)))

        self.hass.services.async_register("zwave_js", "clear_lock_usercode", flaky_clear)
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        pin = self.pin()
        await self.hass.config_entries.async_remove(self.entry.entry_id)
        await self.hass.async_block_till_done()
        self.assertEqual(await self.guests(), [])
        note = self.note(NOTE_PENDING_CLEARS)
        self.assertIn(self.lock, note["message"])
        self.assertIn("code slot 10", note["message"])
        self.assertNotIn(pin, note["message"])
        # a new install finds the list and goes on trying
        self.calendar.events = []
        await self.setup_entry(locks=[self.lock])
        self.assertEqual(self.manager.data["pending_clears"], [{"lock": self.lock, "slot": 10}])
        fail["clear"] = False
        await self.sync(at(25, 11))
        self.assertEqual(self.zwave_calls[-1], ("clear", {"entity_id": self.lock, "code_slot": 10}))
        self.assertEqual(self.manager.data["pending_clears"], [])
        self.assertIn(NOTE_PENDING_CLEARS, self.dismissed)

    async def test_a_code_the_lock_never_confirmed_is_wiped_all_the_same(self):
        await self.setup_entry(locks=[self.lock])
        written = []

        async def late_set(call):
            written.append(dict(call.data))  # the code went in, the answer never came
            raise HomeAssistantError("timeout")

        self.hass.services.async_register("zwave_js", "set_lock_usercode", late_set)
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        self.assertEqual(len(written), 1)
        await self.sync(at(28, 12))
        self.assertEqual(self.zwave_calls, [("clear", {"entity_id": self.lock, "code_slot": 10})])

    async def test_a_pass_asked_for_during_other_work_is_run_afterwards(self):
        await self.setup_entry(locks=[self.lock])
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        sid = self.stay().subentry_id
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_set(call):
            started.set()
            await release.wait()

        self.hass.services.async_register("zwave_js", "set_lock_usercode", slow_set)
        reset = asyncio.create_task(self.manager.async_reset_credentials(sid))
        await started.wait()
        # the stay ends while the reset is busy with the lock: the departure must not be lost
        self.clock["now"] = at(28, 11, 5).astimezone(UTC)
        departure = asyncio.create_task(self.manager.async_reconcile())
        await asyncio.sleep(0.1)
        release.set()
        await reset
        await departure
        await self.hass.async_block_till_done()
        self.assertEqual(await self.guests(), [])
        self.assertEqual(self.manager.stays(), {})

    async def test_an_urgent_request_is_not_held_back_by_a_retry_that_waits(self):
        await self.setup_entry()
        await self.sync(at(23, 12))
        await self.settle()
        reads = self.calendar.reads
        self.manager.async_request_reconcile(delay=600)  # a retry far in the future
        self.manager.async_request_reconcile()  # the stay's own clock rings
        await asyncio.sleep(0.2)
        await self.hass.async_block_till_done()
        self.assertEqual(self.calendar.reads, reads + 1)

    async def test_an_error_in_one_stay_does_not_stop_the_others(self):
        await self.setup_entry()
        self.calendar.events = [
            booking(uid="a@airbnb.com", start=(24, 12), end=(28, 12)),
            booking(uid="b@airbnb.com", start=(24, 12), end=(26, 12)),
        ]
        await self.sync(at(25, 10))
        self.assertEqual(len(await self.guests()), 2)
        broken = self.booked("a@airbnb.com").subentry_id
        original = GuestManager._reconcile_stay

        async def faulty(manager, sid, *args):
            if sid == broken:
                raise RuntimeError("boom")
            return await original(manager, sid, *args)

        saved = self.record_saves()
        with (
            patch.object(GuestManager, "_reconcile_stay", faulty),
            self.assertLogs("custom_components.airbnb_guests", "ERROR"),
        ):
            await self.sync(at(26, 11, 5))
        # the stay after the broken one was over: it is taken down and that is saved
        self.assertIsNone(self.booked("b@airbnb.com"))
        self.assertEqual(len(await self.guests()), 1)
        self.assertEqual(list(saved[-1]["stays"]), [broken])

    async def test_the_owner_is_told_when_the_booking_of_guests_in_the_house_disappears(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        sid = self.stay().subentry_id
        password = self.credentials()["password"]
        self.calendar.events = []  # the only booking is cancelled during the stay
        for minutes in (0, 15):
            await self.sync(at(25, 11, minutes))
        self.assertIsNone(self.note(f"{DOMAIN}_missing_{sid}"))
        await self.sync(at(25, 11, 30))
        note = self.notes[-1]
        self.assertEqual(note["id"], f"{DOMAIN}_missing_{sid}")
        self.assertIn("no longer in the calendar", note["message"])
        self.assertIn("delete the stay", note["message"])
        self.assertNotIn(password, note["message"])
        told = len(self.notes)
        await self.sync(at(27, 10))  # two days on: access continues and nobody is nagged
        self.assertEqual(len(await self.guests()), 1)
        self.assertEqual(len(self.notes), told)
        self.calendar.events = [booking()]  # it was an error in the calendar after all
        await self.sync(at(27, 10, 30))
        self.assertIn(f"{DOMAIN}_missing_{sid}", self.dismissed)

    async def test_disabling_removes_access_and_enabling_brings_it_back(self):
        await self.setup_entry(locks=[self.lock])
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        first = self.credentials()
        provider = async_get_provider(self.hass)
        await self.hass.config_entries.async_set_disabled_by(
            self.entry.entry_id, ConfigEntryDisabler.USER
        )
        await self.hass.async_block_till_done()
        self.assertEqual(await self.guests(), [])
        self.assertEqual(self.zwave_calls[-1], ("clear", {"entity_id": self.lock, "code_slot": 10}))
        self.assertEqual(len(self.entry.subentries), 1)  # the stay and its settings are kept
        with self.assertRaises(InvalidAuth):
            await provider.async_validate_login(first["username"], first["password"])
        await self.hass.config_entries.async_set_disabled_by(self.entry.entry_id, None)
        await self.hass.async_block_till_done()
        self.manager = self.entry.runtime_data
        await self.sync(at(25, 11))
        self.assertEqual(len(await self.guests()), 1)
        second = self.credentials()
        await provider.async_validate_login(second["username"], second["password"])
        self.assertEqual(self.zwave_calls[-1][0], "set")
        self.assertEqual(self.zwave_calls[-1][1]["usercode"], self.pin())

    async def test_logins_that_could_not_be_sent_are_sent_again_with_new_passwords(self):
        await self.setup_entry(locks=[self.lock])
        down = {"phone": True, "tries": 0}

        async def push(call):
            down["tries"] += 1
            if down["phone"]:
                raise HomeAssistantError("phone unreachable")
            self.pushed.append(call.data["message"])

        self.hass.services.async_register("notify", "phone", push)
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        await self.sync()
        await self.sync(at(25, 10, 0) + timedelta(seconds=30))
        self.assertEqual(down["tries"], 1)  # not hammered: the next try waits a minute
        self.assertEqual(self.pushed, [])
        shown = self.notes[-1]["message"]
        self.assertIn("could not be sent to notify.phone", shown)
        self.assertNotIn("Choose a notify service", shown)  # one is chosen: do not say otherwise
        (guest,) = await self.guests()
        down["phone"] = False
        await self.sync(at(25, 10, 5))
        (again,) = await self.guests()
        self.assertEqual(guest.id, again.id)
        creds = self.credentials()
        await async_get_provider(self.hass).async_validate_login(
            creds["username"], creds["password"]
        )
        self.assertEqual(self.pin(), self.zwave_calls[-1][1]["usercode"])
        self.assertIn("sent to your notify service", self.notes[-1]["message"])
        sent = len(self.pushed)
        await self.sync(at(25, 10, 10))
        self.assertEqual(len(self.pushed), sent)  # delivered once, not again

    async def test_a_dead_lock_is_tried_less_and_less_and_the_other_lock_is_left_alone(self):
        dead = (
            er.async_get(self.hass)
            .async_get_or_create("lock", "zwave_js", "garage", suggested_object_id="garage")
            .entity_id
        )
        attempts = []

        async def set_code(call):
            attempts.append(call.data["entity_id"])
            if call.data["entity_id"] == dead:
                raise HomeAssistantError("no answer")

        self.hass.services.async_register("zwave_js", "set_lock_usercode", set_code)
        await self.setup_entry(locks=[self.lock, dead])
        self.calendar.events = [booking()]
        for minute in range(61):
            await self.sync(at(25, 10) + timedelta(minutes=minute))
        self.assertEqual(attempts.count(self.lock), 1)
        self.assertEqual(attempts.count(dead), 6)  # after 0, 1, 3, 7, 15 and 31 minutes
        await self.hass.services.async_call(DOMAIN, "refresh", {}, blocking=True)
        self.assertEqual(attempts.count(dead), 7)  # the owner asked: tried at once
        self.assertEqual(attempts.count(self.lock), 1)

    async def test_a_registry_change_updates_the_rights_only_and_nothing_is_written_twice(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        (guest,) = await self.guests()
        while self.manager._rights_debounce is not None:  # let earlier changes settle first
            await asyncio.sleep(0.2)
        await self.settle()
        reads = self.calendar.reads
        saved = self.record_saves()
        with patch("custom_components.airbnb_guests.manager.REGISTRY_DELAY", 0):
            er.async_get(self.hass).async_update_entity(self.lamp_bedroom, area_id=self.living)
            await asyncio.sleep(0.2)
            await self.hass.async_block_till_done()
        self.assertTrue(guest.permissions.check_entity(self.lamp_bedroom, "control"))
        self.assertEqual(self.calendar.reads, reads)  # no full pass
        await self.sync()
        await self.sync()
        self.assertEqual(saved, [])  # nothing changed, so nothing was written to disk

    async def test_a_deleted_booking_is_remembered_through_a_bad_read_and_forgotten_in_time(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(23, 12))
        self.hass.config_entries.async_remove_subentry(self.entry, self.stay().subentry_id)
        await self.hass.async_block_till_done()
        await self.sync()
        other = booking(uid="other@airbnb.com", start=(10, 1), end=(12, 1))
        self.calendar.events = [other]  # one read without the booking
        await self.sync(at(23, 13))
        self.calendar.events = [booking(), other]
        await self.sync(at(23, 14))
        self.assertIsNone(self.booked())  # still deleted
        self.calendar.events = [other]
        await self.sync(at(23, 15) + timedelta(days=29))
        self.assertEqual(self.manager.data["dismissed"], ["abc@airbnb.com"])
        await self.sync(at(23, 15) + timedelta(days=31))
        self.assertEqual(self.manager.data["dismissed"], [])
        self.assertEqual(self.manager.data["dismissed_at"], {})

    async def test_data_stored_by_version_0_3_0_loads_and_nothing_is_taken_from_the_guest(self):
        await self.setup_entry(locks=[self.lock])
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        creds = self.credentials()
        (guest,) = await self.guests()
        old = copy.deepcopy(self.manager.data)
        old.pop("dismissed_at")
        for info in old["stays"].values():
            for key in ("pin_random", "missing_since", "missing_counted", "missing_notified"):
                info.pop(key)
            info.pop("unsent")
            for rec in info["created"]:
                rec.pop("sent")
        await self.manager._store.async_save(old)
        pushes, calls = len(self.pushed), len(self.zwave_calls)
        await self.reload()
        await self.sync(at(25, 11))
        (again,) = await self.guests()
        self.assertEqual(guest.id, again.id)
        self.assertEqual(len(self.pushed), pushes)
        self.assertEqual(len(self.zwave_calls), calls)
        await async_get_provider(self.hass).async_validate_login(
            creds["username"], creds["password"]
        )

    async def test_only_an_administrator_can_start_a_refresh(self):
        await self.setup_entry()
        await self.sync(at(23, 12))
        kid = await self.hass.auth.async_create_user("Kid", group_ids=[GROUP_ID_USER])
        await self.settle()
        reads = self.calendar.reads
        with self.assertRaises(Unauthorized):
            await self.hass.services.async_call(
                DOMAIN, "refresh", {}, blocking=True, context=Context(user_id=kid.id)
            )
        self.assertEqual(self.calendar.reads, reads)
        await self.hass.services.async_call(
            DOMAIN, "refresh", {}, blocking=True, context=Context(user_id=self.owner.id)
        )
        self.assertEqual(self.calendar.reads, reads + 1)


class OverlapTests(HaCase):
    """An existing user can be attached to one stay at a time."""

    async def two_stays(self):
        await self.setup_entry()
        self.calendar.events = [
            booking(uid="a@airbnb.com", start=(24, 12), end=(28, 12)),
            booking(uid="b@airbnb.com", start=(26, 12), end=(30, 12)),
        ]
        await self.sync(at(23, 12))
        return self.booked("a@airbnb.com"), self.booked("b@airbnb.com")

    async def edit(self, sub, users):
        flow = await self.hass.config_entries.subentries.async_init(
            (self.entry.entry_id, "stay"),
            context={"source": "reconfigure", "subentry_id": sub.subentry_id},
        )
        return await self.hass.config_entries.subentries.async_configure(
            flow["flow_id"],
            {"guests": 0, "start_offset": 0, "end_offset": 0, "extra_user_ids": users},
        )

    async def test_the_form_refuses_a_user_who_is_in_an_overlapping_stay(self):
        first, second = await self.two_stays()
        anna = await self.hass.auth.async_create_user("Anna", group_ids=[GROUP_ID_READ_ONLY])
        self.assertEqual((await self.edit(first, [anna.id]))["type"], "abort")
        refused = await self.edit(second, [anna.id])
        self.assertEqual(refused["errors"], {"extra_user_ids": "user_in_other_stay"})
        self.assertEqual(self.booked("b@airbnb.com").data["extra_user_ids"], [])

    async def test_a_user_in_two_stays_is_never_given_more_rights_afterwards(self):
        first, second = await self.two_stays()
        anna = await self.hass.auth.async_create_user("Anna", group_ids=[GROUP_ID_READ_ONLY])
        self.assertFalse(anna.permissions.check_entity(self.lamp_bedroom, "control"))
        for sub in (first, second):  # as stored by a version without the check in the form
            self.hass.config_entries.async_update_subentry(
                self.entry, sub, data={**sub.data, "guests": 0, "extra_user_ids": [anna.id]}
            )
        await self.sync(at(27, 10))  # both stays are running
        group_a = self.manager.info(first.subentry_id)["group_id"]
        group_b = self.manager.info(second.subentry_id)["group_id"]
        self.assertEqual([g.id for g in anna.groups], [group_a])
        self.assertEqual(self.manager.info(second.subentry_id)["attached"], {})
        await self.sync()
        self.assertEqual([g.id for g in anna.groups], [group_a])  # not moved back and forth
        await self.sync(at(28, 12))  # the first stay ends: the second takes the user over
        await self.sync()
        self.assertEqual([g.id for g in anna.groups], [group_b])
        await self.sync(at(30, 12))
        self.assertEqual([g.id for g in anna.groups], [GROUP_ID_READ_ONLY])
        self.assertFalse(anna.permissions.check_entity(self.lamp_bedroom, "control"))


class ScriptLockTests(HaCase):
    """Locks that are driven by the owner's two scripts, with real scripts."""

    extra_config = {
        "script": {
            "guest_set_code": {
                "sequence": [
                    # the example from the guides: run only when no user is behind the call
                    {"condition": "template", "value_template": "{{ context.user_id is none }}"},
                    {
                        "action": "test.record",
                        "data": {
                            "what": "set",
                            "lock_entity": "{{ lock_entity }}",
                            "slot": "{{ slot }}",
                            "code": "{{ code }}",
                        },
                    },
                ]
            },
            "guest_clear_code": {
                "sequence": [
                    {"condition": "template", "value_template": "{{ context.user_id is none }}"},
                    {
                        "action": "test.record",
                        "data": {
                            "what": "clear",
                            "lock_entity": "{{ lock_entity }}",
                            "slot": "{{ slot }}",
                        },
                    },
                ]
            },
            "broken_set_code": {"sequence": [{"action": "test.fail"}]},
        }
    }

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.recorded = []

        async def record(call):
            self.recorded.append(dict(call.data))

        async def fail(call):
            raise HomeAssistantError("the lock said no")

        self.hass.services.async_register("test", "record", record)
        self.hass.services.async_register("test", "fail", fail)
        self.other = (
            er.async_get(self.hass)
            .async_get_or_create("lock", "yale", "back", suggested_object_id="back_door")
            .entity_id
        )

    async def test_scripts_work_after_their_entity_id_was_changed(self):
        er.async_get(self.hass).async_update_entity(
            "script.guest_set_code", new_entity_id="script.door_code_on"
        )
        await self.hass.async_block_till_done()
        await self.setup_entry(
            set_script="script.door_code_on", clear_script="script.guest_clear_code"
        )
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, "locks": [self.other]}
        )
        await self.hass.async_block_till_done()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        (written,) = self.recorded
        self.assertEqual(
            (written["what"], written["lock_entity"], written["slot"]), ("set", self.other, 10)
        )
        self.assertEqual(str(written["code"]).zfill(6), self.pin())
        await self.sync(at(28, 12))
        self.assertEqual(
            self.recorded[-1], {"what": "clear", "lock_entity": self.other, "slot": 10}
        )

    async def test_a_script_that_fails_is_not_taken_for_a_written_code(self):
        await self.setup_entry(
            set_script="script.broken_set_code", clear_script="script.guest_clear_code"
        )
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, "locks": [self.other]}
        )
        await self.hass.async_block_till_done()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        self.assertEqual(self.manager.info(self.stay().subentry_id)["locks"], {self.other: None})
        self.assertIn("could not be written yet", self.pushed[-1])

    async def test_the_example_condition_stops_a_script_that_a_user_runs(self):
        kid = await self.hass.auth.async_create_user("Kid", group_ids=[GROUP_ID_USER])
        variables = {"lock_entity": self.other, "slot": 12, "code": "111111", "name": "x"}
        as_kid = Context(user_id=kid.id)
        await self.hass.services.async_call(
            "script", "guest_set_code", variables, blocking=True, context=as_kid
        )
        await self.hass.services.async_call(
            "script",
            "turn_on",
            {"entity_id": "script.guest_set_code", "variables": variables},
            blocking=True,
            context=as_kid,
        )
        await self.hass.async_block_till_done()
        self.assertEqual(self.recorded, [])
        # the integration calls the script without a user: it runs
        await locks.async_set_code(
            self.hass,
            {"set_script": "script.guest_set_code", "clear_script": "script.guest_clear_code"},
            self.other,
            12,
            "111111",
            "x",
        )
        self.assertEqual(len(self.recorded), 1)


class Client:
    """One websocket connection of one user, like the one a browser keeps open."""

    def __init__(self, ws):
        self.ws = ws
        self.last = 0
        self.events = []

    async def call(self, **message):
        """Send a command and return its reply. Events that arrive meanwhile are kept."""
        self.last += 1
        await self.ws.send_json({"id": self.last, **message})
        while True:
            reply = await asyncio.wait_for(self.ws.receive_json(), 10)
            if reply.get("type") == "result" and reply["id"] == self.last:
                return reply
            self.events.append(reply)

    async def listen(self, seconds=0.4):
        """Wait a moment and return the events that have arrived since the last look."""
        try:
            while True:
                self.events.append(await asyncio.wait_for(self.ws.receive_json(), seconds))
        except TimeoutError:
            pass
        events, self.events = self.events, []
        return [event["event"] for event in events if event.get("type") == "event"]


class ApiCase(HaCase):
    """A guest, an ordinary user of the house and the owner talk to the real API."""

    real_notifications = True

    async def token_for(self, user):
        refresh = await self.hass.auth.async_create_refresh_token(user, "http://127.0.0.1/")
        return self.hass.auth.async_create_access_token(refresh)

    @contextlib.asynccontextmanager
    async def connect(self, user):
        token = await self.token_for(user)
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(f"{BASE_URL}/api/websocket") as ws:
                await ws.receive_json()
                await ws.send_json({"type": "auth", "access_token": token})
                self.assertEqual((await ws.receive_json())["type"], "auth_ok")
                yield Client(ws)

    async def ask(self, user, **message):
        async with self.connect(user) as client:
            return await client.call(**message)

    async def http(self, user, method, path, **kwargs):
        headers = {"Authorization": f"Bearer {await self.token_for(user)}"} if user else {}
        async with aiohttp.ClientSession() as session:
            async with session.request(
                method, f"{BASE_URL}{path}", headers=headers, allow_redirects=False, **kwargs
            ) as response:
                return response.status, await response.text()

    async def house(self):
        """A house with a guest in it, the next booking in the calendar, and a housemate."""
        from homeassistant.components import persistent_notification
        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers import floor_registry as fr
        from homeassistant.helpers import label_registry as lr

        await self.setup_entry()
        registry = er.async_get(self.hass)
        devices = dr.async_get(self.hass)
        areas = ar.async_get(self.hass)
        ground = fr.async_get(self.hass).async_create("Ground floor").floor_id
        upstairs = fr.async_get(self.hass).async_create("Private floor").floor_id
        areas.async_update(self.living, floor_id=ground)
        areas.async_update(self.bedroom, floor_id=upstairs)
        for_guests = lr.async_get(self.hass).async_create("For guests").label_id
        private = lr.async_get(self.hass).async_create("Private things").label_id
        self.living_device = devices.async_get_or_create(
            config_entry_id=self.entry.entry_id,
            identifiers={("test", "living")},
            name="Living room lamp",
        ).id
        self.bedroom_device = devices.async_get_or_create(
            config_entry_id=self.entry.entry_id,
            identifiers={("test", "bedroom")},
            name="Secret bedroom gadget",
        ).id
        registry.async_update_entity(
            self.lamp_living, device_id=self.living_device, labels={for_guests}
        )
        registry.async_update_entity(
            self.lamp_bedroom, device_id=self.bedroom_device, labels={private}
        )
        self.hass.states.async_set("sensor.house_secret", "swordfish")
        persistent_notification.async_create(
            self.hass, "The alarm code is swordfish", title="House", notification_id="house"
        )
        following = CalendarEvent(
            start=date(2026, 12, 29),
            end=date(2026, 12, 31),
            summary="Reserved",
            description=(
                "Reservation URL: https://www.airbnb.com/hosting/reservations/details/HMNEXT99999\n"
                "Phone Number (Last 4 Digits): 9876"
            ),
            uid="next@airbnb.com",
        )
        self.calendar.events = [booking(), following]
        await self.sync(at(25, 10))
        self.guest = next(u for u in await self.guests() if u.name.startswith("Airbnb"))
        self.kid = await self.hass.auth.async_create_user("Kid", group_ids=[GROUP_ID_USER])
        self.mine = {self.lamp_living, self.door}

    # what would give the next guests away, and what belongs to the rest of the house
    NEXT = ("HMNEXT99999", "hmnext99999", "Digits): 9876", "29/12", "next@airbnb.com")
    HOUSE = (
        "swordfish",
        "bedroom_lamp",
        "Secret bedroom gadget",
        "Private floor",
        "Private things",
    )


class GuardTests(ApiCase):
    """A guest reaches their own entities and nothing else, whatever they ask for."""

    extra_config = {
        "search": {},
        "script": {
            "open_the_safe": {"sequence": [{"action": "test.record", "data": {"what": "safe"}}]}
        },
    }

    READS = (
        {"type": "get_states"},
        {"type": "get_config"},
        {"type": "get_services"},
        {"type": "get_panels"},
        {"type": "config/entity_registry/list"},
        {"type": "config/entity_registry/list_for_display"},
        {"type": "config/device_registry/list"},
        {"type": "config/area_registry/list"},
        {"type": "config/floor_registry/list"},
        {"type": "config/label_registry/list"},
        {"type": "persistent_notification/get"},
        {"type": "config_entries/get"},
        {"type": "lovelace/dashboards/list"},
        {"type": "entity/source"},
        {"type": "search/related", "item_type": "area", "item_id": "bedroom"},
        {"type": "config/entity_registry/get", "entity_id": "light.bedroom_lamp"},
        {"type": "config/entity_registry/get_entries", "entity_ids": ["light.bedroom_lamp"]},
        {"type": "manifest/list"},
        {"type": "frontend/get_system_data", "key": "home"},
    )
    PAGES = (
        "/api/states",
        "/api/config",
        "/api/services",
        "/api/components",
        "/api/calendars",
        f"/api/calendars/{CAL}?start=2026-12-01T00:00:00Z&end=2027-01-31T00:00:00Z",
        "/api/config/config_entries/entry",
        "/api/states/sensor.house_secret",
    )
    TEMPLATE = (
        "{{ states('sensor.house_secret') }} {{ states | map(attribute='entity_id') | list }} "
        "{{ state_attr('calendar.airbnb_test', 'friendly_name') }}"
    )

    async def everything(self, user):
        """All that a user can get out of Home Assistant by asking, as one long text."""
        found = []
        async with self.connect(user) as client:
            for message in self.READS:
                found.append(json.dumps(await client.call(**message), default=str))
            found.append(
                json.dumps(await client.call(type="render_template", template=self.TEMPLATE))
            )
            found.append(json.dumps(await client.call(type="persistent_notification/subscribe")))
            for event_type in sorted(guard.EVENT_RULES):
                await client.call(type="subscribe_events", event_type=event_type)
            # things happen in the house while the user listens
            self.hass.states.async_set("sensor.house_secret", "swordfish again")
            er.async_get(self.hass).async_update_entity(
                self.lamp_bedroom, name="Bedroom lamp swordfish"
            )
            found.append(json.dumps(await client.listen(0.6), default=str))
        for path in self.PAGES:
            found.append(str(await self.http(user, "GET", path)))
        return "\n".join(found)

    async def test_nothing_about_the_next_guests_or_the_rest_of_the_house_reaches_a_guest(self):
        await self.house()
        seen = await self.everything(self.guest)
        for marker in (*self.NEXT, *self.HOUSE, CAL):
            self.assertNotIn(marker, seen, marker)
        # the same questions from somebody who lives in the house are answered as always:
        # this is what a guest could read before the guard, and what the test would catch
        told = await self.everything(self.kid)
        for marker in (*self.NEXT, *self.HOUSE, CAL):
            self.assertIn(marker, told, marker)

    async def test_every_command_and_address_a_guest_can_reach_was_looked_at(self):
        from homeassistant.auth.permissions.events import SUBSCRIBE_ALLOWLIST

        await self.house()
        handlers = self.hass.data["websocket_api"]
        open_to_guests = {
            command
            for command, (handler, _) in handlers.items()
            if getattr(handler, guard._MARK, None) is None
        }
        self.assertLessEqual(open_to_guests, guard.PASS)
        self.assertEqual(set(guard.EVENT_RULES), {str(event) for event in SUBSCRIBE_ALLOWLIST})
        refused = sorted(set(handlers) - guard.PASS - set(guard.RULES))
        self.assertGreater(len(refused), 40)
        # the handler itself refuses, whatever the message looks like
        for command in refused:
            answers = []
            connection = SimpleNamespace(
                user=self.guest, send_error=lambda *args, answers=answers: answers.append(args[1])
            )
            handlers[command][0](self.hass, connection, {"id": 1, "type": command})
            self.assertEqual(answers, ["unauthorized"], command)
        # and so it is over the wire
        async with self.connect(self.guest) as client:
            for command in refused:
                reply = await client.call(type=command)
                self.assertFalse(reply["success"], command)
                self.assertIn(reply["error"]["code"], ("unauthorized", "invalid_format"), command)
        # HTTP: every address that is not on the short list answers a guest with 403
        token = await self.token_for(self.guest)
        headers = {"Authorization": f"Bearer {token}"}
        checked = 0
        async with aiohttp.ClientSession() as session:
            for route in self.hass.http.app.router.routes():
                if isinstance(route.resource, StaticResource):
                    continue
                self.assertIsNotNone(getattr(route.handler, guard._MARK, None), route)
                path = route.resource.canonical
                method = "GET" if route.method == "*" else route.method
                if path in guard.HTTP_READ or path == guard.HTTP_CALL_SERVICE:
                    continue
                if method not in ("GET", "POST", "PUT", "DELETE"):
                    continue
                url = BASE_URL + re.sub(r"\{[^}]+\}", "0", path)
                async with session.request(
                    method, url, headers=headers, allow_redirects=False
                ) as response:
                    if response.status == 404:
                        continue  # the made-up address did not fit the pattern
                    self.assertEqual(response.status, 403, f"{method} {path}")
                    checked += 1
        self.assertGreater(checked, 40)
        # pages that carry no user are none of the guard's business
        self.assertEqual((await self.http(None, "GET", f"{INVITE_PATH}/no-such-link"))[0], 404)
        self.assertIn((await self.http(None, "GET", "/"))[0], (200, 302))

    async def test_a_guest_still_has_a_working_dashboard(self):
        await self.house()
        async with self.connect(self.guest) as client:
            reply = await client.call(type="get_states")
            self.assertEqual({s["entity_id"] for s in reply["result"]}, self.mine)
            reply = await client.call(type="subscribe_entities")
            self.assertTrue(reply["success"])
            (first,) = await client.listen()
            self.assertEqual(set(first["a"]), self.mine)
            for message in (
                {"type": "auth/current_user"},
                {"type": "get_config"},
                {"type": "frontend/get_user_data"},
                {"type": "frontend/get_themes"},
                {"type": "frontend/get_translations", "language": "en", "category": "state"},
                {"type": "lovelace/resources"},
                {"type": "repairs/list_issues"},
                {"type": "frontend/get_system_data", "key": "core"},
            ):
                reply = await client.call(**message)
                self.assertTrue(reply["success"], (message, reply))
            # the registries: their own entities, with the device, area, floor and label
            reply = await client.call(type="config/entity_registry/list")
            self.assertEqual({e["entity_id"] for e in reply["result"]}, self.mine)
            reply = await client.call(type="config/entity_registry/list_for_display")
            self.assertEqual({e["ei"] for e in reply["result"]["entities"]}, self.mine)
            reply = await client.call(type="config/device_registry/list")
            self.assertEqual([d["id"] for d in reply["result"]], [self.living_device])
            reply = await client.call(type="config/area_registry/list")
            self.assertEqual([a["area_id"] for a in reply["result"]], [self.living])
            reply = await client.call(type="config/floor_registry/list")
            self.assertEqual([f["name"] for f in reply["result"]], ["Ground floor"])
            reply = await client.call(type="config/label_registry/list")
            self.assertEqual([label["name"] for label in reply["result"]], ["For guests"])
            reply = await client.call(type="config/entity_registry/get", entity_id=self.lamp_living)
            self.assertEqual(reply["result"]["entity_id"], self.lamp_living)
            # the dashboards chosen for the stay, and no others
            reply = await client.call(type="get_panels")
            self.assertEqual(set(reply["result"]), {"lovelace", "calendar", "profile", "notfound"})
            reply = await client.call(type="lovelace/config")
            self.assertNotEqual((reply.get("error") or {}).get("code"), "unauthorized")
            reply = await client.call(type="lovelace/config", url_path="map")
            self.assertEqual(reply["error"]["code"], "unauthorized")
            # the services a guest can call are the ones listed, and they work
            reply = await client.call(type="get_services")
            self.assertLessEqual({"lock", "homeassistant"}, set(reply["result"]))
            self.assertLessEqual(set(reply["result"]), {"lock", "light", "homeassistant"})
            self.assertEqual(
                set(reply["result"]["homeassistant"]), {"turn_on", "turn_off", "toggle"}
            )
            self.assertIn("unlock", reply["result"]["lock"])
            reply = await client.call(
                type="call_service",
                domain="lock",
                service="unlock",
                target={"entity_id": self.door},
            )
            self.assertNotEqual((reply.get("error") or {}).get("code"), "unauthorized")
            # notifications: none, and none later
            reply = await client.call(type="persistent_notification/subscribe")
            self.assertTrue(reply["success"])
            self.assertEqual(await client.listen(), [{"type": "current", "notifications": {}}])
            # changes: told about their own entities only
            reply = await client.call(type="subscribe_events", event_type="entity_registry_updated")
            self.assertTrue(reply["success"])
            registry = er.async_get(self.hass)
            registry.async_update_entity(self.lamp_bedroom, name="Not for guests")
            registry.async_update_entity(self.lamp_living, name="Reading lamp")
            events = await client.listen()
            self.assertEqual([e["data"]["entity_id"] for e in events], [self.lamp_living])
            reply = await client.call(type="subscribe_events", event_type="call_service")
            self.assertEqual(reply["error"]["code"], "unauthorized")
        self.assertEqual(
            (await self.http(self.guest, "GET", f"/api/states/{self.lamp_living}"))[0], 200
        )
        self.assertEqual(
            (await self.http(self.guest, "GET", f"/api/states/{self.lamp_bedroom}"))[0], 403
        )
        status, body = await self.http(self.guest, "GET", "/api/states")
        self.assertEqual({s["entity_id"] for s in json.loads(body)}, self.mine)
        self.assertEqual((await self.http(self.guest, "GET", "/api/calendars"))[1], "[]")

    async def test_a_guest_cannot_run_scripts_or_any_service_home_assistant_does_not_check(self):
        await self.house()
        done = []

        async def record(call):
            done.append(call.data.get("what", "x"))

        self.hass.services.async_register("test", "record", record)
        tries = (
            ("script", "open_the_safe", {}),
            ("script", "turn_on", {"entity_id": "script.open_the_safe"}),
            ("homeassistant", "turn_on", {"entity_id": "script.open_the_safe"}),
            ("test", "record", {"what": "direct"}),
            ("notify", "phone", {"message": "hello from a guest"}),
            ("persistent_notification", "create", {"message": "hello"}),
            (DOMAIN, "refresh", {}),
            ("lock", "unlock", {"entity_id": self.lock}),
        )
        async with self.connect(self.guest) as client:
            for domain, service, data in tries:
                reply = await client.call(
                    type="call_service", domain=domain, service=service, service_data=data
                )
                self.assertFalse(reply["success"], (domain, service))
        for domain, service, data in tries:
            status, _ = await self.http(
                self.guest, "POST", f"/api/services/{domain}/{service}", json=data
            )
            self.assertIn(status, (401, 403), (domain, service))
        await self.hass.async_block_till_done()
        self.assertEqual((done, self.pushed[1:]), ([], []))
        # somebody who lives in the house runs the script as before
        reply = await self.ask(
            self.kid, type="call_service", domain="script", service="open_the_safe"
        )
        self.assertTrue(reply["success"])
        self.assertEqual(done, ["safe"])
        # a script the owner puts in the stay's entities is the guest's to run
        sub = self.booked()
        self.hass.config_entries.async_update_subentry(
            self.entry,
            sub,
            data={**sub.data, "extra_entities": [self.lock, "script.open_the_safe"]},
        )
        await self.sync()
        async with self.connect(self.guest) as client:
            reply = await client.call(type="get_services")
            self.assertEqual(
                set(reply["result"]["script"]), {"open_the_safe", "turn_on", "turn_off", "toggle"}
            )
            for service, data in (
                ("open_the_safe", {}),
                ("turn_on", {"entity_id": "script.open_the_safe"}),
            ):
                reply = await client.call(
                    type="call_service", domain="script", service=service, service_data=data
                )
                self.assertTrue(reply["success"], reply)
        await self.hass.async_block_till_done()
        self.assertEqual(done, ["safe", "safe", "safe"])

    async def test_the_owner_and_the_people_of_the_house_get_what_they_always_got(self):
        await self.house()

        async def answers(user):
            replies = []
            async with self.connect(user) as client:
                for message in (
                    *self.READS,
                    {"type": "lovelace/config"},
                    {"type": "persistent_notification/subscribe"},
                    {"type": "render_template", "template": self.TEMPLATE},
                ):
                    reply = await client.call(**message)
                    reply.pop("id")
                    replies.append(reply)
                replies.append(await client.listen())
            for path in self.PAGES:
                replies.append(await self.http(user, "GET", path))
            return [json.dumps(reply, default=str, sort_keys=True) for reply in replies]

        await self.settle()
        guarded = {user.name: await answers(user) for user in (self.owner, self.kid)}
        self.assertIn("HMNEXT99999", "".join(guarded["Owner"]))
        guard.async_uninstall(self.hass)
        plain = {user.name: await answers(user) for user in (self.owner, self.kid)}
        guard.async_install(self.hass)
        for name, replies in guarded.items():
            self.assertEqual(len(replies), len(plain[name]))
            for number, (with_guard, without) in enumerate(zip(replies, plain[name], strict=True)):
                self.assertEqual(with_guard, without, f"{name}, answer {number}")

    async def test_an_attached_user_is_guarded_while_attached_and_not_before_or_after(self):
        from homeassistant.components import persistent_notification

        await self.house()
        anna = await self.hass.auth.async_create_user("Anna", group_ids=[GROUP_ID_USER])
        later = self.booked("next@airbnb.com")
        self.hass.config_entries.async_update_subentry(
            self.entry, later, data={**later.data, "guests": 0, "extra_user_ids": [anna.id]}
        )
        await self.sync()
        async with self.connect(anna) as client:  # a browser left open on a tablet
            reply = await client.call(type="config/entity_registry/list")
            self.assertGreater(len(reply["result"]), 3)
            self.assertTrue(
                (await client.call(type="persistent_notification/subscribe"))["success"]
            )
            self.assertIn("house", (await client.listen())[0]["notifications"])
            reply = await client.call(
                type="render_template", template="{{ states('sensor.house_secret') }}"
            )
            self.assertTrue(reply["success"])
            self.assertEqual((await client.listen())[0]["result"], "swordfish")

            await self.sync(at(29, 16))  # Anna's stay begins
            self.assertTrue(guard.is_guest(anna))
            await client.listen()  # what was sent while the first stay was being closed
            persistent_notification.async_create(
                self.hass, "New alarm code rosebud", notification_id="n2"
            )
            self.hass.states.async_set("sensor.house_secret", "rosebud")
            await self.hass.async_block_till_done()
            self.assertEqual(await client.listen(), [])  # the old requests have gone silent
            reply = await client.call(
                type="render_template", template="{{ states('sensor.house_secret') }}"
            )
            self.assertEqual(reply["error"]["code"], "unauthorized")
            reply = await client.call(type="config/entity_registry/list")
            self.assertEqual({e["entity_id"] for e in reply["result"]}, self.mine)
            self.assertEqual((await self.http(anna, "GET", "/api/config"))[0], 403)

            await self.sync(at(31, 12))  # and ends
            self.assertFalse(guard.is_guest(anna))
            await client.listen()
            reply = await client.call(
                type="render_template", template="{{ states('sensor.house_secret') }}"
            )
            self.assertTrue(reply["success"])
            results = [event["result"] for event in await client.listen() if "result" in event]
            self.assertIn("rosebud", results)
            reply = await client.call(type="config/entity_registry/list")
            self.assertGreater(len(reply["result"]), 3)
            self.assertEqual((await self.http(anna, "GET", "/api/config"))[0], 200)

    async def test_the_phone_app_of_a_guest_answers_nothing(self):
        from homeassistant.components import webhook

        await self.house()
        self.assertTrue(await async_setup_component(self.hass, "webhook", {}))

        async def app_hook(hass, webhook_id, request):
            return web.Response(text="swordfish")

        for webhook_id in ("guest-phone", "kid-phone"):
            webhook.async_register(self.hass, "mobile_app", "Phone", webhook_id, app_hook)
        before = self.hass.data["webhook"]["guest-phone"]
        phones = {"guest-phone": self.guest.id, "kid-phone": self.kid.id}
        entries = self.hass.config_entries.async_entries

        def with_phones(domain=None, *args, **kwargs):
            if domain != "mobile_app":
                return entries(domain, *args, **kwargs)
            return [
                SimpleNamespace(data={"webhook_id": hook, "user_id": user})
                for hook, user in phones.items()
            ]

        with patch.object(self.hass.config_entries, "async_entries", side_effect=with_phones):
            guard.async_refresh(self.hass)
            status, text = await self.http(None, "POST", "/api/webhook/guest-phone")
            self.assertEqual(status, 403)
            self.assertNotIn("swordfish", text)
            self.assertEqual(
                await self.http(None, "POST", "/api/webhook/kid-phone"), (200, "swordfish")
            )
        guard.async_uninstall(self.hass)
        self.assertIs(self.hass.data["webhook"]["guest-phone"], before)

    async def test_the_guard_wraps_once_follows_new_commands_and_leaves_no_trace_when_unloaded(
        self,
    ):
        from homeassistant.components import websocket_api

        before_ws = dict(self.hass.data["websocket_api"])
        routes = [
            route
            for route in self.hass.http.app.router.routes()
            if not isinstance(route.resource, StaticResource)
        ]
        before_http = {route: route.handler for route in routes}
        await self.house()
        handlers = self.hass.data["websocket_api"]
        self.assertIsNot(handlers["render_template"][0], before_ws["render_template"][0])
        self.assertIs(handlers["render_template"][1], before_ws["render_template"][1])  # the schema
        guard.async_install(self.hass)
        guard.async_refresh(self.hass)
        for command, (handler, _) in handlers.items():
            original = getattr(handler, guard._MARK, None)
            if original is not None:
                self.assertIsNone(getattr(original, guard._MARK, None), command)  # wrapped once

        # a command and a page that an integration adds later are guarded too
        @websocket_api.websocket_command({"type": "late/secret"})
        @callback
        def late(hass, connection, msg):
            connection.send_result(msg["id"], "swordfish")

        websocket_api.async_register_command(self.hass, late)

        class LateView(HomeAssistantView):
            url = "/api/late_secret"
            name = "api:late_secret"

            async def get(self, request):
                return self.json("swordfish")

        self.hass.http.register_view(LateView())
        self.hass.bus.async_fire("component_loaded", {"component": "late"})
        await self.hass.async_block_till_done()
        self.assertEqual((await self.ask(self.kid, type="late/secret"))["result"], "swordfish")
        self.assertEqual(
            (await self.ask(self.guest, type="late/secret"))["error"]["code"], "unauthorized"
        )
        self.assertEqual((await self.http(self.kid, "GET", "/api/late_secret"))[0], 200)
        self.assertEqual((await self.http(self.guest, "GET", "/api/late_secret"))[0], 403)

        await self.hass.config_entries.async_unload(self.entry.entry_id)
        await self.hass.async_block_till_done()
        self.assertNotIn(guard.DATA, self.hass.data)
        for command, entry in before_ws.items():
            self.assertIs(handlers[command][0], entry[0], command)
            self.assertIs(handlers[command][1], entry[1], command)
        self.assertIs(handlers["late/secret"][0], late)
        for route, handler in before_http.items():
            self.assertIs(route.handler, handler, route)


class GuardHistoryTests(ApiCase):
    """The history and the logbook, with the real recorder: a guest's own entities only."""

    extra_config = {"recorder": {}, "history": {}, "logbook": {}}

    async def test_history_and_logbook_are_for_the_guests_own_entities_only(self):
        from homeassistant.components.recorder import get_instance

        await self.house()
        for value in ("on", "off"):
            self.hass.states.async_set(self.lamp_living, value)
            self.hass.states.async_set(self.lamp_bedroom, value)
        await self.hass.async_block_till_done()
        await get_instance(self.hass).async_block_till_done()
        period = {"start_time": "2000-01-01T00:00:00Z"}
        mine = {**period, "entity_ids": [self.lamp_living]}
        theirs = {**period, "entity_ids": [self.lamp_living, self.lamp_bedroom]}
        async with self.connect(self.guest) as client:
            reply = await client.call(type="history/history_during_period", **mine)
            self.assertIn(self.lamp_living, reply["result"])
            reply = await client.call(type="logbook/get_events", **mine)
            self.assertTrue(reply["success"])
            for kind in ("history/history_during_period", "logbook/get_events"):
                reply = await client.call(type=kind, **theirs)
                self.assertEqual(reply["error"]["code"], "unauthorized", kind)
            reply = await client.call(type="logbook/get_events", **period)  # the whole house
            self.assertEqual(reply["error"]["code"], "unauthorized")
            reply = await client.call(type="recorder/list_statistic_ids")
            self.assertEqual(reply["error"]["code"], "unauthorized")
        self.assertEqual((await self.http(self.guest, "GET", "/api/logbook"))[0], 403)
        self.assertEqual((await self.http(self.guest, "GET", "/api/history/period"))[0], 403)
        # the logbook of the whole house is what Home Assistant gives any other user
        reply = await self.ask(self.kid, type="logbook/get_events", **period)
        self.assertTrue(reply["success"])
        self.assertIn(self.lamp_bedroom, json.dumps(reply["result"]))


if __name__ == "__main__":
    unittest.main()
