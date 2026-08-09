"""Shared transformation constants, types, and value helpers."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from icalendar import Calendar, Component, Timezone, vCategory, vText
from icalendar.parser import Parameters

from .. import __version__
from ..errors import BlockedError
from ..models import SourceDetail

PRODID = f"-//ExDAV//ExDAV {__version__}//EN"

MANAGED_PROPERTY = "X-EXDAV-MANAGED"
SOURCE_UID_PROPERTY = "X-EXDAV-SOURCE-UID"
SOGO_NOTIFICATION_PROPERTY = "X-SOGo-Send-Appointment-Notifications"

# Anything absent from this set is dropped, including every unknown X-property.
_ALLOWED_PROPERTIES = frozenset(
    {
        "UID",
        "SUMMARY",
        "DESCRIPTION",
        "LOCATION",
        "CATEGORIES",
        "CLASS",
        "TRANSP",
        "STATUS",
        "SEQUENCE",
        "DTSTART",
        "DTEND",
        "DURATION",
        "DTSTAMP",
        "CREATED",
        "LAST-MODIFIED",
        "RRULE",
        "RDATE",
        "EXDATE",
        "RECURRENCE-ID",
    }
)

_FORBIDDEN_PROPERTIES = frozenset(
    {
        "ORGANIZER",
        "ATTENDEE",
        "ATTACH",
        "REQUEST-STATUS",
        "SCHEDULE-AGENT",
        "SCHEDULE-STATUS",
        "SCHEDULE-FORCE-SEND",
    }
)

_OWNERSHIP_PROPERTIES = frozenset(
    {
        MANAGED_PROPERTY,
        SOURCE_UID_PROPERTY,
    }
)

_EVENT_SINGLETONS = frozenset(
    {
        "UID",
        "SUMMARY",
        "DESCRIPTION",
        "LOCATION",
        "CLASS",
        "TRANSP",
        "STATUS",
        "SEQUENCE",
        "DTSTART",
        "DTEND",
        "DURATION",
        "DTSTAMP",
        "CREATED",
        "LAST-MODIFIED",
        "RRULE",
        "RECURRENCE-ID",
    }
)

_TIMEZONE_PROPERTIES = frozenset({"TZID"})
_OBSERVANCE_PROPERTIES = frozenset(
    {"DTSTART", "TZOFFSETFROM", "TZOFFSETTO", "TZNAME", "RRULE", "RDATE", "EXDATE"}
)
_OBSERVANCE_SINGLETONS = frozenset({"DTSTART", "TZOFFSETFROM", "TZOFFSETTO", "RRULE"})
_RECURRENCE_PROPERTY_PARAMS = frozenset({"TZID", "VALUE"})
_TZNAME_PARAMS = frozenset({"LANGUAGE"})
_FLATTENED_LIST_PROPERTIES = frozenset({"RDATE", "EXDATE", "CATEGORIES"})

_DEFAULT_DATETIME_VALUE_PROPERTIES = frozenset(
    {
        "DTSTART",
        "DTEND",
        "DTSTAMP",
        "CREATED",
        "LAST-MODIFIED",
        "RDATE",
        "EXDATE",
        "RECURRENCE-ID",
    }
)
_DEFAULT_TEXT_VALUE_PROPERTIES = frozenset(
    {
        "PRODID",
        "VERSION",
        "CALSCALE",
        "METHOD",
        "UID",
        "SUMMARY",
        "DESCRIPTION",
        "LOCATION",
        "CATEGORIES",
        "CLASS",
        "TRANSP",
        "STATUS",
        "TZID",
        "TZNAME",
        MANAGED_PROPERTY.upper(),
        SOURCE_UID_PROPERTY.upper(),
        SOGO_NOTIFICATION_PROPERTY.upper(),
    }
)


@dataclass(frozen=True, slots=True)
class RenderResult:
    ics: bytes
    digest: str


@dataclass(frozen=True, slots=True)
class MasterZone:
    """How the master expresses its times, so repairs can match it exactly."""

    tzinfo: dt.tzinfo
    tzid: str | None
    is_date: bool
    definition: Timezone | None = None

    def localize(self, value: dt.datetime) -> dt.datetime | dt.date:
        moved = value.astimezone(self.tzinfo)
        if self.is_date:
            return moved.date()
        if _is_second_fold(moved):
            raise BlockedError(
                "recurrence identity is the ambiguous second occurrence of a local time"
            )
        return moved

    def stamp(self, component: Component, *names: str) -> None:
        """Force the master's value and timezone shape onto constructed values."""
        for name in names:
            value = component.get(name)
            if value is None:
                continue
            entries = value if isinstance(value, list) else [value]
            for entry in entries:
                params = getattr(entry, "params", None)
                if params is None:
                    continue
                if self.is_date:
                    params.pop("TZID", None)
                    params["VALUE"] = "DATE"
                elif self.tzid and not _entry_is_utc(entry):
                    params["TZID"] = self.tzid
                    params.pop("VALUE", None)
                else:
                    params.pop("TZID", None)
                    params.pop("VALUE", None)


