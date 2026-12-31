"""Set up Airbnb Guests, edit its defaults, and add or edit stays in Devices & services."""

from __future__ import annotations

import re
import uuid
from typing import Any

import probatio
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.util import dt as dt_util

from . import access, locks, mail
from .const import (
    CONF_AREAS,
    CONF_CALENDAR,
    CONF_CHECKIN_TIME,
    CONF_CHECKOUT_TIME,
    CONF_CLEAR_SCRIPT,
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
    CONF_SET_SCRIPT,
    CONF_SLOT_COUNT,
    CONF_SLOT_FIRST,
    CONF_START_OFFSET,
    CONF_USER_PREFIX,
    DEFAULTS,
    DOMAIN,
    PIN_MODES,
    SHARED_NOTIFY,
    SOURCE_MANUAL,
    ST_AREAS,
    ST_DASHBOARDS,
    ST_EMAIL,
    ST_END_OFFSET,
    ST_ENTITIES,
    ST_GUESTS,
    ST_INVITE_MAX,
    ST_PIN,
    ST_SOURCE,
    ST_START_OFFSET,
    ST_SUMMARY,
    ST_USERS,
    SUBENTRY_STAY,
)
from .manager import stay_defaults
from .models import activation_window, stay_title

_PIN_RE = re.compile(r"^\d{4,10}$")

# What a cleared optional field becomes (the form omits it instead of sending an empty value).
_EMPTY: dict[str, Any] = {
    CONF_ONLY_TITLES: "",
    CONF_IGNORE_TITLES: "",
    CONF_AREAS: [],
    CONF_DASHBOARDS: [],
    CONF_ENTITIES: [],
    CONF_LOCKS: [],
    CONF_SET_SCRIPT: "",
    CONF_CLEAR_SCRIPT: "",
    CONF_NOTIFY: "",
}


def _number(low: float, high: float, step: float = 1, unit: str | None = None) -> Any:
    config = selector.NumberSelectorConfig(
        min=low, max=high, step=step, mode=selector.NumberSelectorMode.BOX
    )
    if unit:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


def _offset() -> Any:
    """Minutes before (negative) or after (positive) the booking's own time."""
    return _number(-4320, 4320, 5, "min")


# --- global settings: field groups shared by setup and the options flow --------------------------


def _general_fields() -> dict[Any, Any]:
    return {
        probatio.Required(CONF_CALENDAR): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="calendar")
        ),
        probatio.Optional(CONF_ONLY_TITLES): selector.TextSelector(),
        probatio.Optional(CONF_IGNORE_TITLES): selector.TextSelector(),
        probatio.Required(CONF_CHECKIN_TIME): selector.TimeSelector(),
        probatio.Required(CONF_CHECKOUT_TIME): selector.TimeSelector(),
        probatio.Required(CONF_START_OFFSET): _offset(),
        probatio.Required(CONF_END_OFFSET): _offset(),
        probatio.Required(CONF_LOOKAHEAD_DAYS): _number(1, 365),
        probatio.Required(CONF_GUESTS): _number(0, 10),
        probatio.Required(CONF_INVITE_MAX): _number(0, 20),
        probatio.Required(CONF_USER_PREFIX): selector.TextSelector(),
        probatio.Required(CONF_LOCAL_ONLY): selector.BooleanSelector(),
    }


def _locks_fields() -> dict[Any, Any]:
    return {
        probatio.Optional(CONF_LOCKS): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="lock", multiple=True)
        ),
        probatio.Required(CONF_SLOT_FIRST): _number(1, 250),
        probatio.Required(CONF_SLOT_COUNT): _number(1, 100),
        probatio.Required(CONF_PIN_MODE): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=list(PIN_MODES),
                translation_key="pin_mode",
                mode=selector.SelectSelectorMode.DROPDOWN,
            )
        ),
        probatio.Required(CONF_PIN_LENGTH): _number(4, 10),
        probatio.Optional(CONF_SET_SCRIPT): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="script")
        ),
        probatio.Optional(CONF_CLEAR_SCRIPT): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="script")
        ),
    }


def _notify_fields() -> dict[Any, Any]:
    return {
        probatio.Optional(CONF_NOTIFY): selector.TextSelector(),
        probatio.Required(CONF_SEND_MAIL): selector.BooleanSelector(),
    }


