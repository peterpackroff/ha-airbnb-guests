"""Pure helpers: read bookings from calendar events and compute the access window."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

_CODE_RE = re.compile(r"/reservations/details/([A-Za-z0-9]+)")
_PHONE_RE = re.compile(r"Last\s*4\s*Digits\)?\s*:?\s*(\d{4})", re.IGNORECASE)
_GENERIC_TITLES = {"reserved", "reservation", "airbnb", "booked", "booking"}


@dataclass(frozen=True, slots=True)
class StayEvent:
    """One booking found in the calendar."""

    key: str
    summary: str
    start: datetime
    end: datetime
    all_day: bool
    reservation_code: str | None
    phone_last4: str | None

    def as_data(self) -> dict[str, Any]:
        """Fields stored in the stay's subentry (calendar-derived part)."""
        return {
            "source": "calendar",
            "uid": self.key,
            "summary": self.summary,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "all_day": self.all_day,
            "reservation_code": self.reservation_code,
            "phone_last4": self.phone_last4,
        }


def split_titles(text: str | None) -> list[str]:
    """Split a comma/semicolon separated filter into lower-case words."""
    if not text:
        return []
    return [part.strip().lower() for part in re.split(r"[,;\n]", text) if part.strip()]


def parse_time(value: str, fallback: time) -> time:
    """Parse HH:MM[:SS]."""
    try:
        return time.fromisoformat(value)
    except TypeError, ValueError:
        return fallback


def to_local(value: date | datetime, at: time) -> datetime:
    """Return an aware local datetime. Whole days get the given check-in/out time."""
    zone = dt_util.get_default_time_zone()
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=zone)
        return value.astimezone(zone)
    return datetime.combine(value, at, tzinfo=zone)


def parse_event(
    event: Any,
    *,
    checkin: time,
    checkout: time,
    only: list[str],
    ignore: list[str],
) -> StayEvent | None:
    """Turn a calendar event into a booking, or None if it should be ignored."""
    summary = (getattr(event, "summary", "") or "").strip()
    description = getattr(event, "description", "") or ""
    lowered = summary.lower()
    if any(word in lowered for word in ignore):
        return None
    if only and not any(word in lowered for word in only):
        return None

    raw_start, raw_end = event.start, event.end
    all_day = not isinstance(raw_start, datetime)
    start = to_local(raw_start, checkin)
    end = to_local(raw_end, checkout)
    if end <= start:
        return None

    code_match = _CODE_RE.search(description)
    phone_match = _PHONE_RE.search(description)
    uid = getattr(event, "uid", None)
    recurrence = getattr(event, "recurrence_id", None)
    if uid:
        key = f"{uid}#{recurrence}" if recurrence else str(uid)
    else:
        digest = hashlib.sha1(f"{summary}|{start.isoformat()}".encode()).hexdigest()
        key = f"hash-{digest[:16]}"
    return StayEvent(
        key=key,
        summary=summary,
        start=start,
        end=end,
        all_day=all_day,
        reservation_code=code_match.group(1).upper() if code_match else None,
        phone_last4=phone_match.group(1) if phone_match else None,
    )


def guest_label(data: dict[str, Any]) -> str:
    """Short label for a stay: a real guest name, else the reservation code, else the title."""
    summary = (data.get("summary") or "").strip()
    if summary and summary.lower() not in _GENERIC_TITLES:
        return summary
    return data.get("reservation_code") or summary or "Stay"


def stay_title(data: dict[str, Any]) -> str:
    """Title shown for the stay in Devices & services."""
    start = dt_util.parse_datetime(data["start"])
    end = dt_util.parse_datetime(data["end"])
    label = guest_label(data)
    if start is None or end is None:
        return label
    return f"{label} {start:%d/%m}–{end:%d/%m}"


def activation_window(
    start: datetime, end: datetime, start_offset: int, end_offset: int
) -> tuple[datetime, datetime] | None:
    """Return when the guests' access is valid (offsets in minutes, may be negative)."""
    begin = start + timedelta(minutes=start_offset)
    finish = end + timedelta(minutes=end_offset)
    if finish <= begin:
        return None
    return begin, finish
