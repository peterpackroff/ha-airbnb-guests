"""Send the guest's invitation through the SMTP integration that is already set up."""

from __future__ import annotations

import email.utils
import re
from email.message import EmailMessage
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

_SMTP = "smtp"
_EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")


class MailError(HomeAssistantError):
    """The invitation could not be mailed."""


def valid_address(address: str) -> bool:
    """A single plain e-mail address (no display name, no lists)."""
    return bool(_EMAIL_RE.match(address))


def _smtp_entry(hass: HomeAssistant) -> Any | None:
    entries = hass.config_entries.async_loaded_entries(_SMTP)
    return entries[0] if entries else None


def available(hass: HomeAssistant) -> bool:
    """Whether the SMTP integration is set up, so mail can be sent."""
    return _smtp_entry(hass) is not None


async def async_send(hass: HomeAssistant, to: str, subject: str, body: str) -> None:
    """Mail one message to one address using the SMTP integration's own connection."""
    if not valid_address(to):
        raise MailError("The guest's address is not an e-mail address")
    entry = _smtp_entry(hass)
    if entry is None:
        raise MailError("The SMTP integration is not set up")
    message = EmailMessage()
    message.set_content(body)
    message["Subject"] = subject
    message["From"] = email.utils.formataddr(
        (entry.data.get("sender_name") or "", entry.data["sender"])
    )
    message["To"] = to
    message["Date"] = email.utils.format_datetime(dt_util.now())
    message["Message-Id"] = email.utils.make_msgid()
    try:
        async with entry.runtime_data as client:
            await client.send_message(message)
    except Exception as err:
        raise MailError(f"Could not send mail: {err}") from err