def _normalize(values: dict[str, Any]) -> dict[str, Any]:
    """Numbers come back from the UI as floats."""
    out = dict(values)
    for key in (
        CONF_START_OFFSET,
        CONF_END_OFFSET,
        CONF_LOOKAHEAD_DAYS,
        CONF_GUESTS,
        CONF_INVITE_MAX,
        CONF_SLOT_FIRST,
        CONF_SLOT_COUNT,
        CONF_PIN_LENGTH,
    ):
        if key in out:
            out[key] = int(out[key])
    return out


class AirbnbGuestsConfigFlow(ConfigFlow, domain=DOMAIN):
    """One integration entry; every booking becomes a stay inside it."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        fields = {
            probatio.Required(CONF_CALENDAR): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="calendar")
            ),
            probatio.Required(CONF_CHECKIN_TIME): selector.TimeSelector(),
            probatio.Required(CONF_CHECKOUT_TIME): selector.TimeSelector(),
            probatio.Required(CONF_START_OFFSET): _offset(),
            probatio.Required(CONF_END_OFFSET): _offset(),
            probatio.Required(CONF_GUESTS): _number(0, 10),
        }
        schema = probatio.Schema(fields)
        if user_input is not None:
            return self.async_create_entry(
                title="Airbnb Guests",
                data={},
                options=_normalize({**DEFAULTS, **user_input}),
            )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, DEFAULTS),
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return AirbnbGuestsOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_STAY: StayFlow}


class AirbnbGuestsOptionsFlow(OptionsFlow):
    """Defaults that every new stay starts from, plus calendar, lock and message settings."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> Any:
        return self.async_show_menu(
            step_id="init", menu_options=["general", "access", "locks", "notifications"]
        )

    def _submitted(self, fields: dict[Any, Any], user_input: dict[str, Any]) -> dict[str, Any]:
        """The settings as they will be saved: what was typed, on top of what is stored.

        A cleared optional field is simply missing from the form data, so it is emptied
        here. Checks must look at this, never at the stored values alone.
        """
        cleared = {k.schema: _EMPTY[k.schema] for k in fields if isinstance(k, probatio.Optional)}
        return _normalize({**DEFAULTS, **self.config_entry.options, **cleared, **user_input})

    async def _save(
        self,
        step_id: str,
        fields: dict[Any, Any],
        user_input: dict[str, Any] | None,
        errors: dict[str, str] | None = None,
        placeholders: dict[str, str] | None = None,
        suggested_patch: dict[str, Any] | None = None,
    ) -> Any:
        options = {**DEFAULTS, **self.config_entry.options}
        if user_input is not None and not errors:
            return self.async_create_entry(data=self._submitted(fields, user_input))
        schema = probatio.Schema(fields)
        suggested = {**options, **(user_input or {}), **(suggested_patch or {})}
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors or {},
            description_placeholders=placeholders,
        )

    async def async_step_general(self, user_input: dict[str, Any] | None = None) -> Any:
        return await self._save("general", _general_fields(), user_input)

    async def async_step_notifications(self, user_input: dict[str, Any] | None = None) -> Any:
        errors: dict[str, str] = {}
        if user_input is not None:
            target = str(user_input.get(CONF_NOTIFY) or "").strip()
            domain, _, service = target.partition(".")
            if target in SHARED_NOTIFY or "persistent_notification" in target:
                # every phone in the house, or the notifications every user can read
                errors[CONF_NOTIFY] = "notify_shared"
            elif target and (
                domain != "notify" or not self.hass.services.has_service(domain, service)
            ):
                errors[CONF_NOTIFY] = "notify_unknown"
            if target:
                user_input = {**user_input, CONF_NOTIFY: target}
        return await self._save("notifications", _notify_fields(), user_input, errors)

    async def async_step_access(self, user_input: dict[str, Any] | None = None) -> Any:
        panels = access.available_panels(self.hass)
        fields = {
            probatio.Optional(CONF_AREAS): selector.AreaSelector(
                selector.AreaSelectorConfig(multiple=True)
            ),
            probatio.Optional(CONF_DASHBOARDS): _panel_selector(panels),
            probatio.Optional(CONF_ENTITIES): selector.EntitySelector(
                selector.EntitySelectorConfig(multiple=True)
            ),
        }
        # A dashboard that has been deleted since must not block saving the form.
        known = [d for d in self.config_entry.options.get(CONF_DASHBOARDS, []) if d in panels]
        return await self._save(
            "access", fields, user_input, suggested_patch={CONF_DASHBOARDS: known}
        )

    async def async_step_locks(self, user_input: dict[str, Any] | None = None) -> Any:
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        fields = _locks_fields()
        if user_input is not None:
            # the new values: a script that was just cleared must not count as chosen
            merged = self._submitted(fields, user_input)
            bad = [
                lock
                for lock in merged.get(CONF_LOCKS, [])
                if locks.describe_backend(self.hass, lock, merged) == "unsupported"
            ]
            if bad:
                errors["base"] = "unsupported_lock"
                placeholders["locks"] = ", ".join(bad)
        return await self._save("locks", fields, user_input, errors, placeholders)


