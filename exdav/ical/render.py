"""Sanitized Exchange-to-iCalendar rendering orchestration."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from zoneinfo import ZoneInfo

from icalendar import Calendar, Component, Event

from ..errors import BlockedError
from ..logging import get_logger
from ..models import LocalEvent, OccurrenceDetail, SourceDetail
from ..profiles import ServerProfile
from .common import (
    _ALLOWED_PROPERTIES,
    _FORBIDDEN_PROPERTIES,
    _OBSERVANCE_PROPERTIES,
    _OWNERSHIP_PROPERTIES,
    _RECURRENCE_PROPERTY_PARAMS,
    _TIMEZONE_PROPERTIES,
    MANAGED_PROPERTY,
    PRODID,
    SOGO_NOTIFICATION_PROPERTY,
    SOURCE_UID_PROPERTY,
    MasterZone,
    RenderResult,
    _boundary_key,
    _collect_tzids,
    _detail_zone,
    _ensure_stamp,
    _is_date_value,
    _is_utc_datetime,
    _master_zone,
    _point_key,
    _property_entries,
    _replace,
    _replace_native_text,
    _replace_text,
    _set_categories,
    _set_exception_text,
    _set_optional_text,
    _singleton,
    _structured_span,
    _validate_serializable_folds,
    _whitelisted_parameters,
)
from .mime import _extract_calendar_text, _parse_calendar_text, _RelevantCalendarError
from .recurrence import (
    _validate_authoritative_rdates,
    _validate_authoritative_recurrence,
    _validate_rrule_value,
    _validate_source_structure,
    _validate_temporal_consistency,
)
from .semantic import semantic_digest
from .timezone import (
    standard_vtimezone,
)

log = get_logger("transform")


def _normalize_exchange_all_day_recurrence_ids(
    overrides: Sequence[Component], detail: SourceDetail
) -> None:
    """Normalize Exchange's midnight zoned all-day recurrence IDs to DATE."""
    zone = _detail_zone(detail)
    for override in overrides:
        recurrence_id = _singleton(override, "RECURRENCE-ID", required=True)
        parameters = {str(key).upper() for key in recurrence_id.params}
        if not parameters.issubset({"TZID", "VALUE"}):
            raise BlockedError("all-day recurrence ID has unsupported parameters")
        point = getattr(recurrence_id, "dt", None)
        if isinstance(point, dt.date) and not isinstance(point, dt.datetime):
            continue
        if not isinstance(point, dt.datetime) or point.tzinfo is None:
            raise BlockedError("all-day recurrence ID is not an aware midnight value")
        local = point.astimezone(zone)
        if local.timetz().replace(tzinfo=None) != dt.time():
            raise BlockedError("all-day recurrence ID is not an aware midnight value")
        _replace(override, "RECURRENCE-ID", local.date())

_SENSITIVITY_TO_CLASS = {
    "Normal": "PUBLIC",
    "Personal": "PRIVATE",
    "Private": "PRIVATE",
    "Confidential": "CONFIDENTIAL",
}


