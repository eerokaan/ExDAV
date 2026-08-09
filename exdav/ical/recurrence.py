"""Recurrence syntax, authority, and temporal-shape validation."""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Sequence
from typing import Any
from zoneinfo import ZoneInfo

from icalendar import Calendar, Component
from icalendar.parser import Contentline
from icalendar.prop import vRecur

from ..errors import BlockedError
from ..models import SourceDetail
from .common import (
    MasterZone,
    _EVENT_SINGLETONS,
    _collect_tzids,
    _is_utc_datetime,
    _master_zone,
    _point_key,
    _property_entries,
    _singleton,
)
from .mime import _unfold_content_lines
from .semantic import _project_recur_atom, _projection_sort_key

_RRULE_PARTS = frozenset(
    {
        "FREQ",
        "UNTIL",
        "COUNT",
        "INTERVAL",
        "BYSECOND",
        "BYMINUTE",
        "BYHOUR",
        "BYDAY",
        "BYMONTHDAY",
        "BYYEARDAY",
        "BYWEEKNO",
        "BYMONTH",
        "BYSETPOS",
        "WKST",
    }
)
_FREQUENCIES = frozenset(
    {"SECONDLY", "MINUTELY", "HOURLY", "DAILY", "WEEKLY", "MONTHLY", "YEARLY"}
)
_WEEKDAYS = frozenset({"MO", "TU", "WE", "TH", "FR", "SA", "SU"})
_INTEGER_RANGES = {
    "BYSECOND": (0, 60, False),
    "BYMINUTE": (0, 59, False),
    "BYHOUR": (0, 23, False),
    "BYMONTHDAY": (-31, 31, True),
    "BYYEARDAY": (-366, 366, True),
    "BYWEEKNO": (-53, 53, True),
    "BYMONTH": (1, 12, False),
    "BYSETPOS": (-366, 366, True),
}

_RRULE_INTEGER = re.compile(r"^[+-]?\d+$")
_RRULE_POSITIVE = re.compile(r"^\d+$")
_RRULE_BYDAY = re.compile(r"^([+-]?\d{1,2})?(MO|TU|WE|TH|FR|SA|SU)$", re.IGNORECASE)
_RRULE_UNTIL = re.compile(r"^\d{8}(?:T\d{6}Z?)?$")

def _validate_source_structure(
    source: Calendar,
    source_text: str,
    master: Component,
    overrides: list[Component],
) -> None:
    """Reject Exchange MIME that does not describe one logical event."""
    if any(
        str(getattr(component, "name", "")).upper() not in ("VEVENT", "VTIMEZONE")
        for component in source.subcomponents
    ):
        raise BlockedError("Exchange MIME mixes VEVENT with another calendar object type")

    components = [master, *overrides]
    _validate_referenced_timezone_errors(source, components)
    uids: set[str] = set()
    for component in components:
        for name in _EVENT_SINGLETONS:
            value = component.get(name)
            if isinstance(value, list):
                raise BlockedError(f"Exchange MIME repeats the singleton property {name}")
        uid = _singleton(component, "UID", required=True)
        uids.add(str(uid))
        _singleton(component, "DTSTART", required=True)
    if len(uids) != 1:
        raise BlockedError("Exchange MIME contains more than one logical UID")
    if any(component.get("RRULE") is not None for component in overrides):
        raise BlockedError("recurrence override carries its own RRULE")

    source_zone = _master_zone(master, ZoneInfo("UTC"))
    for override in overrides:
        _validate_property_shape(override, "RECURRENCE-ID", source_zone, required=True)
    _validate_raw_rrules(source_text)


def _validate_referenced_timezone_errors(
    source: Calendar, components: Sequence[Component]
) -> None:
    referenced = _collect_tzids(list(components))
    if not referenced:
        return
    for timezone in source.walk("VTIMEZONE"):
        tzid = timezone.get("TZID")
        if tzid is None or str(tzid) not in referenced:
            continue
        for component in timezone.walk():
            errors = getattr(component, "errors", None)
            if errors:
                property_name = str(errors[0][0]).upper() if errors[0] else ""
                raise BlockedError(
                    "referenced VTIMEZONE contains a parser-tolerated error in "
                    f"{property_name or 'a property'}"
                )


def _validate_raw_rrules(text: str) -> None:
    stack: list[str] = []
    for line in _unfold_content_lines(text):
        try:
            name, params, value = Contentline(line).parts()
        except ValueError:
            continue
        upper = name.upper()
        if upper == "BEGIN":
            stack.append(value.upper())
            continue
        if upper == "END":
            if stack:
                stack.pop()
            continue
        if upper != "RRULE" or not stack or stack[-1] != "VEVENT":
            continue
        if params:
            raise BlockedError("RRULE carries unsupported property parameters")
        _validate_rrule_text(value)


