"""Run against real Home Assistant in local Docker; no hardware or real guests are touched."""

import re
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from custom_components.airbnb_guests import access, locks
from custom_components.airbnb_guests.const import DOMAIN
from custom_components.airbnb_guests.manager import GuestManager
from custom_components.airbnb_guests.models import (
    activation_window,
    parse_event,
    split_titles,
)
from homeassistant import bootstrap, loader
from homeassistant.auth.auth_store import AuthStore
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.auth.providers.homeassistant import InvalidAuth, async_get_provider
from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.components.calendar.const import DATA_COMPONENT as CALENDAR_DATA
from homeassistant.components.frontend.storage import async_user_store
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er

TZ = ZoneInfo("Europe/Copenhagen")
CAL = "calendar.airbnb_test"
DESCRIPTION = (
    "Reservation URL: https://www.airbnb.com/hosting/reservations/details/HMABC12345\n"
    "Phone Number (Last 4 Digits): 4321"
)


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

    @property
    def event(self):
        return None

    async def async_get_events(self, hass, start_date, end_date):
        if self.broken:
            raise HomeAssistantError("feed down")
        return list(self.events)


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
        }
        self.assertIsNotNone(await bootstrap.async_from_config_dict(config, self.hass))
        await self.hass.async_start()
        await self.hass.async_block_till_done()

        self.clock = {"now": at(23, 12).astimezone(ZoneInfo("UTC"))}
        patcher = patch.object(GuestManager, "_now", lambda manager: self.clock["now"])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.notes = []
        notifier = patch(
            "homeassistant.components.persistent_notification.async_create",
            lambda hass, message, title=None, notification_id=None: self.notes.append(
                {"id": notification_id, "title": title, "message": message}
            ),
        )
        notifier.start()
        self.addCleanup(notifier.stop)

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
        message = self.notes[-1]["message"]
        return {
            "username": re.search(r"username `([^`]+)`", message).group(1),
            "password": re.search(r"password `([^`]+)`", message).group(1),
        }

    def pin(self):
        match = re.search(r"Door code: `(\d+)`", self.notes[-1]["message"])
        return match.group(1) if match else None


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
        self.assertEqual(allowed, {self.lamp_living, self.lock})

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

    async def test_cancelled_booking_goes_after_three_polls_but_an_empty_feed_never_ends_a_visit(
        self,
    ):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(23, 12))
        self.calendar.events = [booking(uid="other@airbnb.com", start=(10, 1), end=(12, 1))]
        await self.sync()
        await self.sync()
        self.assertTrue(any(s.unique_id == "abc@airbnb.com" for s in self.manager.stays().values()))
        await self.sync()
        self.assertFalse(
            any(s.unique_id == "abc@airbnb.com" for s in self.manager.stays().values())
        )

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
        self.assertTrue(check(self.lock, "control"))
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
        self.assertEqual(self.manager.info(self.stay().subentry_id)["locks"], {})
        fail["set"] = False
        await self.sync()
        self.assertEqual(self.zwave_calls[-1][0], "set")
        # the lock is asleep when the stay ends: the stay is gone but the wipe is queued
        await self.sync(at(28, 12))
        self.assertEqual(self.manager.stays(), {})
        self.assertEqual(self.manager.data["pending_clears"], [{"lock": self.lock, "slot": 10}])
        fail["clear"] = False
        await self.sync()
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
                "user_prefix": "Gæst",
                "local_only": False,
            },
        )
        self.assertEqual(flow["type"], "create_entry")
        self.assertEqual(entry.options["start_offset"], -90)
        self.assertEqual(entry.options["end_offset"], 45)
        self.assertEqual(entry.options["guests"], 2)
        self.assertFalse(entry.options["local_only"])
        self.assertEqual(entry.options["ignore_titles"], "")  # cleared field stays cleared
        self.assertEqual(entry.options["area_ids"], [self.living])  # other pages untouched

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
        self.assertEqual(seen, {self.lamp_living, self.lock})

        self.assertEqual(await self.rest_status(token, self.lamp_living), 200)
        self.assertEqual(await self.rest_status(token, self.lamp_bedroom), 401)
        self.assertEqual(await self.rest_status(token, "sensor.house_secret"), 401)

        reply = await self.ws_call(token, {"type": "config/auth/list"})
        self.assertFalse(reply["success"])
        self.assertEqual(reply["error"]["code"], "unauthorized")

    async def test_guest_is_locked_out_the_moment_the_stay_ends(self):
        await self.setup_entry()
        self.calendar.events = [booking()]
        await self.sync(at(25, 10))
        (guest,) = await self.guests()
        token = await self.token_for(guest)
        self.assertEqual(await self.rest_status(token, self.lamp_living), 200)
        await self.sync(at(28, 11, 1))
        self.assertEqual(await self.rest_status(token, self.lamp_living), 401)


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


if __name__ == "__main__":
    unittest.main()
