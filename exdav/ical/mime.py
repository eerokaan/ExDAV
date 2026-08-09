"""Bounded MIME extraction and conservative iCalendar parsing."""

from __future__ import annotations

import re
from collections.abc import Sequence
from email import policy
from email.errors import MessageError
from email.message import Message
from email.parser import BytesParser

from icalendar import Calendar, Component
from icalendar.parser import Contentline

_BARE_CR = re.compile(r"\r(?!\n)")

# EWS MimeContent can include unrelated bodies and attachments. Keep ordinary
# meeting MIME comfortably below these ceilings while bounding parser work.
_MAX_MIME_BYTES = 32 * 1024 * 1024
_MAX_MIME_PART_BYTES = 24 * 1024 * 1024
_MAX_CALENDAR_PAYLOAD_BYTES = 8 * 1024 * 1024
_MAX_MIME_PARTS = 256
_MAX_MIME_DEPTH = 32


class _RelevantCalendarError(ValueError):
    """A tolerated parser error touched content the renderer must validate."""


def _extract_calendar_text(content: bytes) -> str:
    """Extract one decoded text/calendar body from EWS MimeContent."""
    if len(content) > _MAX_MIME_BYTES:
        raise ValueError("MIME message exceeds the byte limit")
    first_line = content.split(b"\n", 1)[0].removesuffix(b"\r")
    if first_line.upper() == b"BEGIN:VCALENDAR":
        if len(content) > _MAX_CALENDAR_PAYLOAD_BYTES:
            raise ValueError("text/calendar payload exceeds the byte limit")
        return content.decode("utf-8")

    try:
        message = BytesParser(policy=policy.strict).parsebytes(content)
        parts = list(_mime_body_parts(message))
        for part in parts:
            _validate_mime_part(part)
    except RecursionError:
        raise ValueError("MIME message exceeds the nesting-depth limit") from None
    except MessageError as exc:
        raise ValueError("MIME message is malformed") from exc

    candidates = [part for part in parts if part.get_content_type() == "text/calendar"]
    if len(candidates) != 1:
        raise ValueError(
            f"MIME message contains {len(candidates)} text/calendar payloads; "
            "expected exactly one"
        )

    candidate = candidates[0]
    transfer_encoding = candidate.get("Content-Transfer-Encoding")
    encoding = str(transfer_encoding).strip().lower() if transfer_encoding else "7bit"
    if encoding not in {"7bit", "8bit", "binary", "base64", "quoted-printable"}:
        raise ValueError(f"text/calendar payload uses unsupported transfer encoding {encoding!r}")
    try:
        payload = candidate.get_payload(decode=True)
    except MessageError as exc:
        raise ValueError("text/calendar payload has malformed transfer encoding") from exc
    if not isinstance(payload, bytes):
        raise TypeError("text/calendar MIME part has no decodable payload")
    if len(payload) > _MAX_CALENDAR_PAYLOAD_BYTES:
        raise ValueError("text/calendar payload exceeds the byte limit")
    if encoding == "7bit" and any(byte > 0x7F for byte in payload):
        raise ValueError("text/calendar payload violates its 7bit transfer encoding")

    charset = candidate.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset)
    except LookupError:
        raise ValueError(f"text/calendar payload declares unknown charset {charset!r}") from None
    except UnicodeDecodeError:
        raise ValueError(
            f"text/calendar payload is not valid in declared charset {charset!r}"
        ) from None


def _mime_body_parts(message: Message) -> Sequence[Message]:
    """Yield MIME body entities without entering encapsulated messages."""
    parts: list[Message] = []
    pending: list[tuple[Message, int]] = [(message, 0)]
    while pending:
        part, depth = pending.pop()
        if depth > _MAX_MIME_DEPTH:
            raise ValueError("MIME message exceeds the nesting-depth limit")
        parts.append(part)
        if len(parts) > _MAX_MIME_PARTS:
            raise ValueError("MIME message exceeds the body-part limit")
        if part.get_content_maintype() != "multipart":
            continue
        payload = part.get_payload()
        if not isinstance(payload, list):
            raise TypeError("multipart MIME entity has no parsed body parts")
        children: list[Message] = []
        for child in payload:
            if not isinstance(child, Message):
                raise TypeError("multipart MIME entity contains a non-message body part")
            children.append(child)
        pending.extend((child, depth + 1) for child in reversed(children))
    return parts