def _panel_selector(panels: dict[str, str]) -> Any:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[
                selector.SelectOptionDict(value=url, label=title)
                for url, title in sorted(panels.items(), key=lambda kv: kv[1].lower())
            ],
            multiple=True,
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


# --- a single stay -------------------------------------------------------------------------------


def _to_form_datetime(value: str) -> str:
    parsed = dt_util.parse_datetime(value)
    return dt_util.as_local(parsed).strftime("%Y-%m-%d %H:%M:%S") if parsed else ""


def _from_form_datetime(value: str) -> str | None:
    parsed = dt_util.parse_datetime(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.get_default_time_zone())
    return parsed.isoformat()


def _window_of(data: dict[str, Any], settings: dict[str, Any]) -> Any:
    """A stay's access window from its stored values, or None if it has none."""
    start = dt_util.parse_datetime(str(data.get("start") or ""))
    end = dt_util.parse_datetime(str(data.get("end") or ""))
    if start is None or end is None:
        return None
    defaults = stay_defaults(settings)
    offsets = [
        int(defaults[key] if data.get(key) is None else data[key])
        for key in (ST_START_OFFSET, ST_END_OFFSET)
    ]
    return activation_window(start, end, *offsets)


class StayFlow(ConfigSubentryFlow):
    """Add a stay by hand, or edit who, where and when for a booking from the calendar."""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self._stay_form("user", None, user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return await self._stay_form("reconfigure", self._get_reconfigure_subentry(), user_input)

    async def _user_options(self, current: list[str]) -> list[selector.SelectOptionDict]:
        manager = getattr(self._get_entry(), "runtime_data", None)
        mine = set(current)
        taken = (manager.managed_user_ids() if manager else set()) - mine
        options = []
        for user in await self.hass.auth.async_get_users():
            if user.id in taken or user.system_generated or user.is_owner or user.is_admin:
                continue
            if not user.is_active and user.id not in mine:
                continue
            options.append(selector.SelectOptionDict(value=user.id, label=user.name or user.id))
        return sorted(options, key=lambda o: o["label"].lower())

    async def _stay_form(
        self, step_id: str, sub: Any, user_input: dict[str, Any] | None
    ) -> SubentryFlowResult:
        entry = self._get_entry()
        settings = {**DEFAULTS, **entry.options}
        manual = sub is None or sub.data.get(ST_SOURCE) == SOURCE_MANUAL
        current = dict(sub.data) if sub else {**stay_defaults(settings)}
        errors: dict[str, str] = {}

        if user_input is not None:
            values = _normalize(dict(user_input))
            values.setdefault(ST_USERS, [])
            values.setdefault(ST_AREAS, [])
            values.setdefault(ST_DASHBOARDS, [])
            values.setdefault(ST_ENTITIES, [])
            values[ST_PIN] = str(values.get(ST_PIN, "") or "").strip()
            if values[ST_PIN] and not _PIN_RE.match(values[ST_PIN]):
                errors[ST_PIN] = "invalid_pin"
            values[ST_EMAIL] = str(values.get(ST_EMAIL, "") or "").strip()
            if values[ST_EMAIL] and not mail.valid_address(values[ST_EMAIL]):
                errors[ST_EMAIL] = "invalid_email"
            if ST_INVITE_MAX not in values:
                values[ST_INVITE_MAX] = current.get(
                    ST_INVITE_MAX, stay_defaults(settings)[ST_INVITE_MAX]
                )

            data = {**current, **{k: v for k, v in values.items() if k != "name"}}
            if manual:
                start = _from_form_datetime(values.get("start", ""))
                end = _from_form_datetime(values.get("end", ""))
                name = str(values.get("name", "")).strip()
                if not name:
                    errors["name"] = "name_required"
                if start is None or end is None:
                    errors["base"] = "invalid_period"
                else:
                    data.update(
                        {
                            ST_SOURCE: SOURCE_MANUAL,
                            ST_SUMMARY: name,
                            "start": start,
                            "end": end,
                            "uid": current.get("uid") or f"manual-{uuid.uuid4().hex[:8]}",
                            "all_day": False,
                            "reservation_code": None,
                            "phone_last4": None,
                        }
                    )
            if not errors:
                begin = dt_util.parse_datetime(data["start"])
                finish = dt_util.parse_datetime(data["end"])
                if (
                    begin is None
                    or finish is None
                    or activation_window(
                        begin, finish, int(data[ST_START_OFFSET]), int(data[ST_END_OFFSET])
                    )
                    is None
                ):
                    errors["base"] = "invalid_period"
            if not errors and data.get(ST_USERS):
                # A user can sit in one stay group at a time: two stays that overlap would
                # move the user back and forth and lose track of the rights to give back.
                mine = _window_of(data, settings)
                for other in entry.subentries.values():
                    if other.subentry_type != SUBENTRY_STAY or (
                        sub is not None and other.subentry_id == sub.subentry_id
                    ):
                        continue
                    if not set(other.data.get(ST_USERS) or []) & set(data[ST_USERS]):
                        continue
                    theirs = _window_of(dict(other.data), settings)
                    if mine and theirs and mine[0] < theirs[1] and theirs[0] < mine[1]:
                        errors[ST_USERS] = "user_in_other_stay"
                        break
            if not errors:
                title = stay_title(data)
                if sub is None:
                    return self.async_create_entry(title=title, data=data, unique_id=data["uid"])
                return self.async_update_and_abort(
                    entry, sub, title=title, data=data, unique_id=sub.unique_id
                )

        panels = access.available_panels(self.hass)
        fields: dict[Any, Any] = {}
        if manual:
            fields[probatio.Required("name")] = selector.TextSelector()
            fields[probatio.Required("start")] = selector.DateTimeSelector()
            fields[probatio.Required("end")] = selector.DateTimeSelector()
        fields.update(
            {
                probatio.Required(ST_GUESTS): _number(0, 10),
                probatio.Optional(ST_USERS): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=await self._user_options(current.get(ST_USERS, [])),
                        multiple=True,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                probatio.Optional(ST_AREAS): selector.AreaSelector(
                    selector.AreaSelectorConfig(multiple=True)
                ),
                probatio.Optional(ST_DASHBOARDS): _panel_selector(panels),
                probatio.Optional(ST_ENTITIES): selector.EntitySelector(
                    selector.EntitySelectorConfig(multiple=True)
                ),
                probatio.Required(ST_START_OFFSET): _offset(),
                probatio.Required(ST_END_OFFSET): _offset(),
                probatio.Optional(ST_PIN): selector.TextSelector(),
                probatio.Optional(ST_EMAIL): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.EMAIL)
                ),
                probatio.Optional(ST_INVITE_MAX): _number(0, 20),
            }
        )
        suggested = {**current, **(user_input or {})}
        suggested[ST_DASHBOARDS] = [d for d in suggested.get(ST_DASHBOARDS, []) if d in panels]
        if manual:
            suggested.setdefault("name", current.get(ST_SUMMARY, ""))
            for key in ("start", "end"):
                if suggested.get(key):
                    suggested[key] = _to_form_datetime(suggested[key])
        placeholders = {"stay": sub.title if sub else ""}
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(probatio.Schema(fields), suggested),
            errors=errors,
            description_placeholders=placeholders,
        )