def _validate_rrule_text(value: str) -> None:
    if not value:
        raise BlockedError("RRULE is empty")
    parsed: dict[str, list[str]] = {}
    for part in value.split(";"):
        if part.count("=") != 1:
            raise BlockedError("RRULE contains a malformed rule part")
        key, raw_values = part.split("=", 1)
        upper = key.upper()
        if upper not in _RRULE_PARTS or upper in parsed or not raw_values:
            raise BlockedError("RRULE contains an unknown, duplicate, or empty rule part")
        part_values = raw_values.split(",")
        if any(not item for item in part_values):
            raise BlockedError("RRULE contains an empty list value")
        parsed[upper] = part_values

    freq = parsed.get("FREQ", [])
    if len(freq) != 1 or freq[0].upper() not in _FREQUENCIES:
        raise BlockedError("RRULE must contain exactly one valid FREQ")
    frequency = freq[0].upper()
    if "COUNT" in parsed and "UNTIL" in parsed:
        raise BlockedError("RRULE cannot contain both COUNT and UNTIL")
    for name in ("COUNT", "INTERVAL"):
        values = parsed.get(name)
        if values is not None:
            if len(values) != 1 or not _RRULE_POSITIVE.fullmatch(values[0]):
                raise BlockedError(f"RRULE {name} is not a positive integer")
            if int(values[0]) <= 0:
                raise BlockedError(f"RRULE {name} must be positive")
    until = parsed.get("UNTIL")
    if until is not None and (
        len(until) != 1 or not _RRULE_UNTIL.fullmatch(until[0])
    ):
        raise BlockedError("RRULE UNTIL is not a valid DATE or DATE-TIME")

    for name, (minimum, maximum, excludes_zero) in _INTEGER_RANGES.items():
        for item in parsed.get(name, []):
            if not _RRULE_INTEGER.fullmatch(item):
                raise BlockedError(f"RRULE {name} contains a non-integer")
            number = int(item)
            if number < minimum or number > maximum or (excludes_zero and number == 0):
                raise BlockedError(f"RRULE {name} contains an out-of-range value")

    for item in parsed.get("BYDAY", []):
        match = _RRULE_BYDAY.fullmatch(item)
        if match is None:
            raise BlockedError("RRULE BYDAY contains an invalid weekday")
        ordinal = match.group(1)
        if ordinal is not None and (int(ordinal) == 0 or abs(int(ordinal)) > 53):
            raise BlockedError("RRULE BYDAY contains an out-of-range ordinal")
        if ordinal is not None and frequency not in ("MONTHLY", "YEARLY"):
            raise BlockedError("numeric BYDAY is only valid with MONTHLY or YEARLY")
        if ordinal is not None and frequency == "YEARLY" and "BYWEEKNO" in parsed:
            raise BlockedError("numeric BYDAY is invalid with YEARLY and BYWEEKNO")
    wkst = parsed.get("WKST")
    if wkst is not None and (
        len(wkst) != 1 or wkst[0].upper() not in _WEEKDAYS
    ):
        raise BlockedError("RRULE WKST is not a valid weekday")
    if "BYWEEKNO" in parsed and frequency != "YEARLY":
        raise BlockedError("RRULE BYWEEKNO is only valid with YEARLY")
    if "BYYEARDAY" in parsed and frequency in ("DAILY", "WEEKLY", "MONTHLY"):
        raise BlockedError("RRULE BYYEARDAY is invalid with this FREQ")
    if "BYMONTHDAY" in parsed and frequency == "WEEKLY":
        raise BlockedError("RRULE BYMONTHDAY is invalid with WEEKLY")
    has_other_by_part = any(
        name.startswith("BY") and name != "BYSETPOS" for name in parsed
    )
    if "BYSETPOS" in parsed and not has_other_by_part:
        raise BlockedError("RRULE BYSETPOS requires another BY rule part")