class Renderer:
    """Build the sanitized VCALENDAR ExDAV wants the destination to hold."""

    def __init__(
        self,
        profile: ServerProfile,
        timezone: ZoneInfo,
    ) -> None:
        self._profile = profile
        self._timezone = timezone

    def render(
        self,
        event: LocalEvent,
        detail: SourceDetail,
        exceptions: dict[str, SourceDetail] | None = None,
    ) -> RenderResult:
        """Render one logical event. Raise BlockedError on bad data."""
        try:
            return self._render(event, detail, exceptions)
        except RecursionError:
            raise BlockedError(
                "Exchange MIME or iCalendar content exceeds safe nesting depth"
            ) from None

    def _render(
        self,
        event: LocalEvent,
        detail: SourceDetail,
        exceptions: dict[str, SourceDetail] | None,
    ) -> RenderResult:
        parsed_source = self._parse_source(detail)
        if parsed_source is None:
            if detail.is_recurring:
                raise BlockedError(
                    "recurring event has no parseable MIME content and cannot be rendered"
                )
            master = self._render_from_fields(detail)
            exception_components: list[Event] = []
        else:
            source, source_text = parsed_source
            master, exception_components = self._render_from_mime(
                source, source_text, detail, exceptions or {}
            )

        calendar = Calendar()
        calendar.add("PRODID", PRODID)
        calendar.add("VERSION", "2.0")
        calendar.add("CALSCALE", "GREGORIAN")
        self._apply_identity(master, event, detail, is_master=True)
        for component in exception_components:
            self._apply_identity(component, event, detail, is_master=False)

        used_tzids = _collect_tzids([master, *exception_components])
        for tzid in sorted(used_tzids):
            calendar.add_component(standard_vtimezone(tzid))
        calendar.add_component(master)
        for component in exception_components:
            calendar.add_component(component)

        ics = self._serialize(calendar)
        digest = semantic_digest(ics)
        return RenderResult(ics=ics, digest=digest)

    def _parse_source(self, detail: SourceDetail) -> tuple[Calendar, str] | None:
        if not detail.mime_content:
            return None
        try:
            text = _extract_calendar_text(detail.mime_content)
            parsed = _parse_calendar_text(text, allow_discarded_errors=True)
        except _RelevantCalendarError as exc:
            raise BlockedError(
                f"Exchange MIME content is not valid iCalendar: {exc}"
            ) from None
        except (UnicodeDecodeError, ValueError, TypeError) as exc:
            if detail.is_recurring:
                raise BlockedError(
                    f"Exchange MIME content is not valid iCalendar: {exc}"
                ) from None
            log.warning("unparseable MIME for a single event; using structured fields")
            return None
        return parsed, text

    def _render_from_mime(
        self,
        source: Calendar,
        source_text: str,
        detail: SourceDetail,
        exceptions: dict[str, SourceDetail],
    ) -> tuple[Event, list[Event]]:
        events = [c for c in source.walk("VEVENT")]
        if not events:
            raise BlockedError("Exchange MIME content contains no VEVENT")
        masters = [e for e in events if e.get("RECURRENCE-ID") is None]
        overrides = [e for e in events if e.get("RECURRENCE-ID") is not None]
        if len(masters) != 1:
            raise BlockedError(
                f"expected exactly one recurrence master in Exchange MIME, found {len(masters)}"
            )
        if overrides and not detail.is_recurring:
            raise BlockedError("non-recurring event carries RECURRENCE-ID components")
        if detail.is_all_day and detail.is_recurring:
            _normalize_exchange_all_day_recurrence_ids(overrides, detail)

        _validate_source_structure(source, source_text, masters[0], overrides)
        master = self._copy_recurrence_skeleton(masters[0])
        master_zone = self._apply_master_fields(master, masters[0], detail)
        rendered_overrides: list[Event] = []
        if detail.is_recurring:
            _validate_temporal_consistency(master, [])
            _validate_authoritative_recurrence(master, detail)
            _validate_authoritative_rdates(master, detail, master_zone)
            self._repair_series(
                master, rendered_overrides, detail, exceptions, master_zone
            )
            self._validate_recurrence(master, rendered_overrides)
        elif any(master.get(name) is not None for name in ("RRULE", "RDATE", "EXDATE")):
            raise BlockedError("non-recurring event carries recurrence properties")
        return master, rendered_overrides

    @staticmethod
    def _validate_recurrence(master: Event, overrides: list[Event]) -> None:
        if "RRULE" not in master and "RDATE" not in master:
            raise BlockedError("recurring event has neither RRULE nor RDATE")
        _validate_temporal_consistency(master, overrides)
        rule = _singleton(master, "RRULE", required=False)
        if rule is not None:
            _validate_rrule_value(rule, master.get("DTSTART"))

    @staticmethod
    def _copy_recurrence_skeleton(source: Component) -> Event:
        target = Event()
        for upper in ("RRULE", "RDATE", "EXDATE"):
            value = source.get(upper)
            if value is None:
                continue
            for entry in value if isinstance(value, list) else [value]:
                if upper == "RRULE":
                    target.add(upper, entry, encode=False)
                    continue
                points = getattr(entry, "dts", None)
                if not points:
                    raise BlockedError(f"Exchange MIME has an empty {upper}")
                target.add(
                    upper,
                    [getattr(point, "dt", None) for point in points],
                    parameters=_whitelisted_parameters(
                        getattr(entry, "params", None), _RECURRENCE_PROPERTY_PARAMS
                    ),
                )
        return target

    def _apply_master_fields(
        self,
        target: Event,
        mime_master: Component,
        detail: SourceDetail,
    ) -> MasterZone:
        zone = self._structured_master_zone(mime_master, detail)
        start, end = _structured_span(detail, zone)
        _replace(target, "DTSTART", start)
        _replace(target, "DTEND", end)
        target.pop("DURATION", None)
        zone.stamp(target, "DTSTART", "DTEND")
        self._normalize_recurrence_points(target, zone)
        _set_optional_text(target, "SUMMARY", detail.subject)
        _set_optional_text(target, "DESCRIPTION", detail.body_text)
        _set_optional_text(target, "LOCATION", detail.location)
        _set_categories(target, detail.categories)
        self._apply_status_fields(target, detail)
        _ensure_stamp(target, detail)
        return zone

    def _structured_master_zone(
        self,
        mime_master: Component,
        detail: SourceDetail,
    ) -> MasterZone:
        if detail.is_all_day:
            mime_is_date = _is_date_value(mime_master.get("DTSTART"))
            if detail.is_recurring and not mime_is_date:
                raise BlockedError(
                    "structured all-day series disagrees with the MIME recurrence value type"
                )
            return MasterZone(tzinfo=_detail_zone(detail), tzid=None, is_date=True)
        structured_zone = _detail_zone(detail)
        if not detail.is_recurring:
            return MasterZone(tzinfo=dt.UTC, tzid=None, is_date=False)
        mime_zone = _master_zone(mime_master, self._timezone)
        if mime_zone.is_date:
            raise BlockedError(
                "structured timed series disagrees with the MIME recurrence value type"
            )
        return MasterZone(
            tzinfo=structured_zone,
            tzid=structured_zone.key,
            is_date=False,
        )

    def _render_from_fields(self, detail: SourceDetail) -> Event:
        event = Event()
        if detail.is_all_day:
            zone = MasterZone(tzinfo=_detail_zone(detail), tzid=None, is_date=True)
        else:
            zone = MasterZone(tzinfo=dt.UTC, tzid=None, is_date=False)
        start, end = _structured_span(detail, zone)
        event.add("DTSTART", start)
        event.add("DTEND", end)
        zone.stamp(event, "DTSTART", "DTEND")
        _set_optional_text(event, "SUMMARY", detail.subject)
        _set_optional_text(event, "DESCRIPTION", detail.body_text)
        _set_optional_text(event, "LOCATION", detail.location)
        _set_categories(event, detail.categories)
        self._apply_status_fields(event, detail)
        _ensure_stamp(event, detail)
        return event

    def _apply_status_fields(self, event: Event, detail: SourceDetail) -> None:
        def apply(name: str, value: object) -> None:
            _replace(event, name, value)

        apply("CLASS", _SENSITIVITY_TO_CLASS.get(detail.sensitivity or "Normal", "PUBLIC"))
        busy = detail.free_busy_status or "Busy"
        apply("TRANSP", "TRANSPARENT" if busy == "Free" else "OPAQUE")
        if detail.is_cancelled:
            apply("STATUS", "CANCELLED")
        elif busy == "Tentative":
            apply("STATUS", "TENTATIVE")
        else:
            apply("STATUS", "CONFIRMED")
        if detail.sequence is not None:
            sequence = int(detail.sequence)
            if sequence < 0:
                raise BlockedError("Exchange SEQUENCE is negative")
            apply("SEQUENCE", sequence)

    def _repair_series(
        self,
        master: Event,
        overrides: list[Event],
        detail: SourceDetail,
        exceptions: dict[str, SourceDetail],
        zone: MasterZone,
    ) -> None:
        modified: dict[str, OccurrenceDetail] = {}
        for occurrence in detail.modified_occurrences:
            if occurrence.original_start is None:
                raise BlockedError("modified occurrence has no original_start")
            key = _point_key(occurrence.original_start, zone)
            if key in modified:
                raise BlockedError("modified occurrences share an original_start")
            modified[key] = occurrence
        deleted: dict[str, dt.datetime] = {}
        for start in detail.deleted_occurrence_starts:
            key = _point_key(start, zone)
            deleted[key] = start
        if set(modified) & set(deleted):
            raise BlockedError("an occurrence is both modified and deleted")

        overrides.clear()
        deleted_points: dict[str, dt.datetime | dt.date] = {}
        master.pop("EXDATE", None)
        for key in sorted(modified):
            occurrence = modified[key]
            if not occurrence.ews_id:
                raise BlockedError("modified occurrence has no fetchable Exchange ID")
            source = exceptions.get(occurrence.ews_id)
            if source is None:
                raise BlockedError("modified occurrence detail is missing")
            if source.ews_id != occurrence.ews_id:
                raise BlockedError("modified occurrence detail identity disagrees")
            overrides.append(self._build_override(occurrence, source, zone))
        for key in sorted(deleted):
            deleted_points[key] = zone.localize(deleted[key])
        if deleted_points:
            points = [deleted_points[key] for key in sorted(deleted_points)]
            if zone.is_date:
                master.add("EXDATE", points)
            else:
                local = [point for point in points if not _is_utc_datetime(point)]
                utc = [point for point in points if _is_utc_datetime(point)]
                for group in (local, utc):
                    if group:
                        master.add("EXDATE", group)
            zone.stamp(master, "EXDATE")

    def _build_override(
        self,
        occurrence: OccurrenceDetail,
        source: SourceDetail,
        zone: MasterZone,
    ) -> Event:
        if occurrence.original_start is None:
            raise BlockedError("modified occurrence has no original_start")
        if source.is_all_day != zone.is_date:
            raise BlockedError("exception all-day shape differs from its recurring master")
        if (
            occurrence.start is not None
            and source.start is not None
            and _boundary_key(occurrence.start, zone) != _boundary_key(source.start, zone)
        ):
            raise BlockedError("modified occurrence detail changed during rendering")
        if occurrence.end is not None and source.end is not None:
            source_end = source.end
            if (
                zone.is_date
                and isinstance(source_end, dt.date)
                and not isinstance(source_end, dt.datetime)
            ):
                source_end += dt.timedelta(days=1)
            if _boundary_key(occurrence.end, zone) != _boundary_key(source_end, zone):
                raise BlockedError("modified occurrence end changed during rendering")

        if not source.is_all_day:
            actual_zone = MasterZone(tzinfo=dt.UTC, tzid=None, is_date=False)
        else:
            actual_zone = zone
        override = Event()
        override.add("RECURRENCE-ID", zone.localize(occurrence.original_start))
        start, end = _structured_span(source, actual_zone)
        override.add("DTSTART", start)
        override.add("DTEND", end)
        zone.stamp(override, "RECURRENCE-ID")
        actual_zone.stamp(override, "DTSTART", "DTEND")
        _set_exception_text(override, "SUMMARY", source.subject)
        _set_exception_text(override, "DESCRIPTION", source.body_text)
        _set_exception_text(override, "LOCATION", source.location)
        _set_categories(override, source.categories, emit_empty=True)
        self._apply_status_fields(override, source)
        _ensure_stamp(override, source)
        return override

    @staticmethod
    def _normalize_recurrence_points(component: Event, zone: MasterZone) -> None:
        """Use the selected IANA recurrence zone instead of MIME TZID aliases."""
        for name in ("RDATE", "EXDATE"):
            values: list[dt.datetime | dt.date] = []
            periods: list[tuple[dt.datetime, dt.datetime | dt.timedelta]] = []
            for entry in _property_entries(component.get(name)):
                points = getattr(entry, "dts", None)
                if not points:
                    continue
                for point in points:
                    value = getattr(point, "dt", None)
                    if isinstance(value, tuple):
                        if name != "RDATE" or zone.is_date or len(value) != 2:
                            raise BlockedError(f"Exchange MIME {name} has an invalid period")
                        start, end = value
                        if not isinstance(start, dt.datetime) or start.tzinfo is None:
                            raise BlockedError("Exchange MIME RDATE period is floating")
                        localized_start = zone.localize(start)
                        if not isinstance(localized_start, dt.datetime):
                            raise BlockedError("Exchange MIME RDATE has an invalid period")
                        if isinstance(end, dt.datetime):
                            if end.tzinfo is None:
                                raise BlockedError("Exchange MIME RDATE period is floating")
                            localized_end = zone.localize(end)
                            if not isinstance(localized_end, dt.datetime):
                                raise BlockedError("Exchange MIME RDATE has an invalid period")
                            periods.append((localized_start, localized_end))
                        elif isinstance(end, dt.timedelta):
                            periods.append((localized_start, end))
                        else:
                            raise BlockedError("Exchange MIME RDATE has an invalid period")
                    elif isinstance(value, dt.datetime):
                        if value.tzinfo is None:
                            raise BlockedError(f"Exchange MIME {name} is floating")
                        values.append(zone.localize(value))
                    elif isinstance(value, dt.date):
                        values.append(value)
            component.pop(name, None)
            if values:
                component.add(name, values)
                zone.stamp(component, name)
            if periods:
                parameters = {"VALUE": "PERIOD"}
                if zone.tzid:
                    parameters["TZID"] = zone.tzid
                component.add("RDATE", periods, parameters=parameters)

    def _apply_identity(
        self,
        component: Event,
        event: LocalEvent,
        detail: SourceDetail,
        *,
        is_master: bool,
    ) -> None:
        _replace_native_text(component, "UID", event.uid)
        if not is_master:
            return
        _replace_text(component, MANAGED_PROPERTY, "TRUE")
        if detail.source_uid:
            _replace_text(component, SOURCE_UID_PROPERTY, detail.source_uid)
        if self._profile.emit_sogo_notification_marker:
            _replace_text(component, SOGO_NOTIFICATION_PROPERTY, "NO")

    def _serialize(self, calendar: Calendar) -> bytes:
        _validate_serializable_folds(calendar)
        try:
            ics = calendar.to_ical()
        except (ValueError, TypeError) as exc:
            raise BlockedError(
                f"could not serialize the rendered calendar: {exc}"
            ) from None
        try:
            reparsed = _parse_calendar_text(ics.decode("utf-8"))
        except (ValueError, TypeError, UnicodeDecodeError) as exc:
            raise BlockedError(f"rendered calendar does not parse back: {exc}") from None
        vevents = list(reparsed.walk("VEVENT"))
        if not vevents:
            raise BlockedError("rendered calendar contains no VEVENT after round-trip")
        _validate_rendered_tree(reparsed)
        if ics.replace(b"\r\n", b"").count(b"\r"):
            raise BlockedError("rendered calendar contains an unescaped carriage return")
        return ics