def _validate_mime_part(part: Message) -> None:
    if part.defects or any(getattr(value, "defects", ()) for _, value in part.items()):
        raise ValueError("MIME message contains a malformed body part or header")
    for name in (
        "Content-Type",
        "Content-Transfer-Encoding",
        "Content-Disposition",
        "MIME-Version",
    ):
        if len(part.get_all(name, ())) > 1:
            raise ValueError(f"MIME body part repeats {name}")

    transfer_encoding = part.get("Content-Transfer-Encoding")
    if part.get_content_maintype() == "multipart" and transfer_encoding:
        encoding = str(transfer_encoding).strip().lower()
        if encoding not in {"7bit", "8bit", "binary"}:
            raise ValueError("multipart MIME entity uses an invalid transfer encoding")

    if part.get_content_maintype() != "multipart":
        payload = part.get_payload()
        if isinstance(payload, bytes):
            payload_size = len(payload)
        elif isinstance(payload, str):
            payload_size = len(payload.encode("utf-8", errors="surrogateescape"))
        elif payload is None or isinstance(payload, list):
            payload_size = 0
        else:
            raise TypeError("MIME body part has an unsupported payload")
        if payload_size > _MAX_MIME_PART_BYTES:
            raise ValueError("MIME body part exceeds the byte limit")


def _parse_calendar_text(text: str, *, allow_discarded_errors: bool = False) -> Calendar:
    if _BARE_CR.search(text):
        raise ValueError("calendar contains a bare carriage return")
    _validate_component_nesting(text)
    parsed = Calendar.from_ical(text)
    if (
        not isinstance(parsed, Calendar)
        or str(getattr(parsed, "name", "")).upper() != "VCALENDAR"
    ):
        raise ValueError("calendar root is not VCALENDAR")
    for component in parsed.walk():
        errors = getattr(component, "errors", None)
        for error in errors or ():
            property_name = str(error[0]).upper() if error else ""
            if allow_discarded_errors and _parser_error_is_discarded(
                component, property_name
            ):
                continue
            error_type = _RelevantCalendarError if allow_discarded_errors else ValueError
            raise error_type(
                f"calendar contains a parser-tolerated error in "
                f"{property_name or 'a property'}"
            )
    return parsed


def _parser_error_is_discarded(component: Component, property_name: str) -> bool:
    component_name = str(getattr(component, "name", "")).upper()
    if component_name in {"VALARM", "VTODO", "VJOURNAL", "VFREEBUSY"}:
        return True
    if component_name == "VEVENT":
        protected = {
            "UID",
            "DTSTART",
            "RRULE",
            "RDATE",
            "EXDATE",
            "RECURRENCE-ID",
        }
        return property_name not in protected
    if component_name == "VCALENDAR":
        return property_name not in {"BEGIN", "END"}
    # Referenced timezone errors are checked once DTSTART/RDATE references are known.
    return component_name in {"VTIMEZONE", "STANDARD", "DAYLIGHT"}


def _validate_component_nesting(text: str) -> None:
    stack: list[str] = []
    roots = 0
    for line in _unfold_content_lines(text):
        try:
            name, params, value = Contentline(line).parts()
        except ValueError as exc:
            raise ValueError("calendar contains a malformed content line") from exc
        upper = name.upper()
        if upper == "BEGIN":
            if params:
                raise ValueError("BEGIN carries parameters")
            component_name = value.upper()
            if not stack:
                roots += 1
                if component_name != "VCALENDAR":
                    raise ValueError("calendar root is not VCALENDAR")
            stack.append(component_name)
        elif upper == "END":
            if params or not stack or stack[-1] != value.upper():
                raise ValueError("calendar component BEGIN/END nesting is malformed")
            stack.pop()
        elif not stack:
            raise ValueError("calendar property has no parent component")
    if stack or roots != 1:
        raise ValueError("calendar does not contain exactly one closed VCALENDAR")


def _unfold_content_lines(text: str) -> list[str]:
    lines: list[str] = []
    for physical in text.replace("\r\n", "\n").split("\n"):
        if physical.startswith((" ", "\t")):
            if not lines:
                raise ValueError("calendar starts with an orphan folded line")
            lines[-1] += physical[1:]
        elif physical:
            lines.append(physical)
    return lines
