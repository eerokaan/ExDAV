"""Immutable CalDAV collection inventory and resource observation."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from caldav.elements import cdav, dav
from icalendar import Calendar as ICalendar
from lxml import etree

from ..errors import CalDAVError, DiscoveryError, TransientError
from ..logging import get_logger
from ..models import RemoteResource
from ..ical import extract_management, semantic_digest
from .common import (
    InventoryResult,
    _EnumeratedHref,
    _EnumerationSnapshot,
    _InventoryBudget,
    _classify,
    _is_transient_http_status,
    _normalize_etag,
    _occupancy_resource,
    _raise_if_transient_status,
)
from .discovery import DiscoveryMixin
from .href import _href_path_problem, _is_direct_depth_one_member, canonical_href
from .xml import _multistatus_responses, _propstat_parts, _response_parts

log = get_logger("caldav")


class InventoryMixin(DiscoveryMixin):
    """Build one bounded, immutable view of the destination collection."""

    def inventory(self, *, max_resources: int | None = None) -> InventoryResult:
        """Read every child href and every manageable VEVENT body and ETag.

        Deliberately a non-expanded, unfiltered calendar-query: expanded
        occurrences, UID search, date search and sync tokens all answer a
        different question than "what does this collection currently contain",
        and only the latter is safe to reconcile against. ``max_resources`` is
        used only by bounded diagnostics; exceeding it reports an incomplete
        read while retaining href-only occupancy entries.
        """
        if max_resources is not None and max_resources < 1:
            raise ValueError("max_resources must be positive")

        # This is the one authoritative depth-one snapshot for the entire
        # inventory. REPORT and fallback GETs may only account for entries in
        # this immutable set; neither path is allowed to enumerate again.
        snapshot = self._enumerate_hrefs(max_resources=max_resources)
        enumerated = snapshot.entries
        if snapshot.exceeded:
            return InventoryResult(
                resources=[_occupancy_resource(href) for href in sorted(enumerated)],
                complete=False,
                unreadable=["<diagnostic-resource-limit>"],
            )

        budget = _InventoryBudget(max_resources)

        try:
            resources, unreadable = self._inventory_via_query(enumerated)
        except TransientError:
            raise
        except CalDAVError as exc:
            log.warning(
                f"calendar-query inventory failed; falling back to enumeration: {exc}"
            )
            resources, unreadable = [], []
            try:
                resources, unreadable = self._inventory_via_propfind(enumerated, budget)
            except CalDAVError as fallback_exc:
                log.error(f"destination inventory incomplete: {fallback_exc}")
                resources = []
                unreadable = ["<inventory-read-failed>"]

        represented = {resource.href for resource in resources}
        for href, entry in enumerated.items():
            if not entry.manageable and href not in represented:
                resources.append(_occupancy_resource(href))
                represented.add(href)
            if entry.malformed_depth and href not in unreadable:
                unreadable.append(href)

        # A component-filtered REPORT cannot reveal VTODO, VJOURNAL, arbitrary
        # WebDAV files, nested collections, or a silently truncated VEVENT.
        # Every direct child must therefore be represented as occupancy for the
        # planner, regardless of server family.
        resources, unreadable = self._crosscheck_hrefs(
            resources,
            unreadable,
            enumerated=enumerated,
            budget=budget,
        )

        # Calendar parsing and the final cross-check can consume the last of the
        # shared budget without issuing another request.
        self._check_deadline()
        complete = not unreadable
        if unreadable:
            log.error(
                f"{len(unreadable)} destination resources could not be read; "
                "sweep deletes suppressed"
            )
        return InventoryResult(resources=resources, complete=complete, unreadable=unreadable)

    def _crosscheck_hrefs(
        self,
        resources: list[RemoteResource],
        unreadable: list[str],
        *,
        enumerated: dict[str, _EnumeratedHref],
        budget: _InventoryBudget,
    ) -> tuple[list[RemoteResource], list[str]]:
        """Confirm the calendar-query saw every resource in the collection.

        A depth-1 PROPFIND is not subject to SOGo's calendar start-time limit,
        so comparing href sets reveals the truncation that the query itself
        does not report. Anything the query missed is fetched individually;
        anything that cannot then be read makes the inventory incomplete.
        """
        # Only a planner-visible resource proves an href was accounted for.
        # An unreadable marker alone must not hide an enumerated child from the
        # occupancy cross-check.
        seen = {r.href for r in resources}
        missing = sorted(set(enumerated) - seen)
        if not missing:
            return resources, unreadable

        log.warning(
            f"{len(missing)} resources were absent from the calendar-query result; "
            "the server may be applying a DAV date limit"
        )
        for href in missing:
            self._check_deadline()
            entry = enumerated[href]
            if not entry.manageable:
                resources.append(_occupancy_resource(href))
                if entry.malformed_depth:
                    unreadable.append(href)
                continue
            if not budget.reserve_get():
                resources.append(_occupancy_resource(href))
                unreadable.append("<diagnostic-resource-limit>")
                continue
            self._check_deadline()
            try:
                resource, readable = self._read_inventory_href(href)
            except TransientError:
                raise
            except CalDAVError:
                resource, readable = _occupancy_resource(href), False
            if resource is not None:
                resources.append(resource)
            if not readable:
                unreadable.append(href)
        return resources, unreadable

    def _enumerate_hrefs(
        self, *, max_resources: int | None = None
    ) -> _EnumerationSnapshot:
        """Depth-1 occupancy with its resource type and manageability."""
        body = etree.tostring(
            (dav.Propfind() + (dav.Prop() + [dav.GetEtag(), dav.ResourceType()])).xmlelement(),
            encoding="utf-8",
            xml_declaration=True,
        ).decode("utf-8")
        try:
            response = self._propfind_raw(
                self._request_url(self.calendar_href), props=body, depth=1
            )
            self._remember_server(response)
            entries = _multistatus_responses(response, "depth-1 enumeration PROPFIND")
        except Exception as exc:  # noqa: BLE001
            raise _classify(exc, "depth-1 enumeration failed") from None

        collection = self.calendar_href.rstrip("/")
        hrefs: dict[str, _EnumeratedHref] = {}
        saw_collection = False
        if not entries:
            raise CalDAVError("depth-1 enumeration returned no DAV responses")
        for element in entries:
            self._check_deadline()
            raw_href, response_status, propstats = _response_parts(
                element, "depth-1 enumeration PROPFIND"
            )
            _raise_if_transient_status(
                response_status, "depth-1 enumeration PROPFIND", "DAV status"
            )
            try:
                self._verify_same_origin(raw_href)
            except DiscoveryError:
                raise CalDAVError("depth-1 enumeration returned a foreign-origin href") from None
            path_problem = _href_path_problem(urlparse(raw_href).path)
            if path_problem is not None:
                raise CalDAVError(
                    f"depth-1 enumeration returned an href that {path_problem}"
                )
            candidate = canonical_href(raw_href, base=self.calendar_href)
            if response_status == 404:
                if candidate.rstrip("/") == collection:
                    raise CalDAVError("depth-1 enumeration reported the collection missing")
                continue
            if response_status is not None and not 200 <= response_status < 300:
                raise CalDAVError(f"depth-1 enumeration returned DAV status {response_status}")

            successful: dict[str, list[Any]] = {}
            for propstat in propstats:
                status, properties = _propstat_parts(propstat, "depth-1 enumeration PROPFIND")
                _raise_if_transient_status(
                    status, "depth-1 enumeration PROPFIND", "DAV propstat"
                )
                if not 200 <= status < 300:
                    if status != 404:
                        raise CalDAVError(f"depth-1 enumeration returned DAV propstat {status}")
                    continue
                for prop in properties:
                    successful.setdefault(prop.tag, []).append(prop)

            resource_types = successful.get(dav.ResourceType.tag, [])
            if len(resource_types) != 1:
                raise CalDAVError("depth-1 enumeration omitted or duplicated DAV:resourcetype")
            if candidate.rstrip("/") == collection:
                if saw_collection:
                    raise CalDAVError("depth-1 enumeration duplicated the collection response")
                if not any(child.tag == dav.Collection.tag for child in resource_types[0]):
                    raise CalDAVError(
                        "depth-1 enumeration did not identify the requested href as a collection"
                    )
                saw_collection = True
                continue
            if not candidate.startswith(collection + "/"):
                raise CalDAVError("depth-1 enumeration returned an href outside the collection")
            type_names = frozenset(
                str(child.tag)
                for child in resource_types[0]
                if isinstance(child.tag, str)
            )
            is_collection = dav.Collection.tag in type_names
            direct = _is_direct_depth_one_member(candidate, collection)
            # A non-collection with a collection-style trailing slash cannot be
            # a manageable calendar object, even if it is lexically depth one.
            malformed_depth = not direct or (candidate.endswith("/") and not is_collection)
            manageable = direct and not type_names and not candidate.endswith("/")
            if candidate in hrefs:
                raise CalDAVError("depth-1 enumeration returned a duplicate href")
            if max_resources is not None and len(hrefs) >= max_resources:
                return _EnumerationSnapshot(entries=hrefs, exceeded=True)
            hrefs[candidate] = _EnumeratedHref(
                href=candidate,
                resource_types=type_names,
                manageable=manageable,
                malformed_depth=malformed_depth,
            )
        if not saw_collection:
            raise CalDAVError("depth-1 enumeration omitted the collection response")
        return _EnumerationSnapshot(entries=hrefs)

    def _inventory_via_query(
        self, enumerated: dict[str, _EnumeratedHref]
    ) -> tuple[list[RemoteResource], list[str]]:
        body = etree.tostring(
            (
                cdav.CalendarQuery()
                + [
                    dav.Prop() + [dav.GetEtag(), cdav.CalendarData()],
                    cdav.Filter() + (cdav.CompFilter("VCALENDAR") + cdav.CompFilter("VEVENT")),
                ]
            ).xmlelement(),
            encoding="utf-8",
            xml_declaration=True,
        )
        try:
            response = self.client.request(
                self._request_url(self.calendar_href),
                "REPORT",
                body.decode("utf-8"),
                {"Depth": "1"},
            )
            self._remember_server(response)
            entries = _multistatus_responses(response, "calendar-query REPORT")
        except Exception as exc:  # noqa: BLE001
            raise _classify(exc, "calendar-query REPORT failed") from None

        resources: list[RemoteResource] = []
        unreadable: list[str] = []
        seen: set[str] = set()
        collection = self.calendar_href.rstrip("/")
        for element in entries:
            self._check_deadline()
            raw_href, response_status, propstats = _response_parts(element, "calendar-query REPORT")
            _raise_if_transient_status(
                response_status, "calendar-query REPORT", "DAV status"
            )
            try:
                self._verify_same_origin(raw_href)
            except DiscoveryError:
                unreadable.append("<unsafe-href>")
                break
            if _href_path_problem(urlparse(raw_href).path) is not None:
                unreadable.append("<unsafe-href>")
                break
            candidate = canonical_href(raw_href, base=self.calendar_href)
            if candidate.rstrip("/") == collection:
                # A calendar-query must return object resources, never the
                # collection itself. Treat this as incomplete and never expose
                # the collection href to mutation planning.
                unreadable.append("<collection-self-href>")
                break
            if candidate not in enumerated:
                # The REPORT raced with or exceeded the immutable depth-one
                # snapshot. Do not spend work or grant manageability to it.
                unreadable.append("<report-href-outside-snapshot>")
                break
            href = candidate
            if href in seen:
                if response_status != 404 and not any(
                    resource.href == href for resource in resources
                ):
                    resources.append(_occupancy_resource(href))
                unreadable.append(href)
                break
            seen.add(href)
            if not enumerated[href].manageable:
                resources.append(_occupancy_resource(href))
                continue
            if response_status == 404:
                continue
            if response_status is not None and not 200 <= response_status < 300:
                resources.append(_occupancy_resource(href))
                unreadable.append(href)
                continue

            etags: list[str] = []
            calendar_data: list[str] = []
            for propstat in propstats:
                status, properties = _propstat_parts(propstat, "calendar-query REPORT")
                _raise_if_transient_status(
                    status, "calendar-query REPORT", "DAV propstat"
                )
                if not 200 <= status < 300:
                    continue
                for prop in properties:
                    if prop.tag == dav.GetEtag.tag and prop.text is not None:
                        etags.append(prop.text)
                    elif prop.tag == cdav.CalendarData.tag and prop.text is not None:
                        calendar_data.append(prop.text)
            if len(etags) != 1 or len(calendar_data) != 1:
                resources.append(_occupancy_resource(href))
                unreadable.append(href)
                continue
            data = calendar_data[0]
            if not data:
                resources.append(_occupancy_resource(href, etags[0]))
                unreadable.append(href)
                continue
            etag = _normalize_etag(etags[0])
            if not etag:
                # Without an ETag there is no precondition to send, so an
                # update or delete here would be unconditional and could clobber
                # a concurrent change. Treat the observation as incomplete.
                log.warning("destination resource returned without an ETag")
                resources.append(_occupancy_resource(href))
                unreadable.append(href)
                continue
            raw = data.encode("utf-8")
            kind = _calendar_resource_kind(raw)
            self._check_deadline()
            if kind is False:
                resources.append(_occupancy_resource(href, etag))
                continue
            if kind is not True:
                resources.append(_occupancy_resource(href, etag))
                unreadable.append(href)
                continue
            resource = self._build_resource(href, etag, raw)
            if resource is None:
                resources.append(_occupancy_resource(href, etag))
                unreadable.append(href)
                continue
            resources.append(resource)
        return resources, unreadable

    def _inventory_via_propfind(
        self,
        enumerated: dict[str, _EnumeratedHref],
        budget: _InventoryBudget,
    ) -> tuple[list[RemoteResource], list[str]]:
        """Depth-1 enumeration plus individual GETs."""
        resources: list[RemoteResource] = []
        unreadable: list[str] = []
        for href in sorted(enumerated):
            entry = enumerated[href]
            if not entry.manageable:
                resources.append(_occupancy_resource(href))
                if entry.malformed_depth:
                    unreadable.append(href)
                continue
            if not budget.reserve_get():
                resources.append(_occupancy_resource(href))
                unreadable.append("<diagnostic-resource-limit>")
                continue
            self._check_deadline()
            try:
                resource, readable = self._read_inventory_href(href)
            except TransientError:
                raise
            except CalDAVError:
                resource, readable = _occupancy_resource(href), False
            if resource is not None:
                resources.append(resource)
            if not readable:
                unreadable.append(href)
        return resources, unreadable

    def _read_inventory_href(self, href: str) -> tuple[RemoteResource | None, bool]:
        """Read one known child without granting identity to foreign content."""
        status, body, etag, content_type = self._get_details(href)
        if status == 404:
            return None, True

        occupancy = _occupancy_resource(href, etag)
        if status != 200 or body is None:
            return occupancy, False

        kind = _calendar_resource_kind(body)
        self._check_deadline()
        if kind is False:
            return occupancy, True
        if kind is not True:
            # An explicitly non-calendar WebDAV resource is fully accounted for
            # by its href. Calendar-typed or untyped malformed data might hide a
            # VEVENT/UID, so it keeps the semantic inventory incomplete.
            media_type = (content_type or "").split(";", 1)[0].strip().lower()
            return occupancy, bool(media_type and media_type != "text/calendar")
        if not _normalize_etag(etag):
            return occupancy, False

        resource = self._build_resource(href, etag, body)
        return (resource, True) if resource is not None else (occupancy, False)

    def _build_resource(
        self, href: str, etag: str | None, data: str | bytes
    ) -> RemoteResource | None:
        raw = data.encode("utf-8") if isinstance(data, str) else data
        if _calendar_resource_kind(raw) is not True:
            self._check_deadline()
            return None
        self._check_deadline()
        managed, uid = extract_management(raw)
        self._check_deadline()
        if uid is None:
            uid = _detached_vevent_uid(raw)
            self._check_deadline()
            if uid is None:
                # Unparseable body: treat as an incomplete observation rather
                # than concluding the resource is unowned.
                return None
            # A valid detached recurrence occupies its UID but has no master
            # from which ownership can be established. A missing digest marks
            # it as occupancy-only so it cannot be adopted or replaced.
            return RemoteResource(
                href=href,
                etag=_normalize_etag(etag),
                uid=uid,
                managed=False,
                event_uuid=None,
                digest=None,
            )
        try:
            digest = semantic_digest(raw)
        except Exception:  # noqa: BLE001
            self._check_deadline()
            return None
        self._check_deadline()
        return RemoteResource(
            href=href,
            etag=_normalize_etag(etag),
            uid=uid,
            managed=managed,
            event_uuid=None,
            digest=digest,
        )

    def get(self, href: str) -> tuple[int, bytes | None, str | None]:
        status, body, etag, _ = self._get_details(href)
        return status, body, etag

    def _get_details(self, href: str) -> tuple[int, bytes | None, str | None, str | None]:
        try:
            response = self.client.request(self._request_url(href), "GET")
        except Exception as exc:  # noqa: BLE001
            raise _classify(exc, "GET failed") from None
        if response.status == 404:
            return 404, None, None, None
        if _is_transient_http_status(response.status):
            raise TransientError(f"GET returned HTTP {response.status}")
        if 300 <= response.status < 400:
            raise CalDAVError(f"GET refused redirect HTTP {response.status}")
        if response.status != 200:
            return response.status, None, None, response.headers.get("Content-Type")
        # DAVResponse.raw decodes as UTF-8. Use the pinned byte buffer so an
        # invalid body reaches strict calendar parsing instead of being decoded
        # before ownership validation.
        raw = getattr(response, "_raw", None)
        if raw is None:
            raw = getattr(response, "raw", b"")
        body = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw or b"")
        self._check_deadline()
        return (
            200,
            body,
            _normalize_etag(response.headers.get("ETag")),
            response.headers.get("Content-Type"),
        )

    def observe(self, href: str) -> RemoteResource | None:
        """Re-read one resource. Returns None only when it is genuinely absent."""
        canonical, usable = self._safe_href(href)
        if not usable or canonical is None:
            raise CalDAVError("refusing to observe an unsafe resource href")
        status, body, etag = self.get(canonical)
        if status == 404:
            return None
        if body is None:
            raise CalDAVError(f"GET returned HTTP {status} with no body")
        if not _normalize_etag(etag):
            raise CalDAVError("GET returned a resource without an ETag")
        kind = _calendar_resource_kind(body)
        self._check_deadline()
        if kind is False:
            # A VTODO or VJOURNAL now occupies this href. It is not ours, and
            # it must not be overwritten or deleted.
            raise CalDAVError("the resource at this href is not a VEVENT")
        resource = self._build_resource(canonical, etag, body) if kind is True else None
        if resource is None:
            raise CalDAVError("resource body could not be parsed")
        self._check_deadline()
        return resource


def _calendar_resource_kind(ics: bytes) -> bool | None:
    """Classify a body as one VEVENT resource, non-VEVENT, or unsafe."""
    try:
        text = ics.decode("utf-8")
        calendar = ICalendar.from_ical(text)
    except (UnicodeDecodeError, ValueError, TypeError):
        return None
    if getattr(calendar, "name", "").upper() != "VCALENDAR":
        return None

    top_level = list(getattr(calendar, "subcomponents", []))
    events = [item for item in top_level if getattr(item, "name", "").upper() == "VEVENT"]
    if not events:
        return False
    if any(
        getattr(item, "name", "").upper() not in ("VEVENT", "VTIMEZONE")
        for item in top_level
    ):
        return None

    masters = []
    uids: set[str] = set()
    object_types = {"VEVENT", "VTODO", "VJOURNAL", "VFREEBUSY", "VAVAILABILITY", "VPOLL"}
    for event in events:
        uid = event.get("UID")
        recurrence_id = event.get("RECURRENCE-ID")
        dtstart = event.get("DTSTART")
        if (
            uid is None
            or isinstance(uid, list)
            or not str(uid)
            or isinstance(recurrence_id, list)
            or (recurrence_id is not None and not hasattr(recurrence_id, "dt"))
            or dtstart is None
            or isinstance(dtstart, list)
            or not hasattr(dtstart, "dt")
        ):
            return None
        uids.add(str(uid))
        if recurrence_id is None:
            masters.append(event)
        if any(
            getattr(child, "name", "").upper() in object_types
            for child in getattr(event, "subcomponents", [])
        ):
            return None
    if len(uids) != 1:
        return None
    if any(
        isinstance(event.get(name), list)
        for event in events
        for name in (
            "X-EXDAV-MANAGED",
        )
    ):
        return None
    if not masters:
        # RFC 4791 permits a resource containing only detached instances. It is
        # a valid VEVENT resource whose UID must remain visible to planning,
        # although the absence of a master prevents ownership from being used.
        return True
    if len(masters) != 1:
        return None
    return True


def _detached_vevent_uid(ics: bytes) -> str | None:
    """Return the UID of an already validated detached VEVENT resource."""
    try:
        calendar = ICalendar.from_ical(ics.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError):
        return None
    events = [
        item
        for item in getattr(calendar, "subcomponents", [])
        if getattr(item, "name", "").upper() == "VEVENT"
    ]
    if not events or any(event.get("RECURRENCE-ID") is None for event in events):
        return None
    uids = {str(event.get("UID")) for event in events}
    return next(iter(uids)) if len(uids) == 1 else None
