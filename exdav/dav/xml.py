"""Bounded XML parsing and strict DAV response helpers."""

from __future__ import annotations

import re
from typing import Any

from caldav.elements import dav
from lxml import etree

from ..errors import CalDAVError, ConfigError, TransientError
from .href import _href_text_problem


_HTTP_STATUS = re.compile(r"^HTTP/\S+\s+(\d{3})(?:\s|$)", re.IGNORECASE)
_FORBIDDEN_XML_DECLARATIONS = tuple(
    marker
    for declaration in ("<!doctype", "<!entity")
    for marker in (
        declaration.encode("ascii"),
        declaration.encode("utf-16-le"),
        declaration.encode("utf-16-be"),
        declaration.encode("utf-32-le"),
        declaration.encode("utf-32-be"),
    )
)
_XML_DECLARATION_CARRY = max(map(len, _FORBIDDEN_XML_DECLARATIONS)) - 1


class _ResponseLimitError(CalDAVError):
    """A server response exceeded a fixed memory/complexity safety limit."""


class _BoundedXMLStream:
    """Incrementally build one XML tree under fixed shape limits."""

    def __init__(self, *, expect_xml: bool) -> None:
        self._expect_xml = expect_xml
        self._parser: Any | None = etree.XMLParser(
            remove_blank_text=True,
            resolve_entities=False,
            no_network=True,
            huge_tree=False,
        )
        self._declaration_tail = b""

    def feed(self, chunk: bytes) -> None:
        parser = self._parser
        if parser is None:
            return
        declaration_probe = (self._declaration_tail + chunk).lower()
        if any(marker in declaration_probe for marker in _FORBIDDEN_XML_DECLARATIONS):
            raise _ResponseLimitError("CalDAV XML DTD/entity declarations are forbidden")
        self._declaration_tail = declaration_probe[-_XML_DECLARATION_CARRY:]
        try:
            parser.feed(chunk)
        except (ValueError, TypeError, etree.XMLSyntaxError):
            if self._expect_xml:
                raise
            self._parser = None
            return

    def close(self) -> Any | None:
        parser = self._parser
        if parser is None:
            return None
        try:
            tree = parser.close()
        except (ValueError, TypeError, etree.XMLSyntaxError):
            if self._expect_xml:
                raise
            self._parser = None
            return None
        return tree


def _multistatus_responses(response: Any, context: str) -> list[Any]:
    """Return raw DAV response elements without normalizing hrefs."""
    status = getattr(response, "status", None)
    if status not in (200, 207):
        _raise_if_transient_status(status, context, "HTTP")
        if status in (401, 403):
            raise ConfigError(f"{context}: authorization refused")
        raise CalDAVError(f"{context} returned HTTP {status}")

    tree = getattr(response, "tree", None)
    if tree is None:
        raise CalDAVError(f"{context} returned HTTP {status} without XML")
    if tree.tag == "xml" and len(tree) == 1:
        tree = tree[0]
    if tree.tag != dav.MultiStatus.tag:
        raise CalDAVError(f"{context} returned XML without DAV:multistatus")

    return [child for child in tree if child.tag == dav.Response.tag]


def _xml_status(text: str | None, context: str) -> int:
    match = _HTTP_STATUS.match(text or "")
    if match is None:
        raise CalDAVError(f"{context} returned a malformed DAV status")
    return int(match.group(1))


def _response_parts(element: Any, context: str) -> tuple[str, int | None, list[Any]]:
    """Extract an untouched href, optional response status and propstats."""
    hrefs = element.findall(dav.Href.tag)
    statuses = element.findall(dav.Status.tag)
    propstats = element.findall(dav.PropStat.tag)
    if len(hrefs) != 1 or not hrefs[0].text:
        raise CalDAVError(f"{context} returned a response without exactly one href")
    href_problem = _href_text_problem(hrefs[0].text)
    if href_problem is not None:
        raise CalDAVError(f"{context} returned an href that {href_problem}")
    if len(statuses) > 1 or (statuses and propstats):
        raise CalDAVError(f"{context} returned an invalid response status layout")
    if not statuses and not propstats:
        raise CalDAVError(f"{context} returned a response without status information")
    status = _xml_status(statuses[0].text, context) if statuses else None
    return hrefs[0].text, status, propstats


def _propstat_parts(propstat: Any, context: str) -> tuple[int, list[Any]]:
    statuses = propstat.findall(dav.Status.tag)
    props = propstat.findall(dav.Prop.tag)
    if len(statuses) != 1 or len(props) != 1:
        raise CalDAVError(f"{context} returned a malformed DAV:propstat")
    return _xml_status(statuses[0].text, context), list(props[0])


def _dav_error_tags(response: Any) -> set[str]:
    """Return expanded element names from a structured DAV error body."""
    tree = getattr(response, "tree", None)
    if tree is None:
        raw = getattr(response, "_raw", None)
        if raw:
            try:
                tree = etree.fromstring(
                    raw.encode("utf-8") if isinstance(raw, str) else bytes(raw),
                    parser=etree.XMLParser(resolve_entities=False, no_network=True),
                )
            except (ValueError, TypeError, etree.XMLSyntaxError):
                return set()
    if tree is None:
        return set()
    return {str(element.tag) for element in tree.iter() if isinstance(element.tag, str)}


def _raise_if_transient_status(status: int | None, context: str, kind: str) -> None:
    if status is not None and (status in {408, 423, 429} or 500 <= status < 600):
        raise TransientError(f"{context} returned {kind} {status}")
