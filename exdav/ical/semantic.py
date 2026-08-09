"""Canonical semantic projection and ownership extraction."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from typing import Any

from icalendar import Calendar, Component
from icalendar.prop import vDDDLists, vDDDTypes, vRecur

from .. import DIGEST_VERSION
from .common import (
    MANAGED_PROPERTY,
    SOGO_NOTIFICATION_PROPERTY,
    _ALLOWED_PROPERTIES,
    _DEFAULT_DATETIME_VALUE_PROPERTIES,
    _DEFAULT_TEXT_VALUE_PROPERTIES,
    _FLATTENED_LIST_PROPERTIES,
    _OBSERVANCE_PROPERTIES,
    _OWNERSHIP_PROPERTIES,
    _TIMEZONE_PROPERTIES,
)
from .mime import _parse_calendar_text

# Servers legitimately rewrite these; including them would produce update loops.
_DIGEST_EXCLUDED = frozenset({"DTSTAMP", "CREATED", "LAST-MODIFIED", "PRODID"})
_SERVER_MANAGED_EXCLUSIONS = {
    "VCALENDAR": frozenset({"PRODID"}),
    "VEVENT": frozenset({"DTSTAMP", "CREATED", "LAST-MODIFIED"}),
    "VTIMEZONE": frozenset({"LAST-MODIFIED", "X-LIC-LOCATION"}),
}


def semantic_digest(ics: bytes) -> str:
    """Return a stable fingerprint of what an ICS resource means."""
    projection = semantic_projection(ics)
    payload = json.dumps(projection, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def semantic_projection(ics: bytes) -> dict[str, Any]:
    """Canonical structure used for digesting and comparison."""
    try:
        calendar = _parse_calendar_text(ics.decode("utf-8"))
    except UnicodeDecodeError:
        return {"version": DIGEST_VERSION, "error": "invalid-utf8"}
    except (ValueError, TypeError) as exc:
        return {"version": DIGEST_VERSION, "error": f"unparseable: {type(exc).__name__}"}

    components = [_project_component(component) for component in calendar.walk("VEVENT")]
    components.sort(key=_projection_sort_key)
    timezones = [_project_timezone(component) for component in calendar.walk("VTIMEZONE")]
    timezones.sort(key=_projection_sort_key)

    return {
        "version": DIGEST_VERSION,
        "calendar": {
            name: _project_property(calendar.get(name), name)
            for name in ("VERSION", "CALSCALE", "METHOD")
        },
        "vevents": components,
        "timezones": timezones,
        "component-types": sorted(
            str(getattr(component, "name", "")).upper()
            for component in calendar.subcomponents
        ),
        "forbidden": _project_forbidden_content(calendar),
    }


def _project_component(component: Component) -> dict[str, Any]:
    projected: dict[str, list[Any]] = {}
    for name in list(component.keys()):
        upper = str(name).upper()
        if upper in _DIGEST_EXCLUDED:
            continue
        is_extension = (
            upper in _OWNERSHIP_PROPERTIES
            or upper == SOGO_NOTIFICATION_PROPERTY.upper()
        )
        if upper not in _ALLOWED_PROPERTIES and not is_extension:
            continue
        projected[upper] = _project_property(component[name], upper)
    return {"properties": projected}


def _project_timezone(component: Component) -> dict[str, Any]:
    properties = {
        name: _project_property(component.get(name), name)
        for name in sorted(_TIMEZONE_PROPERTIES)
        if component.get(name) is not None
    }
    observances = []
    for subcomponent in component.subcomponents:
        name = str(getattr(subcomponent, "name", "")).upper()
        if name not in ("STANDARD", "DAYLIGHT"):
            continue
        projected = {
            "name": name,
            "properties": {
                prop: _project_property(subcomponent.get(prop), prop)
                for prop in sorted(_OBSERVANCE_PROPERTIES)
                if subcomponent.get(prop) is not None
            },
        }
        observances.append(projected)
    observances.sort(key=_projection_sort_key)
    return {"properties": properties, "observances": observances}


def _project_forbidden_content(calendar: Calendar) -> list[dict[str, Any]]:
    forbidden: list[dict[str, Any]] = []
    allowed_by_component = {
        "VCALENDAR": {"PRODID", "VERSION", "CALSCALE"},
        "VEVENT": set(_ALLOWED_PROPERTIES)
        | set(_OWNERSHIP_PROPERTIES)
        | {SOGO_NOTIFICATION_PROPERTY.upper()},
        "VTIMEZONE": set(_TIMEZONE_PROPERTIES),
        "STANDARD": set(_OBSERVANCE_PROPERTIES),
        "DAYLIGHT": set(_OBSERVANCE_PROPERTIES),
    }
    for component in calendar.walk():
        component_name = str(getattr(component, "name", "")).upper()
        allowed = allowed_by_component.get(component_name)
        if allowed is None:
            forbidden.append(
                {
                    "component": component_name,
                    "properties": _project_all_properties(component),
                }
            )
            continue
        for name in list(component.keys()):
            upper = str(name).upper()
            server_managed = upper in _SERVER_MANAGED_EXCLUSIONS.get(
                component_name, frozenset()
            )
            if upper not in allowed and not server_managed:
                forbidden.append(
                    {
                        "component": component_name,
                        "property": upper,
                        "value": _project_property(component[name], upper),
                    }
                )
    forbidden.sort(key=_projection_sort_key)
    return forbidden


def _project_all_properties(component: Component) -> dict[str, Any]:
    component_name = str(getattr(component, "name", "")).upper()
    excluded = _SERVER_MANAGED_EXCLUSIONS.get(component_name, frozenset())
    return {
        str(name).upper(): _project_property(component[name], str(name).upper())
        for name in sorted(component.keys(), key=lambda item: str(item).upper())
        if str(name).upper() not in excluded
    }


def _project_property(value: Any, property_name: str) -> list[Any]:
    if value is None:
        return []
    entries = value if isinstance(value, list) else [value]
    if property_name.upper() in _FLATTENED_LIST_PROPERTIES:
        return _project_flattened_property(entries, property_name)
    return sorted(
        (_project_value(entry, property_name) for entry in entries),
        key=_projection_sort_key,
    )


def _project_flattened_property(entries: list[Any], property_name: str) -> list[Any]:
    projected: dict[str, Any] = {}
    upper = property_name.upper()
    for entry in entries:
        params = _project_params(getattr(entry, "params", None), upper)
        if upper == "CATEGORIES":
            categories = getattr(entry, "cats", None)
            values = categories if categories is not None else [entry]
            for value in values:
                atom = {"kind": "category", "value": str(value), "params": params}
                projected[_projection_sort_key(atom)] = atom
            continue
        points = getattr(entry, "dts", None)
        if not points:
            atom = _project_value(entry, upper)
            projected[_projection_sort_key(atom)] = atom
            continue
        for point in points:
            native = getattr(point, "dt", None)
            if isinstance(native, tuple):
                value = _project_period(native)
                kind = "period"
            else:
                value = _project_point(native)
                kind = "datetime"
            atom = {"kind": kind, "value": value, "params": params}
            projected[_projection_sort_key(atom)] = atom
    return [projected[key] for key in sorted(projected)]


def _projection_sort_key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _project_value(value: Any, property_name: str) -> Any:
    params = _project_params(getattr(value, "params", None), property_name)
    if isinstance(value, vDDDLists):
        points = sorted(
            (
                _project_period(entry.dt)
                if isinstance(entry.dt, tuple)
                else _project_point(entry.dt)
                for entry in value.dts
            ),
            key=_projection_sort_key,
        )
        return {"kind": "list", "values": points, "params": params}
    if isinstance(value, vDDDTypes):
        if isinstance(value.dt, tuple):
            return {"kind": "period", "value": _project_period(value.dt), "params": params}
        return {"kind": "datetime", "value": _project_point(value.dt), "params": params}
    if isinstance(value, vRecur):
        canonical = {
            str(key).upper(): sorted(
                (_project_recur_atom(v) for v in (val if isinstance(val, list) else [val])),
                key=_projection_sort_key,
            )
            for key, val in value.items()
        }
        return {"kind": "recur", "value": canonical, "params": params}
    if isinstance(value, dt.datetime | dt.date | dt.timedelta):
        return {"kind": "datetime", "value": _project_point(value), "params": params}
    if isinstance(value, (list, tuple)):
        return {"kind": "seq", "values": sorted(str(v) for v in value), "params": params}
    categories = getattr(value, "cats", None)
    if categories is not None:
        return {"kind": "set", "values": sorted(str(c) for c in categories), "params": params}
    native_offset = getattr(value, "td", None)
    if isinstance(native_offset, dt.timedelta):
        return {
            "kind": "duration",
            "value": int(native_offset.total_seconds()),
            "params": params,
        }
    return {"kind": "text", "value": str(value), "params": params}


def _project_recur_atom(value: Any) -> Any:
    if isinstance(value, dt.datetime | dt.date | dt.timedelta):
        return _project_point(value)
    return str(value).upper()


def _project_params(params: Any, property_name: str) -> dict[str, Any]:
    if not params:
        return {}
    projected: dict[str, Any] = {}
    for key, value in params.items():
        upper = str(key).upper()
        values = value if isinstance(value, (list, tuple)) else [value]
        normalized = [str(item) for item in values]
        if upper in ("VALUE", "RANGE", "RELATED", "ENCODING"):
            normalized = [item.upper() for item in normalized]
        if upper == "VALUE" and len(normalized) == 1:
            default = _default_value_type(property_name)
            if default is not None and normalized[0] == default:
                continue
        projected[upper] = sorted(normalized)
    return projected


def _default_value_type(property_name: str) -> str | None:
    upper = property_name.upper()
    if upper in _DEFAULT_DATETIME_VALUE_PROPERTIES:
        return "DATE-TIME"
    if upper in _DEFAULT_TEXT_VALUE_PROPERTIES:
        return "TEXT"
    return None


def _project_point(value: Any) -> str:
    if isinstance(value, dt.datetime):
        tzid = getattr(value.tzinfo, "key", None)
        if value.tzinfo is None:
            return f"floating:{value.isoformat()}"
        if tzid:
            return f"zoned:{tzid}:{value.replace(tzinfo=None).isoformat()}"
        return f"utc:{value.astimezone(dt.UTC).replace(tzinfo=None).isoformat()}"
    if isinstance(value, dt.date):
        return f"date:{value.isoformat()}"
    if isinstance(value, dt.timedelta):
        return f"duration:{int(value.total_seconds())}"
    return f"other:{value}"


def _project_period(value: tuple[Any, Any]) -> dict[str, str]:
    start, end_or_duration = value
    return {
        "start": _project_point(start),
        "end": _project_point(end_or_duration),
    }


def extract_management(ics: bytes) -> tuple[bool, str | None]:
    """Return a strict management marker and the resource UID."""
    try:
        text = ics.decode("utf-8")
    except UnicodeDecodeError:
        return (False, None)
    try:
        calendar = _parse_calendar_text(text)
    except (ValueError, TypeError):
        return (False, None)

    direct_events = [
        component
        for component in calendar.subcomponents
        if str(getattr(component, "name", "")).upper() == "VEVENT"
    ]
    if any(
        str(getattr(component, "name", "")).upper() not in ("VEVENT", "VTIMEZONE")
        for component in calendar.subcomponents
    ):
        return (False, None)
    if calendar.walk("VTODO") or calendar.walk("VJOURNAL"):
        return (False, None)
    events = list(calendar.walk("VEVENT"))
    if len(events) != len(direct_events) or not events:
        return (False, None)

    masters: list[Component] = []
    seen_recurrence_ids: set[str] = set()
    for component in events:
        uid = component.get("UID")
        if uid is None or isinstance(uid, list):
            return (False, None)
        recurrence_id = component.get("RECURRENCE-ID")
        if isinstance(recurrence_id, list):
            return (False, None)
        if recurrence_id is None:
            masters.append(component)
        else:
            key = _project_point(getattr(recurrence_id, "dt", recurrence_id))
            if key in seen_recurrence_ids:
                return (False, None)
            seen_recurrence_ids.add(key)
    if len(masters) != 1:
        return (False, None)

    uids = {str(component.get("UID")) for component in events}
    if len(uids) != 1:
        return (False, None)
    master = masters[0]
    marker = master.get(MANAGED_PROPERTY)
    placement_valid = not isinstance(marker, list) and not any(
        component.get(MANAGED_PROPERTY) is not None
        for component in events
        if component is not master
    )
    managed = placement_valid and marker is not None and str(marker).upper() == "TRUE"
    return (managed, next(iter(uids)))