class _NativeText(vText):
    r"""vText whose native backslashes are not mistaken for ``\N`` escapes."""

    def to_ical(self) -> bytes:
        escaped = (
            str(self)
            .replace("\\", "\\\\")
            .replace(";", r"\;")
            .replace(",", r"\,")
            .replace("\r\n", "\n")
            .replace("\r", "\n")
            .replace("\n", r"\n")
        )
        return escaped.encode(getattr(self, "encoding", "utf-8"))


# RFC 5545 permits TAB and newline, but not the remaining C0 controls or DEL.
_CONTROL_CHARS = ({chr(code) for code in range(0x20)} | {chr(0x7F)}) - {"\t", "\n"}


def clean_text(value: Any) -> str:
    r"""Normalize a text value so it can be escaped losslessly."""
    return _clean_control_text(value)


def _clean_control_text(value: Any) -> str:
    text = value if isinstance(value, str) else str(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if any(ch in text for ch in _CONTROL_CHARS):
        text = "".join(ch for ch in text if ch not in _CONTROL_CHARS)
    return text


def _set_optional_text(component: Component, name: str, value: str | None) -> None:
    component.pop(name, None)
    if value:
        component.add(name, _NativeText(clean_text(value)), encode=False)


def _set_exception_text(component: Component, name: str, value: str | None) -> None:
    component.pop(name, None)
    component.add(name, _NativeText(clean_text(value or "")), encode=False)


def _set_categories(
    component: Component, values: tuple[str, ...], *, emit_empty: bool = False
) -> None:
    component.pop("CATEGORIES", None)
    cleaned = [clean_text(value) for value in values]
    if cleaned or emit_empty:
        categories = vCategory([])
        categories.cats = [_NativeText(value) for value in cleaned]
        component.add("CATEGORIES", categories, encode=False)


def _replace(component: Component, name: str, value: Any) -> None:
    """Set a property to exactly one value."""
    if name in component:
        del component[name]
    component.add(name, value)


def _replace_text(component: Component, name: str, value: str) -> None:
    if name in component:
        del component[name]
    text = _NativeText(_clean_control_text(value), params={"VALUE": "TEXT"})
    component.add(name, text, encode=False)


def _replace_native_text(component: Component, name: str, value: str) -> None:
    if name in component:
        del component[name]
    component.add(name, _NativeText(_clean_control_text(value)), encode=False)


_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


def _ensure_stamp(component: Component, detail: SourceDetail) -> None:
    """Give the component stable CREATED/LAST-MODIFIED/DTSTAMP values."""
    if detail.created is not None:
        if detail.created.tzinfo is None:
            raise BlockedError("Exchange CREATED timestamp is floating")
        _replace(component, "CREATED", detail.created.astimezone(dt.UTC))
    modified = detail.last_modified or detail.created or _EPOCH
    if modified.tzinfo is None:
        raise BlockedError("Exchange LAST-MODIFIED timestamp is floating")
    _replace(component, "LAST-MODIFIED", modified.astimezone(dt.UTC))
    _replace(component, "DTSTAMP", modified.astimezone(dt.UTC))


def _resolve_zone(name: str | None) -> ZoneInfo:
    """Map an explicit Exchange timezone to IANA, or refuse."""
    if not name:
        raise BlockedError("event has no explicit Exchange timezone")
    name = {
        "Asia/Katmandu": "Asia/Kathmandu",
        "Etc/UTC": "UTC",
    }.get(name, name)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, ModuleNotFoundError):
        raise BlockedError(f"Exchange timezone {name!r} is not a known IANA timezone") from None


def _detail_zone(detail: SourceDetail) -> ZoneInfo:
    return _resolve_zone(detail.start_timezone)


def _structured_span(
    detail: SourceDetail, zone: MasterZone
) -> tuple[dt.datetime | dt.date, dt.datetime | dt.date]:
    end_zone = _resolve_zone(detail.end_timezone)
    if detail.is_all_day:
        start = _date_in_zone(detail.start, zone.tzinfo)
        inclusive_end = _date_in_zone(detail.end, end_zone)
        if start is None or inclusive_end is None:
            raise BlockedError("all-day event has no complete structured span")
        if inclusive_end < start:
            raise BlockedError("all-day event ends before it starts")
        return start, inclusive_end + dt.timedelta(days=1)
    if not isinstance(detail.start, dt.datetime) or not isinstance(detail.end, dt.datetime):
        raise BlockedError("timed event does not have DATE-TIME structured start and end")
    if detail.start.tzinfo is None or detail.end.tzinfo is None:
        raise BlockedError("Exchange returned a start or end with no timezone")
    start = detail.start.astimezone(zone.tzinfo)
    if getattr(zone.tzinfo, "key", None) == end_zone.key:
        end = detail.end.astimezone(zone.tzinfo)
    else:
        end = detail.end.astimezone(dt.UTC)
    if end.astimezone(dt.UTC) <= start.astimezone(dt.UTC):
        raise BlockedError("timed event does not end after it starts")
    if detail.is_recurring and _is_second_fold(start):
        raise BlockedError("recurring DTSTART is the ambiguous second occurrence of a local time")
    if _is_second_fold(start):
        return start.astimezone(dt.UTC), end.astimezone(dt.UTC)
    if _is_second_fold(end):
        end = end.astimezone(dt.UTC)
    return start, end


