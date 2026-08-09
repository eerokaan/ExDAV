"""SQLite row adapters and persisted date/time helpers."""

from __future__ import annotations

import datetime as dt
import sqlite3

from ..models import (
    DesiredResource,
    EventType,
    LocalEvent,
    Operation,
    OperationAction,
    OperationStatus,
    RemoteResource,
    RenderStatus,
)


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def to_iso(value: dt.datetime | dt.date | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.UTC)
        return value.astimezone(dt.UTC).isoformat()
    return value.isoformat()


def from_iso_datetime(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed


def _row_to_event(row: sqlite3.Row) -> LocalEvent:
    return LocalEvent(
        event_uuid=row["event_uuid"],
        ews_id=row["ews_id"],
        source_uid=row["source_uid"],
        changekey=row["changekey"],
        event_type=EventType(row["event_type"]),
        tombstoned=bool(row["tombstoned"]),
        render_status=RenderStatus(row["render_status"]),
        render_error=row["render_error"],
        published=bool(row["published"]),
        canonical_href=row["canonical_href"],
        replaces_event_uuid=row["replaces_event_uuid"],
    )


def _row_to_desired(row: sqlite3.Row) -> DesiredResource:
    return DesiredResource(
        event_uuid=row["event_uuid"],
        uid=row["uid"],
        href_basename=row["href_basename"],
        digest=row["digest"],
        ics=bytes(row["ics"]),
    )


def _row_to_operation(row: sqlite3.Row) -> Operation:
    return Operation(
        operation_uuid=row["operation_uuid"],
        event_uuid=row["event_uuid"],
        action=OperationAction(row["action"]),
        href=row["href"],
        expected_etag=row["expected_etag"],
        payload=None if row["payload"] is None else bytes(row["payload"]),
        digest=row["digest"],
        uid=row["uid"],
        attempts=int(row["attempts"]),
        last_error=row["last_error"],
        status=OperationStatus(row["status"]),
    )


def _row_to_remote(row: sqlite3.Row) -> RemoteResource:
    return RemoteResource(
        href=row["href"],
        etag=row["etag"],
        uid=row["uid"],
        managed=bool(row["managed"]),
        event_uuid=row["event_uuid"],
        digest=row["digest"],
    )