def _validate_rrule_value(value: Any, dtstart: Any) -> None:
    if not isinstance(value, vRecur) or not value:
        raise BlockedError("RRULE is empty or unparseable")
    try:
        serialized = value.to_ical().decode("utf-8")
    except (AttributeError, UnicodeDecodeError, ValueError, TypeError):
        raise BlockedError("RRULE cannot be serialized safely") from None
    _validate_rrule_text(serialized)

    until_values = value.get("UNTIL")
    if until_values is None:
        return
    entries = until_values if isinstance(until_values, list) else [until_values]
    if len(entries) != 1:
        raise BlockedError("RRULE has more than one UNTIL")
    until = getattr(entries[0], "dt", entries[0])
    start = getattr(dtstart, "dt", None)
    if isinstance(start, dt.date) and not isinstance(start, dt.datetime):
        if not isinstance(until, dt.date) or isinstance(until, dt.datetime):
            raise BlockedError("DATE DTSTART requires a DATE UNTIL")
    elif isinstance(start, dt.datetime):
        if not isinstance(until, dt.datetime) or until.tzinfo is None:
            raise BlockedError("DATE-TIME DTSTART requires a UTC DATE-TIME UNTIL")
        if until.utcoffset() != dt.timedelta(0):
            raise BlockedError("RRULE UNTIL for a timed event must be UTC")
    else:
        raise BlockedError("RRULE has no usable DTSTART context")


def _validate_authoritative_recurrence(master: Component, detail: SourceDetail) -> None:
    if detail.recurrence_rrule is None:
        raise BlockedError(
            "recurring event has no authoritative structured recurrence rule"
        )
    mime_rule = _singleton(master, "RRULE", required=False)
    if mime_rule is None:
        raise BlockedError("structured recurring event has no RRULE in Exchange MIME")
    expected = _parse_structured_rrule(detail.recurrence_rrule)
    _validate_rrule_value(expected, master.get("DTSTART"))
    if _canonical_rrule(expected) != _canonical_rrule(mime_rule):
        raise BlockedError(
            "Exchange MIME recurrence disagrees with authoritative structured recurrence"
        )


def _validate_authoritative_rdates(
    master: Component, detail: SourceDetail, zone: MasterZone
) -> None:
    rdates = _property_entries(master.get("RDATE"))
    if not rdates:
        return
    modified_starts: set[str] = set()
    for occurrence in detail.modified_occurrences:
        if occurrence.original_start is None:
            raise BlockedError("modified occurrence has no original_start")
        modified_starts.add(_point_key(occurrence.original_start, zone))
    for entry in rdates:
        points = getattr(entry, "dts", None)
        if not points:
            raise BlockedError("Exchange MIME has an empty RDATE")
        for point in points:
            value = getattr(point, "dt", None)
            start = value[0] if isinstance(value, tuple) and value else value
            if not isinstance(start, dt.datetime | dt.date):
                raise BlockedError("Exchange MIME RDATE has an unsupported value")
            if _point_key(start, zone) not in modified_starts:
                raise BlockedError(
                    "Exchange MIME RDATE has no authoritative modified-occurrence evidence"
                )


def _parse_structured_rrule(value: str) -> vRecur:
    text = value.strip()
    if text.upper().startswith("RRULE:"):
        text = text.split(":", 1)[1]
    if not text or "\r" in text or "\n" in text:
        raise BlockedError("structured recurrence RRULE is empty or multiline")
    _validate_rrule_text(text)
    try:
        return vRecur.from_ical(text)
    except (TypeError, ValueError):
        raise BlockedError("structured recurrence RRULE cannot be parsed") from None


def _canonical_rrule(value: Any) -> dict[str, tuple[str, ...]]:
    if not isinstance(value, vRecur):
        raise BlockedError("recurrence RRULE is not parsed")
    canonical = {
        str(key).upper(): tuple(
            sorted(
                _projection_sort_key(_project_recur_atom(atom))
                for atom in (raw if isinstance(raw, list) else [raw])
            )
        )
        for key, raw in value.items()
    }
    canonical.setdefault("INTERVAL", (_projection_sort_key("1"),))
    canonical.setdefault("WKST", (_projection_sort_key("MO"),))
    return canonical


def _validate_temporal_consistency(
    master: Component, overrides: Sequence[Component]
) -> None:
    for component in [master, *overrides]:
        for name in _EVENT_SINGLETONS:
            _singleton(component, name, required=False)
        if component.get("DTEND") is not None and component.get("DURATION") is not None:
            raise BlockedError("event carries both DTEND and DURATION")

    zone = _master_zone(master, ZoneInfo("UTC"))
    _validate_property_shape(master, "DTSTART", zone, required=True)
    _validate_property_shape(master, "DTEND", zone, required=True)
    _validate_span_order(master)
    for name in ("RDATE", "EXDATE"):
        _validate_property_shape(master, name, zone, required=False)

    seen: set[str] = set()
    for override in overrides:
        if override.get("RRULE") is not None:
            raise BlockedError("recurrence override carries an RRULE")
        _validate_property_shape(override, "RECURRENCE-ID", zone, required=True)
        override_zone = zone if zone.is_date else _master_zone(override, ZoneInfo("UTC"))
        if override_zone.is_date != zone.is_date:
            raise BlockedError("recurrence override value type differs from its master")
        _validate_property_shape(override, "DTSTART", override_zone, required=True)
        _validate_property_shape(override, "DTEND", override_zone, required=True)
        _validate_span_order(override)
        recurrence_id = _singleton(override, "RECURRENCE-ID", required=True)
        key = _point_key(getattr(recurrence_id, "dt", recurrence_id), zone)
        if key in seen:
            raise BlockedError("recurrence exceptions share a RECURRENCE-ID")
        seen.add(key)


