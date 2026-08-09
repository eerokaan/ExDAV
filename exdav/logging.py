"""Operational logging that never records calendar or credential payloads."""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import sys
from typing import Any
from urllib.parse import quote

from .state import StateStore, to_iso

LOGGER_NAME = "exdav"
_REDACTED = "[redacted]"

_TERMINAL_ESCAPE = re.compile(
    r"(?:\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_])"
)
_TERMINAL_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]")
_PAYLOAD_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?is)BEGIN:VCALENDAR.*?END:VCALENDAR"), "[calendar]"),
    (
        re.compile(
            r"(?im)^(SUMMARY|DESCRIPTION|LOCATION|ATTENDEE|ORGANIZER|CATEGORIES|"
            r"UID|DTSTART|DTEND|RRULE|RDATE|EXDATE|X-EXDAV-SOURCE-UID)(?:;[^:]*)?:.*$"
        ),
        r"\1:[redacted]",
    ),
    (
        re.compile(
            r"(?is)<(?:\w+:)?(Subject|Body|MimeContent|Location|EmailAddress|Mailbox|"
            r"Organizer|Attendee|UID|ItemId|ChangeKey)>.*?</(?:\w+:)?\1>"
        ),
        "<ews-field>[redacted]</ews-field>",
    ),
    (
        re.compile(
            r"(?i)\b(authorization|cookie|password|passwd|secret|token|api[_-]?key)"
            r"\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|\S+)"
        ),
        r"\1=" + _REDACTED,
    ),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)[^/\s:@]+(?::[^/\s@]*)?@"), r"\1[redacted]@"),
    (re.compile(r"(?i)\b(https://[^/\s?#]+)/(?:[^\s?#]*)"), r"\1/[href-redacted]"),
    (
        re.compile(
            r"(?i)\b[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@"
            r"(?!exdav(?:\b|$))[A-Z0-9](?:[A-Z0-9.-]*[A-Z0-9])?\b"
        ),
        _REDACTED,
    ),
)

_SAFE_CONTEXT_KEYS = frozenset(
    {
        "action",
        "attempts",
        "etag",
        "folder_id",
        "profile",
        "reason",
        "response_etag",
        "version",
    }
)


class Redactor:
    """Remove configured secrets and common payload shapes from terminal text."""

    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        self._secrets = {secret for secret in secrets if secret}
        self._identities: set[str] = set()

    def add_secret(self, secret: str | None) -> None:
        if secret:
            self._secrets.add(str(secret))

    def add_identity(self, identity: str | None) -> None:
        if not identity:
            return
        self._identities.update(
            {
                str(identity),
                quote(str(identity), safe=""),
                quote(str(identity), safe="@"),
            }
        )

    def scrub(self, value: Any) -> str:
        text = value if isinstance(value, str) else str(value)
        for secret in sorted(self._secrets | self._identities, key=len, reverse=True):
            text = text.replace(secret, _REDACTED)
        for pattern, replacement in _PAYLOAD_PATTERNS:
            text = pattern.sub(replacement, text)
        text = _TERMINAL_ESCAPE.sub("", text)
        return _TERMINAL_CONTROL.sub(" ", text)

    def scrub_context(self, context: Any) -> Any:
        if not isinstance(context, dict):
            return _REDACTED
        safe: dict[str, Any] = {}
        for key, value in context.items():
            name = str(key)
            if name not in _SAFE_CONTEXT_KEYS:
                continue
            if isinstance(value, (int, float, bool)) or value is None:
                safe[name] = value
            else:
                safe[name] = self.scrub(value)
        return safe


def _capitalize_message(message: str) -> str:
    return message[:1].upper() + message[1:]


def _formatted_message(record: logging.LogRecord) -> str:
    """Interpolate a source-controlled template before sanitizing its arguments."""
    if not isinstance(record.msg, str):
        return "Operational event"
    try:
        message = record.getMessage()
    except Exception:  # noqa: BLE001 - malformed logging must not break synchronization
        message = record.msg
    return _capitalize_message(message)


