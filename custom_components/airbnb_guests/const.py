"""Constants for Airbnb Guests."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "airbnb_guests"
SUBENTRY_STAY = "stay"

STORAGE_VERSION = 1
POLL_INTERVAL = timedelta(minutes=15)
RETRY_DELAY = 60  # seconds before the first retry; it doubles for every failure in a row
RETRY_MAX = 3600  # the longest pause between two retries, in seconds
REGISTRY_DELAY = 5  # seconds to wait for more device, entity and area changes before acting
STOP_WAIT = 60  # seconds a reload or shutdown waits for a running pass to finish
# A booking is taken as cancelled only when it has been gone from this many calendar reads
# (at most one is counted per poll interval) and for at least this long. Remote Calendar
# fetches the feed about once a day, so a single bad fetch can look "gone" for hours.
MISSING_SYNCS_BEFORE_REMOVAL = 3
MISSING_TIME_BEFORE_REMOVAL = timedelta(hours=24)
# A booking whose stay the owner deleted is remembered, so it is not created again. It is
# forgotten when it has not been in the calendar for this long.
DISMISSED_KEEP = timedelta(days=30)

# --- global settings (config entry options) ---------------------------------------------------
CONF_CALENDAR = "calendar"
CONF_ONLY_TITLES = "only_titles"
CONF_IGNORE_TITLES = "ignore_titles"
CONF_CHECKIN_TIME = "checkin_time"
CONF_CHECKOUT_TIME = "checkout_time"
CONF_START_OFFSET = "start_offset"
CONF_END_OFFSET = "end_offset"
CONF_LOOKAHEAD_DAYS = "lookahead_days"
CONF_GUESTS = "guests"
CONF_USER_PREFIX = "user_prefix"
CONF_LOCAL_ONLY = "local_only"
CONF_AREAS = "area_ids"
CONF_DASHBOARDS = "dashboards"
CONF_ENTITIES = "extra_entities"
CONF_LOCKS = "locks"
CONF_SLOT_FIRST = "slot_first"
CONF_SLOT_COUNT = "slot_count"
CONF_PIN_MODE = "pin_mode"
CONF_PIN_LENGTH = "pin_length"
CONF_SET_SCRIPT = "set_script"
CONF_CLEAR_SCRIPT = "clear_script"
CONF_NOTIFY = "notify"
CONF_INVITE_MAX = "invite_max_users"
CONF_SEND_MAIL = "send_mail"

PIN_MODE_RANDOM = "random"
PIN_MODE_PHONE = "phone_last4"
PIN_MODES = (PIN_MODE_RANDOM, PIN_MODE_PHONE)

# Notify targets that reach more people than the owner: logins and codes never go there.
SHARED_NOTIFY = ("notify.notify", "notify.persistent_notification", "notify.send_message")

DEFAULTS: dict[str, object] = {
    CONF_CALENDAR: "",
    CONF_ONLY_TITLES: "",
    CONF_IGNORE_TITLES: "Not available, Blocked, Unavailable, Ikke tilgængelig",
    CONF_CHECKIN_TIME: "15:00:00",
    CONF_CHECKOUT_TIME: "11:00:00",
    CONF_START_OFFSET: 0,
    CONF_END_OFFSET: 0,
    CONF_LOOKAHEAD_DAYS: 30,
    CONF_GUESTS: 1,
    CONF_USER_PREFIX: "Airbnb",
    CONF_LOCAL_ONLY: True,
    CONF_AREAS: [],
    CONF_DASHBOARDS: [],
    CONF_ENTITIES: [],
    CONF_LOCKS: [],
    CONF_SLOT_FIRST: 10,
    CONF_SLOT_COUNT: 10,
    CONF_PIN_MODE: PIN_MODE_RANDOM,
    CONF_PIN_LENGTH: 6,
    CONF_SET_SCRIPT: "",
    CONF_CLEAR_SCRIPT: "",
    CONF_NOTIFY: "",
    CONF_INVITE_MAX: 4,
    CONF_SEND_MAIL: True,
}

# --- per stay (config subentry data) ----------------------------------------------------------
# Derived from the calendar and rewritten by every sync:
ST_SOURCE = "source"  # "calendar" or "manual"
ST_UID = "uid"
ST_SUMMARY = "summary"
ST_START = "start"
ST_END = "end"
ST_ALL_DAY = "all_day"
ST_CODE = "reservation_code"
ST_PHONE = "phone_last4"
# Edited by the owner and never touched by a sync:
ST_GUESTS = "guests"
ST_USERS = "extra_user_ids"
ST_AREAS = "area_ids"
ST_DASHBOARDS = "dashboards"
ST_ENTITIES = "extra_entities"
ST_START_OFFSET = "start_offset"
ST_END_OFFSET = "end_offset"
ST_PIN = "pin"
ST_EMAIL = "guest_email"
ST_INVITE_MAX = "invite_max_users"

INVITE_PATH = "/api/airbnb_guests/invite"
MAIL_ATTEMPTS = 5  # the invitation mail is tried this many times, then given up on

SOURCE_CALENDAR = "calendar"
SOURCE_MANUAL = "manual"

CALENDAR_FIELDS = (ST_SOURCE, ST_UID, ST_SUMMARY, ST_START, ST_END, ST_ALL_DAY, ST_CODE, ST_PHONE)

SERVICE_REFRESH = "refresh"