def _validate_property_shape(
    component: Component, name: str, zone: MasterZone, *, required: bool
) -> None:
    value = component.get(name)
    if value is None:
        if required:
            raise BlockedError(f"event has no required {name}")
        return
    entries = value if isinstance(value, list) else [value]
    if not entries:
        raise BlockedError(f"event has an empty {name}")
    for entry in entries:
        points = getattr(entry, "dts", None)
        point_entries = points if points is not None else [entry]
        if not point_entries:
            raise BlockedError(f"event has an empty {name}")
        params = getattr(entry, "params", None) or {}
        for point in point_entries:
            inner = getattr(point, "dt", None)
            if isinstance(inner, tuple):
                _validate_period_shape(inner, params, name, zone)
                continue
            if inner is None:
                raise BlockedError(f"event {name} has an unsupported value type")
            _validate_point_shape(inner, params, name, zone)


def _validate_period_shape(
    value: tuple[Any, ...], params: Any, name: str, zone: MasterZone
) -> None:
    if name != "RDATE" or len(value) != 2:
        raise BlockedError(f"event {name} has an unsupported PERIOD value")
    value_type = str(params.get("VALUE", "")).upper()
    if value_type != "PERIOD" or zone.is_date:
        raise BlockedError("event RDATE PERIOD is inconsistent with DTSTART")
    start, end_or_duration = value
    point_params = dict(params)
    point_params.pop("VALUE", None)
    _validate_point_shape(start, point_params, name, zone)
    if isinstance(end_or_duration, dt.datetime):
        _validate_point_shape(end_or_duration, point_params, name, zone)
        if end_or_duration.astimezone(dt.UTC) <= start.astimezone(dt.UTC):
            raise BlockedError("event RDATE PERIOD does not end after it starts")
    elif isinstance(end_or_duration, dt.timedelta):
        if end_or_duration <= dt.timedelta(0):
            raise BlockedError("event RDATE PERIOD has a non-positive duration")
    else:
        raise BlockedError("event RDATE PERIOD has an unsupported end value")


def _validate_point_shape(value: Any, params: Any, name: str, zone: MasterZone) -> None:
    tzid = str(params.get("TZID")) if params.get("TZID") else None
    value_type = str(params.get("VALUE")).upper() if params.get("VALUE") else None
    if zone.is_date:
        if not isinstance(value, dt.date) or isinstance(value, dt.datetime):
            raise BlockedError(f"event {name} value type differs from DTSTART")
        if tzid is not None or value_type not in (None, "DATE"):
            raise BlockedError(
                f"event {name} has parameters inconsistent with DATE DTSTART"
            )
        return
    if not isinstance(value, dt.datetime) or value.tzinfo is None:
        raise BlockedError(f"event {name} is floating or not a DATE-TIME")
    if value_type in ("DATE", "PERIOD"):
        raise BlockedError(f"event {name} has a value type inconsistent with DTSTART")
    if tzid is None and _is_utc_datetime(value):
        return
    if zone.tzid is not None:
        if tzid != zone.tzid:
            raise BlockedError(f"event {name} timezone differs from DTSTART")
    elif tzid is not None or value.utcoffset() != dt.timedelta(0):
        raise BlockedError(f"event {name} is not consistently UTC")


def _validate_span_order(component: Component) -> None:
    start_prop = _singleton(component, "DTSTART", required=True)
    end_prop = _singleton(component, "DTEND", required=True)
    start = getattr(start_prop, "dt", None)
    end = getattr(end_prop, "dt", None)
    if not isinstance(start, dt.datetime | dt.date) or not isinstance(
        end, dt.datetime | dt.date
    ):
        raise BlockedError("event span has unusable boundaries")
    if isinstance(start, dt.datetime) and isinstance(end, dt.datetime):
        ordered = end.astimezone(dt.UTC) > start.astimezone(dt.UTC)
    else:
        ordered = end > start
    if not ordered:
        raise BlockedError("event DTEND does not follow DTSTART")