class SQLiteLogHandler(logging.Handler):
    def __init__(self, store: StateStore, redactor: Redactor, *, run_id: str | None = None) -> None:
        super().__init__()
        self._store = store
        self._redactor = redactor
        self._buffer: list[tuple[Any, ...]] = []
        self.run_id = run_id
        self.degraded = False

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._buffer.append(self._build_row(record))
            if not self._store.in_transaction:
                self.flush()
        except Exception:  # noqa: BLE001 - logging must not break synchronization
            self.degraded = True
            self._report("failed to persist an operational log")

    def _build_row(self, record: logging.LogRecord) -> tuple[Any, ...]:
        message = _formatted_message(record)
        if record.exc_info:
            exception_type = record.exc_info[0]
            message += f" [{getattr(exception_type, '__name__', 'Exception')}]"
        context = self._redactor.scrub_context(getattr(record, "context", {}))
        context_json = json.dumps(context, sort_keys=True) if context else None
        timestamp = dt.datetime.fromtimestamp(record.created, dt.UTC)
        return (
            to_iso(timestamp),
            record.levelname,
            record.name.removeprefix(LOGGER_NAME + ".") or LOGGER_NAME,
            getattr(record, "run_id", None) or self.run_id,
            getattr(record, "event_uuid", None),
            self._redactor.scrub(message),
            context_json,
        )

    def persist_warning(self, message: str) -> None:
        record = logging.LogRecord(
            f"{LOGGER_NAME}.config",
            logging.WARNING,
            "",
            0,
            self._redactor.scrub(message),
            (),
            None,
        )
        self.emit(record)

    def flush(self) -> None:
        if self.degraded or not self._buffer:
            self._buffer.clear()
            return
        rows, self._buffer = self._buffer, []
        try:
            with self._store.transaction():
                self._store.insert_logs(rows)
        except Exception:  # noqa: BLE001 - convergence does not depend on logs
            self.degraded = True
            self._report("log table is unavailable; logs for this run are lost")

    @staticmethod
    def _report(message: str) -> None:
        print(f"exdav: logging: {message}", file=sys.stderr)


class StderrFormatter(logging.Formatter):
    def __init__(self, redactor: Redactor) -> None:
        super().__init__()
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        message = _formatted_message(record)
        if record.exc_info:
            exception_type = record.exc_info[0]
            message += f" [{getattr(exception_type, '__name__', 'Exception')}]"
        return f"exdav: {record.levelname.upper()}: {self._redactor.scrub(message)}"


def bootstrap_stderr_logging(level: str = "INFO") -> tuple[logging.Logger, Redactor]:
    redactor = Redactor()
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    handler = logging.StreamHandler(stream=sys.stderr)
    handler.setLevel(getattr(logging, level, logging.INFO))
    handler.setFormatter(StderrFormatter(redactor))
    logger.addHandler(handler)
    return logger, redactor


def attach_database_logging(
    logger: logging.Logger,
    store: StateStore,
    redactor: Redactor,
    *,
    level: str,
    run_id: str | None = None,
) -> SQLiteLogHandler:
    handler = SQLiteLogHandler(store, redactor, run_id=run_id)
    handler.setLevel(getattr(logging, level, logging.INFO))
    logger.addHandler(handler)
    return handler


def set_stderr_level(logger: logging.Logger, level: str) -> None:
    for handler in logger.handlers:
        if isinstance(handler, logging.StreamHandler) and not isinstance(handler, SQLiteLogHandler):
            handler.setLevel(getattr(logging, level, logging.INFO))


def get_logger(component: str) -> logging.Logger:
    return logging.getLogger(f"{LOGGER_NAME}.{component}")


def apply_retention(store: StateStore, retention_days: int) -> int:
    if retention_days <= 0:
        return 0
    try:
        with store.transaction():
            return store.prune_logs(retention_days)
    except Exception as exc:  # noqa: BLE001 - retention is not convergence state
        print(f"exdav: logging: retention failed ({type(exc).__name__})", file=sys.stderr)
        return 0


def format_log_row(row: Any, redactor: Redactor) -> str:
    level = redactor.scrub(row["level"]).upper()
    message = _capitalize_message(redactor.scrub(row["message"] or ""))
    parts = [
        redactor.scrub(row["ts"] or ""),
        f"{level:<8}",
        f"{redactor.scrub(row['component'])}:",
        message,
    ]
    if row["run_id"]:
        parts.insert(2, f"[run:{redactor.scrub(str(row['run_id'])[:8])}]")
    if row["event_uuid"]:
        parts.insert(3, f"[event:{redactor.scrub(row['event_uuid'])}]")
    if row["context"]:
        parts.append(redactor.scrub(row["context"]))
    return " ".join(parts).replace("\r", " ").replace("\n", " ")


__all__ = [
    "LOGGER_NAME",
    "Redactor",
    "SQLiteLogHandler",
    "apply_retention",
    "attach_database_logging",
    "bootstrap_stderr_logging",
    "format_log_row",
    "get_logger",
    "set_stderr_level",
]
