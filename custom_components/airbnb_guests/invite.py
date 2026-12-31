"""The invitation page: a guest opens their link and creates logins for their own stay."""

from __future__ import annotations

import html
import time
from collections.abc import Mapping
from typing import Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers.http import KEY_HASS
from homeassistant.util import dt as dt_util

from .const import DOMAIN, INVITE_PATH
from .manager import GuestManager, InviteError

_MAX_BODY = 4096
_FAIL_WINDOW = 600  # seconds
_FAIL_LIMIT = 20  # wrong links from one address within the window
_MAX_ADDRESSES = 10_000  # most addresses remembered at once

_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
}

_TEXT = {
    "en": {
        "title": "Create your login",
        "intro": (
            "You are invited to this house's Home Assistant. "
            "Create a login for yourself or for someone you travel with. "
            "It works only during your stay ({begin} – {end})."
        ),
        "remaining": "You can create {n} more.",
        "username": "Username",
        "password": "Password",
        "password2": "Repeat password",
        "button": "Create login",
        "done": "Login created. Sign in with the username {username}.",
        "home": "Open Home Assistant",
        "local": "This login works when you are on the home Wi-Fi.",
        "invalid": "This link is not valid.",
        "not_yet": "This invitation opens {begin}.",
        "full": "The maximum number of logins has been created for this stay.",
        "off": "Invitations are turned off for this stay.",
        "slow_down": "Too many wrong links. Try again later.",
        "e_username": "The username must be 3 to 32 characters: letters, digits, dot, dash or underscore.",
        "e_taken": "That username is taken. Choose another.",
        "e_password_short": "The password must be at least 8 characters.",
        "e_password_mismatch": "The two passwords are not the same.",
        "e_closed": "This invitation is not open right now.",
    },
    "da": {
        "title": "Opret din bruger",
        "intro": (
            "Du er inviteret til husets Home Assistant. "
            "Opret en bruger til dig selv eller til en, du rejser med. "
            "Den virker kun under dit ophold ({begin} – {end})."
        ),
        "remaining": "Du kan oprette {n} mere.",
        "username": "Brugernavn",
        "password": "Adgangskode",
        "password2": "Gentag adgangskode",
        "button": "Opret bruger",
        "done": "Brugeren er oprettet. Log ind med brugernavnet {username}.",
        "home": "Åbn Home Assistant",
        "local": "Brugeren virker, når du er på husets Wi-Fi.",
        "invalid": "Linket er ikke gyldigt.",
        "not_yet": "Invitationen åbner {begin}.",
        "full": "Der er oprettet det højeste antal brugere til dette ophold.",
        "off": "Invitationer er slået fra for dette ophold.",
        "slow_down": "For mange forkerte links. Prøv igen senere.",
        "e_username": "Brugernavnet skal være 3 til 32 tegn: bogstaver, tal, punktum, bindestreg eller understreg.",
        "e_taken": "Brugernavnet er optaget. Vælg et andet.",
        "e_password_short": "Adgangskoden skal være mindst 8 tegn.",
        "e_password_mismatch": "De to adgangskoder er ikke ens.",
        "e_closed": "Invitationen er ikke åben lige nu.",
    },
}

_ERROR_KEY = {
    "username": "e_username",
    "taken": "e_taken",
    "password_short": "e_password_short",
    "password_mismatch": "e_password_mismatch",
    "closed": "e_closed",
    "full": "full",
    "off": "off",
}


def _language(request: web.Request) -> str:
    header = request.headers.get("Accept-Language", "").strip().lower()
    return "da" if header.startswith("da") else "en"


def _when(value: Any) -> str:
    return dt_util.as_local(value).strftime("%d/%m %H:%M")


def _response(lang: str, body: str, status: int = 200) -> web.Response:
    text = (
        f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        f"<title>{html.escape(_TEXT[lang]['title'])}</title></head><body>{body}</body></html>"
    )
    return web.Response(text=text, status=status, content_type="text/html", headers=_HEADERS)


def _notice(lang: str, message: str, status: int = 200) -> web.Response:
    return _response(
        lang, f"<h1>{html.escape(_TEXT[lang]['title'])}</h1><p>{html.escape(message)}</p>", status
    )


