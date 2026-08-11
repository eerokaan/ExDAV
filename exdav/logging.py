"""Operational logging and console formatting."""

from __future__ import annotations

import datetime as dt
import json
import logging
import sys
from typing import Any

from .state import StateStore, to_iso

LOGGER_NAME = "exdav"


def _capitalize_message(message: str) -> str:
    return message[:1].upper() + message[1:]


def _formatted_message(record: logging.LogRecord) -> str:
    """Interpolate a logging message without suppressing its arguments."""
    try:
        message = record.getMessage()
    except Exception:  # noqa: BLE001 - malformed logging must not break synchronization
        message = str(record.msg)
    return _capitalize_message(str(message))


def _exception_suffix(record: logging.LogRecord) -> str:
    if not record.exc_info:
        return ""
    exception_type, exception, _ = record.exc_info
    name = getattr(exception_type, "__name__", "Exception")
    detail = str(exception)
    return f" [{name}: {detail}]" if detail else f" [{name}]"


class SQLiteLogHandler(logging.Handler):
    def __init__(self, store: StateStore, *, run_id: str | None = None) -> None:
        super().__init__()
        self._store = store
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
        message = _formatted_message(record) + _exception_suffix(record)
        context = getattr(record, "context", {})
        context_json = json.dumps(context, sort_keys=True, default=str) if context else None
        timestamp = dt.datetime.fromtimestamp(record.created, dt.UTC)
        return (
            to_iso(timestamp),
            record.levelname,
            record.name.removeprefix(LOGGER_NAME + ".") or LOGGER_NAME,
            getattr(record, "run_id", None) or self.run_id,
            getattr(record, "event_uuid", None),
            message,
            context_json,
        )

    def persist_warning(self, message: str) -> None:
        record = logging.LogRecord(
            f"{LOGGER_NAME}.config",
            logging.WARNING,
            "",
            0,
            message,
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
    def format(self, record: logging.LogRecord) -> str:
        message = _formatted_message(record) + _exception_suffix(record)
        return f"exdav: {record.levelname.upper()}: {message}"


def bootstrap_stderr_logging(level: str = "INFO") -> logging.Logger:
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    handler = logging.StreamHandler(stream=sys.stderr)
    handler.setLevel(getattr(logging, level, logging.INFO))
    handler.setFormatter(StderrFormatter())
    logger.addHandler(handler)
    return logger


def attach_database_logging(
    logger: logging.Logger,
    store: StateStore,
    *,
    level: str,
    run_id: str | None = None,
) -> SQLiteLogHandler:
    handler = SQLiteLogHandler(store, run_id=run_id)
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


def format_log_row(row: Any) -> str:
    level = str(row["level"]).upper()
    message = _capitalize_message(str(row["message"] or ""))
    parts = [
        str(row["ts"] or ""),
        f"{level:<8}",
        f"{row['component']}:",
        message,
    ]
    if row["run_id"]:
        parts.insert(2, f"[run:{str(row['run_id'])[:8]}]")
    if row["event_uuid"]:
        parts.insert(3, f"[event:{row['event_uuid']}]")
    if row["context"]:
        parts.append(str(row["context"]))
    return " ".join(parts).replace("\r", " ").replace("\n", " ")


__all__ = [
    "LOGGER_NAME",
    "SQLiteLogHandler",
    "apply_retention",
    "attach_database_logging",
    "bootstrap_stderr_logging",
    "format_log_row",
    "get_logger",
    "set_stderr_level",
]
