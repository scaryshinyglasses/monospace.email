"""Parse relative, natural, and ISO-8601 schedule times."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

_REL = re.compile(r"^(?:in\s+|\+)?(\d{1,5})\s*(s|sec|secs|m|min|mins|h|hr|hrs|d|day|days|w|wk|wks)$")
_REL_UNITS = {
    "s": timedelta(seconds=1), "sec": timedelta(seconds=1), "secs": timedelta(seconds=1),
    "m": timedelta(minutes=1), "min": timedelta(minutes=1), "mins": timedelta(minutes=1),
    "h": timedelta(hours=1), "hr": timedelta(hours=1), "hrs": timedelta(hours=1),
    "d": timedelta(days=1), "day": timedelta(days=1), "days": timedelta(days=1),
    "w": timedelta(weeks=1), "wk": timedelta(weeks=1), "wks": timedelta(weeks=1),
}
_CLOCK = re.compile(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$")
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_WEEKDAYS = {
    "monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "wednesday": 2, "wed": 2,
    "thursday": 3, "thu": 3, "friday": 4, "fri": 4, "saturday": 5, "sat": 5, "sunday": 6, "sun": 6,
}


def _err(msg: str) -> Exception:
    from monospace.core.service import ServiceError

    return ServiceError(msg)


def _parse_clock(text: str, *, allow_bare_hour: bool = False) -> tuple[int, int] | None:
    m = _CLOCK.match(text.strip().lower())
    if not m or (not allow_bare_hour and m.group(2) is None and m.group(3) is None):
        return None
    hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if minute >= 60:
        return None
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = (0 if hour == 12 else hour) + (12 if ampm == "pm" else 0)
    elif hour >= 24:
        return None
    return hour, minute


def parse_send_at(value: str, *, now: datetime | None = None) -> str:
    """Parse a future schedule string into an ISO-8601 UTC timestamp.

    Accepts relative offsets (``30m``, ``in 2h``, ``+1d``), natural times (``tomorrow``,
    ``tomorrow 14:30``, ``today 6pm``, ``monday 09:00``, ``18:00``, ``9am``), and ISO dates/datetimes
    (``2026-11-21``, ``2026-11-21 09:00``, ``2026-11-21T09:00:00+05:30``).
    """
    raw = (value or "").strip()
    if not raw:
        raise _err("send_at cannot be empty")
    now = now or datetime.now(timezone.utc)
    local_now = now.astimezone()
    low = re.sub(r"\s+", " ", raw.lower())

    m = _REL.match(low)
    if m:
        dt = now + int(m.group(1)) * _REL_UNITS[m.group(2)]
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds")

    dt_local: datetime | None = None
    if low.startswith(("tomorrow", "today")):
        is_tomorrow = low.startswith("tomorrow")
        rest = low[8 if is_tomorrow else 5:].strip()
        if rest.startswith("at "):
            rest = rest[3:].strip()
        hm = (9, 0) if (is_tomorrow and not rest) else _parse_clock(rest, allow_bare_hour=True) if rest else None
        if hm is None:
            raise _err(f"bad schedule time {value!r}: try 'tomorrow 09:00', 'in 2h', or 'YYYY-MM-DD HH:MM'")
        base = local_now.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
        dt_local = base + timedelta(days=1 if is_tomorrow else 0)
    elif low.split(" ", 1)[0] in _WEEKDAYS:
        parts = low.split(" ", 1)
        target_wd = _WEEKDAYS[parts[0]]
        rest = parts[1].strip() if len(parts) > 1 else ""
        if rest.startswith("at "):
            rest = rest[3:].strip()
        hm = _parse_clock(rest, allow_bare_hour=True) if rest else (9, 0)
        if hm is None:
            raise _err(f"bad schedule time {value!r}")
        days_ahead = (target_wd - local_now.weekday()) % 7
        candidate = local_now.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0) + timedelta(days=days_ahead)
        dt_local = candidate if candidate > local_now else candidate + timedelta(days=7)
    else:
        hm = _parse_clock(low)
        if hm is not None:
            candidate = local_now.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
            dt_local = candidate if candidate > local_now else candidate + timedelta(days=1)
        elif _DATE_ONLY.match(raw):
            try:
                d = datetime.fromisoformat(raw)
            except ValueError as exc:
                raise _err(f"bad schedule date {value!r}") from exc
            dt_local = d.replace(hour=9, minute=0, second=0, microsecond=0, tzinfo=local_now.tzinfo)
        else:
            try:
                parsed = datetime.fromisoformat(raw)
            except ValueError as exc:
                raise _err(
                    f"bad schedule time {value!r}: use '30m', '2h', 'tomorrow 09:00', or 'YYYY-MM-DD[THH:MM]'"
                ) from exc
            dt_local = parsed.replace(tzinfo=local_now.tzinfo) if parsed.tzinfo is None else parsed

    dt_utc = dt_local.astimezone(timezone.utc)
    if dt_utc <= now:
        raise _err(f"send_at must be in the future (got {value!r} → {dt_utc.isoformat(timespec='seconds')})")
    return dt_utc.isoformat(timespec="seconds")