def _date_in_zone(
    value: dt.datetime | dt.date | None, timezone: dt.tzinfo
) -> dt.date | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            raise BlockedError("Exchange returned an all-day boundary with no timezone")
        return value.astimezone(timezone).date()
    return value


def _is_second_fold(value: dt.datetime) -> bool:
    if value.tzinfo is None or value.fold != 1:
        return False
    return value.replace(fold=0).utcoffset() != value.utcoffset()


def _is_utc_datetime(value: Any) -> bool:
    return isinstance(value, dt.datetime) and value.tzinfo is not None and (
        value.tzinfo is dt.UTC or getattr(value.tzinfo, "key", None) == "UTC"
    )


def _entry_is_utc(entry: Any) -> bool:
    points = getattr(entry, "dts", None)
    values = (
        [getattr(point, "dt", None) for point in points]
        if points is not None
        else [getattr(entry, "dt", None)]
    )
    return bool(values) and all(_is_utc_datetime(value) for value in values)


def _validate_serializable_folds(calendar: Calendar) -> None:
    for component in calendar.walk("VEVENT"):
        for name in list(component.keys()):
            for entry in _property_entries(component[name]):
                points = getattr(entry, "dts", None)
                for point in points if points is not None else [entry]:
                    value = getattr(point, "dt", None)
                    values = value if isinstance(value, tuple) else (value,)
                    if any(
                        isinstance(candidate, dt.datetime) and _is_second_fold(candidate)
                        for candidate in values
                    ):
                        raise BlockedError(
                            f"event {name} is the ambiguous second occurrence of a local time"
                        )


def _property_entries(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _is_date_value(value: Any) -> bool:
    inner = getattr(value, "dt", None)
    return isinstance(inner, dt.date) and not isinstance(inner, dt.datetime)


def _master_zone(master: Component, fallback: ZoneInfo) -> MasterZone:
    value = master.get("DTSTART")
    inner = getattr(value, "dt", None)
    params = getattr(value, "params", None)
    tzid = str(params.get("TZID")) if params and params.get("TZID") else None
    if isinstance(inner, dt.date) and not isinstance(inner, dt.datetime):
        return MasterZone(tzinfo=fallback, tzid=None, is_date=True)
    if isinstance(inner, dt.datetime) and inner.tzinfo is not None:
        if tzid is None and inner.utcoffset() != dt.timedelta(0):
            raise BlockedError("event has a non-UTC timezone without a TZID")
        return MasterZone(tzinfo=inner.tzinfo, tzid=tzid, is_date=False)
    raise BlockedError(
        "event has a floating DTSTART with no timezone; refusing to guess one"
    )


def _point_key(value: dt.datetime | dt.date, zone: MasterZone) -> str:
    if zone.is_date:
        if isinstance(value, dt.datetime):
            if value.tzinfo is None:
                raise BlockedError("occurrence boundary has no timezone")
            return value.astimezone(zone.tzinfo).date().isoformat()
        return value.isoformat()
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            raise BlockedError("occurrence boundary has no timezone")
        return value.astimezone(dt.UTC).isoformat()
    raise BlockedError("timed occurrence boundary is a DATE")


def _boundary_key(value: dt.datetime | dt.date, zone: MasterZone) -> str:
    if zone.is_date:
        if isinstance(value, dt.datetime):
            if value.tzinfo is None:
                raise BlockedError("Exchange all-day occurrence boundary is floating")
            value = value.astimezone(zone.tzinfo).date()
        return f"date:{value.isoformat()}"
    if not isinstance(value, dt.datetime):
        raise BlockedError("timed Exchange occurrence boundary is a DATE")
    if value.tzinfo is None:
        raise BlockedError("Exchange occurrence detail has a floating time")
    return value.astimezone(dt.UTC).isoformat()


def _singleton(component: Component, name: str, *, required: bool) -> Any:
    value = component.get(name)
    if isinstance(value, list):
        raise BlockedError(f"component repeats singleton property {name}")
    if required and value is None:
        raise BlockedError(f"component has no required {name}")
    return value


def _collect_tzids(components: list[Component]) -> set[str]:
    tzids: set[str] = set()
    for component in components:
        for name in list(component.keys()):
            value = component[name]
            entries = value if isinstance(value, list) else [value]
            for entry in entries:
                params = getattr(entry, "params", None)
                if params:
                    tzid = params.get("TZID")
                    if tzid:
                        tzids.add(str(tzid))
    return tzids


def _whitelisted_parameters(params: Any, allowed: frozenset[str]) -> Parameters:
    if not params:
        return Parameters()
    return Parameters(
        (str(key), value)
        for key, value in params.items()
        if str(key).upper() in allowed
    )
