"""Local events and recurrence-occurrence aliases."""

from __future__ import annotations

from ..errors import StateError
from ..models import LocalEvent
from .core import StateCore
from .rows import _row_to_event


class EventsMixin(StateCore):
    def upsert_event(self, event: LocalEvent) -> None:
        if not event.ews_id:
            raise StateError("an event must have an Exchange ItemId")
        existing = self.conn.execute(
            "SELECT ews_id, replaces_event_uuid FROM events WHERE event_uuid = ?",
            (event.event_uuid,),
        ).fetchone()
        if existing is not None:
            if existing["ews_id"] != event.ews_id:
                raise StateError("an event's Exchange ItemId is immutable")
            stored_replacement = existing["replaces_event_uuid"]
            if stored_replacement is not None:
                if event.replaces_event_uuid not in (None, stored_replacement):
                    raise StateError("an event's replacement dependency is immutable")
                event.replaces_event_uuid = str(stored_replacement)
        self.conn.execute(
            "INSERT INTO events (event_uuid, ews_id, source_uid, changekey, event_type, "
            "tombstoned, render_status, render_error, published, canonical_href, "
            "replaces_event_uuid) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (event_uuid) DO UPDATE SET "
            "ews_id = excluded.ews_id, source_uid = excluded.source_uid, "
            "changekey = excluded.changekey, event_type = excluded.event_type, "
            "tombstoned = excluded.tombstoned, "
            "render_status = excluded.render_status, render_error = excluded.render_error, "
            "published = excluded.published, canonical_href = excluded.canonical_href, "
            "replaces_event_uuid = excluded.replaces_event_uuid",
            (
                event.event_uuid,
                event.ews_id,
                event.source_uid,
                event.changekey,
                str(event.event_type),
                int(event.tombstoned),
                str(event.render_status),
                event.render_error,
                int(event.published),
                event.canonical_href,
                event.replaces_event_uuid,
            ),
        )

    def record_replacement(self, replacement_event_uuid: str, replaced_event_uuid: str) -> None:
        """Persist one immutable delete-order dependency between distinct events."""
        if replacement_event_uuid == replaced_event_uuid:
            raise StateError("an event cannot replace itself")
        rows = self.conn.execute(
            "SELECT event_uuid, replaces_event_uuid FROM events WHERE event_uuid IN (?, ?)",
            (replacement_event_uuid, replaced_event_uuid),
        ).fetchall()
        by_uuid = {str(row["event_uuid"]): row for row in rows}
        if replacement_event_uuid not in by_uuid or replaced_event_uuid not in by_uuid:
            raise StateError("a replacement dependency requires two known events")
        current = by_uuid[replacement_event_uuid]["replaces_event_uuid"]
        if current is not None and current != replaced_event_uuid:
            raise StateError("an event's replacement dependency is immutable")
        if current is None:
            self.conn.execute(
                "UPDATE events SET replaces_event_uuid = ? WHERE event_uuid = ?",
                (replaced_event_uuid, replacement_event_uuid),
            )

    def get_event(self, event_uuid: str) -> LocalEvent | None:
        row = self.conn.execute(
            "SELECT * FROM events WHERE event_uuid = ?", (event_uuid,)
        ).fetchone()
        return None if row is None else _row_to_event(row)

    def get_event_by_ews_id(self, ews_id: str) -> LocalEvent | None:
        row = self.conn.execute("SELECT * FROM events WHERE ews_id = ?", (ews_id,)).fetchone()
        return None if row is None else _row_to_event(row)

    def all_events(self, *, include_tombstoned: bool = True) -> list[LocalEvent]:
        sql = "SELECT * FROM events"
        if not include_tombstoned:
            sql += " WHERE tombstoned = 0"
        return [_row_to_event(row) for row in self.conn.execute(sql).fetchall()]

    def set_canonical_href(self, event_uuid: str, href: str) -> None:
        """Assign an event target once; it is never adopted or rotated."""
        row = self.conn.execute(
            "SELECT canonical_href FROM events WHERE event_uuid = ?", (event_uuid,)
        ).fetchone()
        if row is None:
            raise StateError("cannot assign a target href to an unknown event")
        current = row["canonical_href"]
        if current is not None and current != href:
            raise StateError("an event's canonical href is immutable")
        self.conn.execute(
            "UPDATE events SET canonical_href = ? WHERE event_uuid = ?", (href, event_uuid)
        )
    def add_alias(self, ews_id: str, event_uuid: str) -> None:
        self.conn.execute(
            "INSERT INTO occurrence_aliases (ews_id, event_uuid) VALUES (?, ?) "
            "ON CONFLICT (ews_id) DO UPDATE SET event_uuid = excluded.event_uuid",
            (ews_id, event_uuid),
        )

    def resolve_alias(self, ews_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT event_uuid FROM occurrence_aliases WHERE ews_id = ?", (ews_id,)
        ).fetchone()
        return None if row is None else str(row["event_uuid"])