def _form(lang: str, status: Mapping[str, Any], *, error: str | None, username: str) -> str:
    t = _TEXT[lang]
    parts = [
        f"<h1>{html.escape(t['title'])}</h1>",
        "<p>"
        + html.escape(t["intro"].format(begin=_when(status["begins"]), end=_when(status["ends"])))
        + "</p>",
        f"<p>{html.escape(t['remaining'].format(n=status['remaining']))}</p>",
    ]
    if error:
        parts.append(f'<p role="alert"><strong>{html.escape(t[error])}</strong></p>')
    parts.append(
        '<form method="post" autocomplete="off">'
        f"<p><label>{html.escape(t['username'])}<br>"
        '<input name="username" required minlength="3" maxlength="32" '
        'autocapitalize="none" autocomplete="username" '
        f'value="{html.escape(username, quote=True)}"></label></p>'
        f"<p><label>{html.escape(t['password'])}<br>"
        '<input name="password" type="password" required minlength="8" maxlength="128" '
        'autocomplete="new-password"></label></p>'
        f"<p><label>{html.escape(t['password2'])}<br>"
        '<input name="password2" type="password" required minlength="8" maxlength="128" '
        'autocomplete="new-password"></label></p>'
        f'<p><button type="submit">{html.escape(t["button"])}</button></p>'
        "</form>"
    )
    return "".join(parts)


class InviteView(HomeAssistantView):
    """The link in the guest's invitation. The long random token in it is the only key."""

    url = f"{INVITE_PATH}/{{token}}"
    name = "api:airbnb_guests:invite"
    requires_auth = False
    cors_allowed = False

    def __init__(self) -> None:
        self._failures: dict[str, list[float]] = {}

    def _throttled(self, who: str) -> bool:
        now = time.monotonic()
        recent = [t for t in self._failures.get(who, []) if now - t < _FAIL_WINDOW]
        if recent:
            self._failures[who] = recent
        else:
            self._failures.pop(who, None)
        return len(recent) >= _FAIL_LIMIT

    def _fail(self, who: str) -> None:
        now = time.monotonic()
        times = self._failures.pop(who, [])
        times.append(now)
        self._failures[who] = times  # the dict stays ordered by latest failure
        while self._failures:
            oldest = next(iter(self._failures))
            fresh = now - self._failures[oldest][-1] < _FAIL_WINDOW
            if fresh and len(self._failures) <= _MAX_ADDRESSES:
                break
            del self._failures[oldest]

    @staticmethod
    def _find(hass: HomeAssistant, token: str) -> tuple[GuestManager, str] | None:
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            manager: GuestManager = entry.runtime_data
            if (sid := manager.find_invite(token)) is not None:
                return manager, sid
        return None

    async def get(self, request: web.Request, token: str) -> web.Response:
        return await self._handle(request, token, None)

    async def post(self, request: web.Request, token: str) -> web.Response:
        if request.content_length is None or request.content_length > _MAX_BODY:
            return web.Response(status=413)
        return await self._handle(request, token, await request.post())

    async def _handle(
        self, request: web.Request, token: str, form: Mapping[str, Any] | None
    ) -> web.Response:
        hass: HomeAssistant = request.app[KEY_HASS]
        lang = _language(request)
        t = _TEXT[lang]
        who = request.remote or "unknown"
        # The key is checked before the limit: a real guest behind the same address as
        # somebody who is guessing (a shared proxy, the house's own router) still gets in.
        found = self._find(hass, token)
        if found is None:
            if self._throttled(who):
                return _notice(lang, t["slow_down"], 429)
            self._fail(who)
            return _notice(lang, t["invalid"], 404)
        manager, sid = found
        status = manager.invite_status(sid)

        if status["state"] == "off":
            return _notice(lang, t["off"])
        if status["state"] == "not_yet":
            return _notice(lang, t["not_yet"].format(begin=_when(status["begins"])))

        username = ""
        error: str | None = None
        if form is not None:
            username = str(form.get("username", "")).strip()
            try:
                created = await manager.async_register_invited(
                    sid,
                    username,
                    str(form.get("password", "")),
                    str(form.get("password2", "")),
                )
            except InviteError as err:
                error = _ERROR_KEY.get(err.code, "e_closed")
                status = manager.invite_status(sid)
            else:
                body = [
                    f"<h1>{html.escape(t['title'])}</h1>",
                    f"<p>{html.escape(t['done'].format(username=created['username']))}</p>",
                ]
                if created["local_only"]:
                    body.append(f"<p>{html.escape(t['local'])}</p>")
                body.append(f'<p><a href="/">{html.escape(t["home"])}</a></p>')
                return _response(lang, "".join(body))

        if status["state"] == "full":
            return _notice(lang, t["full"])
        if error in ("full", "off"):
            return _notice(lang, t[error])
        return _response(
            lang,
            _form(lang, status, error=error, username=username),
            400 if error else 200,
        )
