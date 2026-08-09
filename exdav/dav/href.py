"""CalDAV href normalization and confinement primitives."""

from __future__ import annotations

from urllib.parse import urlparse

from ..config import MAX_CALDAV_HREF_BYTES, canonical_host
from ..errors import CalDAVError

_MAX_HREF_DECODE_PASSES = 4
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_URI_UNRESERVED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
)
_URI_PCHAR = _URI_UNRESERVED | frozenset("!$&'()*+,;=:@")


def _href_text_problem(value: str) -> str | None:
    """Bound encoded href size before any parser or normalization work."""
    if len(value) > MAX_CALDAV_HREF_BYTES:
        return "exceeds the encoded-length limit"
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        return "contains invalid Unicode"
    if len(encoded) > MAX_CALDAV_HREF_BYTES:
        return "exceeds the encoded-length limit"
    return None


def _has_dot_segment(path: str) -> bool:
    return any(segment in (".", "..") for segment in path.split("/"))


def _decode_href_path_once(
    path: str, *, allow_literal_percent: bool = False
) -> tuple[str, str | None, bool]:
    """Decode one percent layer in linear time and identify separators."""
    decoded: list[str] = []
    changed = False
    index = 0
    while index < len(path):
        if path[index] != "%":
            decoded.append(path[index])
            index += 1
            continue
        if (
            index + 2 >= len(path)
            or path[index + 1] not in _HEX_DIGITS
            or path[index + 2] not in _HEX_DIGITS
        ):
            if allow_literal_percent:
                decoded.append("%")
                index += 1
                continue
            return path, "contains malformed percent-encoding", False
        octet = int(path[index + 1 : index + 3], 16)
        if octet in (0x2F, 0x5C):
            return path, "contains an encoded path separator", False
        decoded.append(chr(octet))
        changed = True
        index += 3
    return "".join(decoded), None, changed


def _href_path_problem(path: str) -> str | None:
    """Validate traversal and nested escaping in a fixed number of scans."""
    problem = _href_text_problem(path)
    if problem is not None:
        return problem
    if "\\" in path:
        return "contains a backslash path separator"

    candidate = path
    for decode_pass in range(_MAX_HREF_DECODE_PASSES):
        if _has_dot_segment(candidate):
            return "contains path traversal"
        candidate, problem, changed = _decode_href_path_once(
            candidate,
            allow_literal_percent=decode_pass > 0,
        )
        if problem is not None:
            return problem
        if not changed:
            return None

    if _has_dot_segment(candidate):
        return "contains path traversal"
    index = 0
    while index < len(candidate):
        if (
            candidate[index] == "%"
            and index + 2 < len(candidate)
            and candidate[index + 1] in _HEX_DIGITS
            and candidate[index + 2] in _HEX_DIGITS
        ):
            return "uses excessive nested percent-encoding"
        index += 1
    return None


def _is_direct_depth_one_member(candidate: str, collection: str) -> bool:
    if not candidate.startswith(collection + "/"):
        return False
    relative = candidate[len(collection) + 1 :]
    if relative.endswith("/"):
        relative = relative[:-1]
    return bool(relative) and "/" not in relative


def _is_direct_child(candidate: str, collection: str) -> bool:
    if not candidate.startswith(collection + "/") or candidate.endswith("/"):
        return False
    relative = candidate[len(collection) + 1 :]
    return bool(relative) and "/" not in relative


def canonical_href(href: str, *, base: str | None = None) -> str:
    """Reduce an href to a normalized path without decoding opaque identity.

    ExDAV reads href text from raw response XML before python-caldav can unquote
    it, then normalizes once and stores this path-only form. Comparing
    inconsistently encoded hrefs is how a resource ends up duplicated.
    Only percent-encoded ASCII unreserved characters are decoded. Encoded
    reserved delimiters and non-UTF-8 octets remain encoded, so canonicalizing
    an href can never turn one opaque server path into another.
    """
    href_problem = _href_text_problem(href)
    if href_problem is not None:
        raise CalDAVError(f"CalDAV href {href_problem}")
    if base is not None:
        base_problem = _href_text_problem(base)
        if base_problem is not None:
            raise CalDAVError(f"CalDAV href base {base_problem}")

    parsed = urlparse(href)
    path = parsed.path if parsed.scheme or parsed.netloc else (parsed.path or href)

    if base is not None and not path.startswith("/"):
        # A relative href is relative to the collection it was returned from.
        base_parsed = urlparse(base)
        base_path = (
            base_parsed.path
            if base_parsed.scheme or base_parsed.netloc
            else (base_parsed.path or base)
        )
        path = base_path.rstrip("/") + "/" + path

    path_problem = _href_path_problem(path)
    if path_problem is not None:
        raise CalDAVError(f"CalDAV href {path_problem}")
    if not path.startswith("/"):
        path = "/" + path

    parts: list[str] = []
    for raw_segment in path.split("/"):
        normalized_segment: list[str] = []
        index = 0
        while index < len(raw_segment):
            char = raw_segment[index]
            if char == "%":
                octet = int(raw_segment[index + 1 : index + 3], 16)
                decoded = chr(octet)
                if decoded in _URI_UNRESERVED:
                    normalized_segment.append(decoded)
                else:
                    normalized_segment.append(f"%{octet:02X}")
                index += 3
                continue
            if char in _URI_PCHAR:
                normalized_segment.append(char)
            else:
                try:
                    encoded = char.encode("utf-8")
                except UnicodeEncodeError:
                    raise CalDAVError("CalDAV href contains an invalid Unicode path") from None
                normalized_segment.extend(f"%{octet:02X}" for octet in encoded)
            index += 1

        segment = "".join(normalized_segment)
        if segment == ".":
            continue
        if segment == "..":
            if len(parts) > 1 or (parts and parts[0] != ""):
                parts.pop()
            continue
        parts.append(segment)
    normalized = "/".join(parts)
    return normalized if normalized.startswith("/") else "/" + normalized


def origin_of(url: str) -> str:
    """The scheme, host and effective port of a URL."""
    parsed = urlparse(url)
    scheme = (parsed.scheme or "https").lower()
    if not parsed.hostname:
        raise ValueError("origin URL has no hostname")
    host = canonical_host(parsed.hostname)
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else 80
    display_host = f"[{host}]" if ":" in host else host
    return f"{scheme}://{display_host}:{port}"
