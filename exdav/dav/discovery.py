"""CalDAV principal, calendar, and capability discovery."""

from __future__ import annotations

import re
from typing import Any

from caldav.collection import Calendar, CalendarSet
from caldav.elements import cdav, dav
from lxml import etree

from ..errors import CalDAVError, DiscoveryError
from ..logging import get_logger
from .common import AdapterBase, _classify, _raise_if_transient_status
from .href import canonical_href
from .xml import _multistatus_responses, _propstat_parts, _response_parts

log = get_logger("caldav")

_DAV_NS = "DAV:"
_CURRENT_USER_PRIVILEGE_SET = f"{{{_DAV_NS}}}current-user-privilege-set"


class DiscoveryMixin(AdapterBase):
    """Resolve and validate the configured calendar collection."""

    def discover(self) -> str:
        """Resolve exactly one calendar by display name and return its href.

        Ambiguity is fatal. Picking one of two calendars that share a display
        name would eventually delete events from whichever one was not meant.
        """
        try:
            root_href = canonical_href(self._config.url)
            principal_response = self._propfind_raw(
                self._request_url(root_href),
                props=self._propfind_body([dav.CurrentUserPrincipal()]),
                depth=0,
            )
            self._remember_server(principal_response)
            principal_hrefs = self._href_property_values(
                principal_response,
                request_href=root_href,
                property_tag=dav.CurrentUserPrincipal.tag,
                context="current-user-principal PROPFIND",
            )
            if len(principal_hrefs) != 1:
                raise DiscoveryError(
                    "CalDAV discovery did not return exactly one current-user-principal"
                )
            principal_href = self._discovery_href(principal_hrefs[0], base=root_href)

            home_response = self._propfind_raw(
                self._request_url(principal_href),
                props=self._propfind_body([cdav.CalendarHomeSet()]),
                depth=0,
            )
            self._remember_server(home_response)
            home_hrefs = self._href_property_values(
                home_response,
                request_href=principal_href,
                property_tag=cdav.CalendarHomeSet.tag,
                context="calendar-home-set PROPFIND",
            )
            if not home_hrefs:
                raise DiscoveryError("CalDAV discovery returned no calendar-home-set")

            calendars: list[Calendar] = []
            for raw_home_href in home_hrefs:
                self._check_deadline()
                home_href = self._discovery_href(raw_home_href, base=principal_href)
                home = CalendarSet(client=self.client, url=self._request_url(home_href))
                # Enumerate this already fetched and validated home directly.
                # principal.calendars() would fetch calendar-home-set again,
                # allowing its target to change between validation and contact.
                calendars.extend(self._enumerate_calendars(home, home_href))
        except DiscoveryError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _classify(exc, "CalDAV discovery failed") from None

        wanted = self._config.calendar
        matches: list[Calendar] = []
        names: list[str] = []
        for calendar in calendars:
            self._check_deadline()
            # Enumeration already fetched displayname. Reading the cache
            # directly guarantees selection cannot trigger another PROPFIND.
            name = calendar.props.get(dav.DisplayName.tag)
            if name:
                names.append(str(name))
            if name is not None and str(name) == wanted:
                matches.append(calendar)

        if not matches:
            raise DiscoveryError(
                f"no calendar named {wanted!r} was found; available: "
                + (", ".join(sorted(names)) if names else "(none)")
            )
        if len(matches) > 1:
            raise DiscoveryError(
                f"{len(matches)} calendars are named {wanted!r}; rename them so exactly one matches"
            )

        calendar = matches[0]
        self._verify_same_origin(str(calendar.url))
        href = canonical_href(str(calendar.url))
        self._calendar = calendar
        self._calendar_href = href
        self._check_profile_hint(href)
        self._check_deadline()
        log.info("bound to CalDAV calendar", extra={"context": {"profile": self._profile.name}})
        return href

    @staticmethod
    def _propfind_body(properties: list[Any]) -> str:
        root = etree.Element(dav.Propfind.tag)
        prop = etree.SubElement(root, dav.Prop.tag)
        for value in properties:
            prop.append(value.xmlelement() if hasattr(value, "xmlelement") else value)
        return etree.tostring(root, encoding="utf-8", xml_declaration=True).decode("utf-8")

    def _propfind_raw(self, url: str, *, props: Any, depth: int) -> Any:
        """Issue PROPFIND without caldav's eager multistatus normalization."""
        body = (
            self.client._build_propfind_body(props).decode("utf-8")
            if isinstance(props, list)
            else props
        )
        return self.client.request(url, "PROPFIND", body, {"Depth": str(depth)})

    def _remember_server(self, response: Any) -> None:
        header = getattr(response, "headers", {}).get("Server")
        if not header:
            return
        family = str(header).lower()
        if "sogo" in family and self._profile.name == "nextcloud":
            raise DiscoveryError(
                "the server identifies as SOGo but the nextcloud profile is selected"
            )
        if "nextcloud" in family and self._profile.name in ("sogo", "mailcow"):
            raise DiscoveryError(
                "the server identifies as Nextcloud but a SOGo protocol profile is selected"
            )

    def _href_property_values(
        self,
        response: Any,
        *,
        request_href: str,
        property_tag: str,
        context: str,
    ) -> list[str]:
        """Read href children from one depth-zero property response."""
        parsed: list[tuple[str, int | None, list[Any]]] = []
        for element in _multistatus_responses(response, context):
            self._check_deadline()
            raw_href, status, propstats = _response_parts(element, context)
            _raise_if_transient_status(status, context, "DAV status")
            response_href = self._discovery_href(raw_href, base=request_href)
            parsed.append((response_href, status, propstats))

        exact = [item for item in parsed if item[0].rstrip("/") == request_href.rstrip("/")]
        if not exact and len(parsed) == 1:
            # RFC 4918 permits a depth-zero response href to differ from the
            # request URI. It is still origin/profile validated above.
            exact = parsed
        if len(exact) != 1:
            raise DiscoveryError(f"{context} did not identify the requested resource")

        _, response_status, propstats = exact[0]
        if response_status is not None:
            _raise_if_transient_status(response_status, context, "DAV status")
            if response_status == 404:
                raise DiscoveryError(f"{context} reported the requested resource missing")
            if response_status < 200 or response_status >= 300:
                raise DiscoveryError(f"{context} returned DAV status {response_status}")

        found: list[Any] = []
        failed_status: int | None = None
        for propstat in propstats:
            status, properties = _propstat_parts(propstat, context)
            _raise_if_transient_status(status, context, "DAV propstat")
            for prop in properties:
                if prop.tag != property_tag:
                    continue
                if 200 <= status < 300:
                    found.append(prop)
                elif status != 404:
                    failed_status = status
        if failed_status is not None:
            _raise_if_transient_status(failed_status, context, "DAV propstat")
            raise DiscoveryError(
                f"{context} could not read the requested property (DAV status {failed_status})"
            )
        if len(found) != 1:
            raise DiscoveryError(f"{context} did not return exactly one requested property")

        hrefs = [child.text for child in found[0] if child.tag == dav.Href.tag and child.text]
        if len(hrefs) != len(found[0]):
            raise DiscoveryError(f"{context} returned a malformed href property")
        return hrefs

    def _enumerate_calendars(self, home: CalendarSet, home_href: str) -> list[Calendar]:
        context = "calendar-home enumeration PROPFIND"
        response = self._propfind_raw(
            self._request_url(home_href), props=self.client.CALENDAR_LIST_PROPS, depth=1
        )
        self._remember_server(response)
        calendars: list[Calendar] = []
        seen: set[str] = set()
        home_collection = home_href.rstrip("/")

        for element in _multistatus_responses(response, context):
            self._check_deadline()
            raw_href, response_status, propstats = _response_parts(element, context)
            _raise_if_transient_status(response_status, context, "DAV status")
            href = self._discovery_href(raw_href, base=home_href)
            if href in seen:
                raise DiscoveryError("calendar-home enumeration returned a duplicate href")
            seen.add(href)
            if href.rstrip("/") != home_collection and not href.startswith(home_collection + "/"):
                raise DiscoveryError(
                    "calendar-home enumeration returned an href outside the validated home"
                )
            if response_status == 404:
                continue
            if response_status is not None and not 200 <= response_status < 300:
                _raise_if_transient_status(response_status, context, "DAV status")
                raise DiscoveryError(
                    f"calendar-home enumeration returned DAV status {response_status}"
                )

            successful: dict[str, list[Any]] = {}
            failures: dict[str, int] = {}
            for propstat in propstats:
                status, properties = _propstat_parts(propstat, context)
                _raise_if_transient_status(status, context, "DAV propstat")
                for prop in properties:
                    if 200 <= status < 300:
                        successful.setdefault(prop.tag, []).append(prop)
                    elif status != 404:
                        failures[prop.tag] = status

            for required in (dav.ResourceType.tag, dav.DisplayName.tag):
                if required in failures:
                    failure = failures[required]
                    _raise_if_transient_status(failure, context, "DAV propstat")
                    raise DiscoveryError(
                        "calendar-home enumeration could not read required collection properties "
                        f"(DAV status {failure})"
                    )
            resource_types = successful.get(dav.ResourceType.tag, [])
            if len(resource_types) != 1:
                raise DiscoveryError(
                    "calendar-home enumeration omitted or duplicated DAV:resourcetype"
                )
            if not any(child.tag == cdav.Calendar.tag for child in resource_types[0]):
                continue

            display_names = successful.get(dav.DisplayName.tag, [])
            if len(display_names) != 1 or display_names[0].text is None:
                raise DiscoveryError(
                    "a calendar collection omitted or duplicated its DAV:displayname"
                )
            if href.rstrip("/") == home_collection:
                continue
            cal_id = href.rstrip("/").rsplit("/", 1)[-1]
            calendars.append(
                Calendar(
                    client=self.client,
                    url=self._request_url(href),
                    name=display_names[0].text,
                    id=cal_id,
                    parent=home,
                )
            )
        return calendars

    def check_supports_vevent(self) -> bool:
        """Check VEVENT support and advertised mutation privileges."""
        if self._calendar is None:
            return False
        privilege = etree.Element(_CURRENT_USER_PRIVILEGE_SET)
        try:
            response = self._propfind_raw(
                self._request_url(self.calendar_href),
                props=self._propfind_body([cdav.SupportedCalendarComponentSet(), privilege]),
                depth=0,
            )
            self._remember_server(response)
            elements = _multistatus_responses(response, "calendar capability PROPFIND")
            matches: list[tuple[int | None, list[Any]]] = []
            for element in elements:
                self._check_deadline()
                raw_href, status, propstats = _response_parts(
                    element, "calendar capability PROPFIND"
                )
                _raise_if_transient_status(
                    status, "calendar capability PROPFIND", "DAV status"
                )
                href = self._discovery_href(raw_href, base=self.calendar_href)
                if href.rstrip("/") == self.calendar_href.rstrip("/"):
                    matches.append((status, propstats))
            if len(matches) != 1:
                raise CalDAVError("calendar capability PROPFIND did not identify the collection")

            response_status, propstats = matches[0]
            if response_status is not None and not 200 <= response_status < 300:
                _raise_if_transient_status(
                    response_status, "calendar capability PROPFIND", "DAV status"
                )
                raise CalDAVError(
                    f"calendar capability PROPFIND returned DAV status {response_status}"
                )
            successful: dict[str, list[Any]] = {}
            failures: dict[str, int] = {}
            component_set_failures: list[int] = []
            for propstat in propstats:
                status, properties = _propstat_parts(propstat, "calendar capability PROPFIND")
                _raise_if_transient_status(
                    status, "calendar capability PROPFIND", "DAV propstat"
                )
                for prop in properties:
                    if 200 <= status < 300:
                        successful.setdefault(prop.tag, []).append(prop)
                    else:
                        failures[prop.tag] = status
                        if prop.tag == cdav.SupportedCalendarComponentSet.tag:
                            component_set_failures.append(status)
        except (DiscoveryError, CalDAVError):
            raise
        except Exception as exc:  # noqa: BLE001
            raise _classify(exc, "calendar capability PROPFIND failed") from None

        component_sets = successful.get(cdav.SupportedCalendarComponentSet.tag, [])
        if len(component_sets) + len(component_set_failures) > 1:
            raise CalDAVError("the target returned duplicate supported component set values")
        if not component_sets:
            status = component_set_failures[0] if component_set_failures else None
            # RFC 4791 makes this property optional. An omitted value or a 404
            # property status therefore means that every component is accepted.
            if status in (None, 404):
                components = {"VEVENT"}
            else:
                _raise_if_transient_status(
                    status, "calendar capability PROPFIND", "DAV propstat"
                )
                raise CalDAVError(
                    "the target could not provide its supported component set "
                    f"(DAV status {status})"
                )
        else:
            component_set = component_sets[0]
            if component_set.text and component_set.text.strip():
                raise CalDAVError("the target returned a malformed supported component set")
            components = set()
            for child in component_set:
                name = child.get("name")
                if (
                    child.tag != cdav.Comp.tag
                    or len(child)
                    or (child.text and child.text.strip())
                    or name is None
                    or re.fullmatch(r"[A-Za-z0-9-]+", name) is None
                ):
                    raise CalDAVError(
                        "the target returned a malformed supported component set"
                    )
                normalized = name.upper()
                if normalized in components:
                    raise CalDAVError(
                        "the target returned duplicate supported component values"
                    )
                components.add(normalized)
            if not components:
                raise CalDAVError("the target returned an empty supported component set")
        if "VEVENT" not in components:
            self._check_deadline()
            return False

        privilege_sets = successful.get(_CURRENT_USER_PRIVILEGE_SET, [])
        if len(privilege_sets) > 1:
            raise CalDAVError("the target returned duplicate current-user-privilege-set values")
        if privilege_sets:
            granted: set[str] = set()
            for grant in privilege_sets[0]:
                if grant.tag != f"{{{_DAV_NS}}}privilege" or len(grant) != 1:
                    raise CalDAVError("the target returned malformed current-user privileges")
                granted.add(grant[0].tag)
            all_privilege = f"{{{_DAV_NS}}}all" in granted
            aggregate_write = f"{{{_DAV_NS}}}write" in granted
            required = {
                f"{{{_DAV_NS}}}bind",
                f"{{{_DAV_NS}}}write-content",
                f"{{{_DAV_NS}}}unbind",
            }
            if not all_privilege and not aggregate_write and not required <= granted:
                raise DiscoveryError(
                    "the current user lacks bind, write-content or unbind privilege "
                    "on the calendar"
                )
        elif failures.get(_CURRENT_USER_PRIVILEGE_SET) not in (None, 404):
            status = failures[_CURRENT_USER_PRIVILEGE_SET]
            _raise_if_transient_status(
                status, "calendar capability PROPFIND", "DAV propstat"
            )
            raise CalDAVError(
                "could not read current-user privileges "
                f"(DAV status {status})"
            )
        self._check_deadline()
        return True
