"""Calendar item conversion helpers, including raw all-day correction."""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from exchangelib.items import CalendarItem as CalendarItemModel
from exchangelib.properties import HTMLBody

from ..errors import ExchangeError
from .fields import _RAW_END_FIELD, _RAW_START_FIELD


def to_python_point(value: object) -> dt.datetime | dt.date | None:
    """Convert an EWSDateTime/EWSDate to a plain datetime/date.

    Both subclass their stdlib counterparts, but keeping exchangelib types out
    of the domain models means nothing downstream can accidentally depend on
    EWS behaviour.
    """
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return dt.datetime(
            value.year,
            value.month,
            value.day,
            value.hour,
            value.minute,
            value.second,
            value.microsecond,
            tzinfo=plain_tzinfo(value.tzinfo),
            fold=value.fold,
        )
    if isinstance(value, dt.date):
        return dt.date(value.year, value.month, value.day)
    return None


def calendar_item_points(
    item: CalendarItemModel,
    *,
    start_timezone: str | None = None,
    end_timezone: str | None = None,
) -> tuple[dt.datetime | dt.date | None, dt.datetime | dt.date | None]:
    """Return trustworthy internal bounds for one parsed CalendarItem.

    exchangelib 5.6 subtracts 24 elapsed hours from an all-day End before
    converting it to the end zone. That changes the local date across a spring
    offset increase. PidLidAppointmentEndWhole remains the original exclusive
    EWS instant, so convert that instant to its local exclusive DATE first and
    only then subtract one calendar day for ExDAV's retained inclusive end.
    """
    if not item.is_all_day:
        return to_python_point(item.start), to_python_point(item.end)

    start_key = start_timezone or calendar_timezone_key(item, "start")
    end_key = end_timezone or calendar_timezone_key(item, "end")
    raw_start = to_aware_datetime(getattr(item, _RAW_START_FIELD, None))
    raw_end = to_aware_datetime(getattr(item, _RAW_END_FIELD, None))
    if raw_start is None or raw_end is None:
        raise ExchangeError(
            "all-day calendar item lacks authoritative AppointmentStartWhole/"
            "AppointmentEndWhole evidence"
        )
    if raw_end.astimezone(dt.UTC) <= raw_start.astimezone(dt.UTC):
        raise ExchangeError("all-day calendar item has a non-positive authoritative span")

    start_date = raw_start.astimezone(ZoneInfo(start_key)).date()
    exclusive_end = raw_end.astimezone(ZoneInfo(end_key)).date()
    if exclusive_end <= start_date:
        raise ExchangeError("all-day calendar item has a non-positive authoritative span")
    return start_date, exclusive_end - dt.timedelta(days=1)


def plain_tzinfo(tzinfo: dt.tzinfo | None) -> dt.tzinfo | None:
    if tzinfo is None:
        return None
    key = getattr(tzinfo, "key", None)
    if key:
        try:
            return ZoneInfo(key)
        except (ZoneInfoNotFoundError, ValueError, ModuleNotFoundError) as exc:
            raise ExchangeError(f"Exchange timezone {key!r} cannot be mapped to IANA") from exc
    if isinstance(tzinfo, dt.timezone):
        return tzinfo
    raise ExchangeError(f"unsupported Exchange tzinfo type {type(tzinfo).__name__}")


def to_aware_datetime(value: object) -> dt.datetime | None:
    converted = to_python_point(value)
    if isinstance(converted, dt.datetime):
        if converted.tzinfo is None:
            raise ExchangeError("Exchange returned a datetime with no timezone")
        return converted
    return None


def deleted_occurrence_start(occurrence: object) -> dt.datetime:
    """Require complete deletion evidence before replacing MIME EXDATEs."""
    start = to_aware_datetime(getattr(occurrence, "start", None))
    if start is None:
        raise ExchangeError("deleted occurrence has no usable timezone-aware start")
    return start


def tz_key(value: object) -> str | None:
    """The IANA key of an EWSTimeZone, or None when Exchange sent an unknown ID."""
    if value is None:
        return None
    key = getattr(value, "key", None)
    if not key:
        return None
    name = str(key)
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, ModuleNotFoundError) as exc:
        raise ExchangeError(f"Exchange timezone {name!r} cannot be mapped to IANA") from exc
    return name


def calendar_timezone_key(item: CalendarItemModel, field_name: str) -> str:
    """Return the EWS timezone field used by this server generation.

    CalendarItem selects ``MeetingTimeZone`` before Exchange 2010 and the
    separate start/end fields on newer APIs. A missing value is ambiguous with
    exchangelib's representation of an unknown Windows timezone ID, so it must
    block conversion instead of being replaced with UTC or mailbox time.
    """
    timezone_field = item.tz_field_for_field_name(field_name)
    key = tz_key(getattr(item, timezone_field.name, None))
    if key is None:
        raise ExchangeError(
            f"Exchange returned no mappable {timezone_field.name} for a calendar item"
        )
    return key


def body_text(item: CalendarItemModel) -> str | None:
    """Return only a safe plain-text description."""
    text = getattr(item, "text_body", None)
    if text:
        return str(text)
    body = getattr(item, "body", None)
    if body is None:
        return None
    if isinstance(body, HTMLBody):
        return None
    return str(body) or None