def _validate_rendered_tree(calendar: Calendar) -> None:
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
        name = str(getattr(component, "name", "")).upper()
        allowed = allowed_by_component.get(name)
        if allowed is None:
            raise BlockedError(f"rendered calendar leaked component {name}")
        for property_name in component:
            upper = str(property_name).upper()
            if upper not in allowed:
                raise BlockedError(f"rendered {name} leaked property {upper}")
            if upper in _FORBIDDEN_PROPERTIES or upper.startswith("SCHEDULE-"):
                raise BlockedError(f"rendered calendar leaked {upper}")

    direct_names = [
        str(getattr(component, "name", "")).upper()
        for component in calendar.subcomponents
    ]
    if any(name not in ("VEVENT", "VTIMEZONE") for name in direct_names):
        raise BlockedError("rendered VCALENDAR has an invalid direct subcomponent")
    events = list(calendar.walk("VEVENT"))
    if len(events) != direct_names.count("VEVENT"):
        raise BlockedError("rendered calendar nests a VEVENT")
    masters = [event for event in events if event.get("RECURRENCE-ID") is None]
    if len(masters) != 1:
        raise BlockedError("rendered calendar does not contain exactly one master")
    overrides = [event for event in events if event is not masters[0]]
    master = masters[0]
    marker = master.get(MANAGED_PROPERTY)
    if marker is None or isinstance(marker, list) or str(marker).upper() != "TRUE":
        raise BlockedError("rendered master lacks its management marker")
    if any(override.get(MANAGED_PROPERTY) is not None for override in overrides):
        raise BlockedError("rendered override leaked the management marker")
    _validate_temporal_consistency(masters[0], overrides)
    rule = _singleton(masters[0], "RRULE", required=False)
    if rule is not None:
        _validate_rrule_value(rule, masters[0].get("DTSTART"))

    used = _collect_tzids(events)
    defined: set[str] = set()
    for timezone in calendar.walk("VTIMEZONE"):
        tzid = str(_singleton(timezone, "TZID", required=True))
        if tzid in defined:
            raise BlockedError(f"rendered calendar repeats VTIMEZONE {tzid!r}")
        defined.add(tzid)
    if used != defined:
        raise BlockedError(
            "rendered calendar timezone references and definitions disagree"
        )
