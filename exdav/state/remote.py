"""Desired resources and observed CalDAV state."""

from __future__ import annotations

from collections.abc import Iterable

from ..models import DesiredResource, RemoteResource
from .core import StateCore
from .rows import _row_to_desired, _row_to_remote


class RemoteMixin(StateCore):
    def put_desired(self, resource: DesiredResource) -> None:
        self.conn.execute(
            "INSERT INTO desired_resources "
            "(event_uuid, uid, href_basename, digest, ics) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (event_uuid) DO UPDATE SET uid = excluded.uid, "
            "href_basename = excluded.href_basename, digest = excluded.digest, "
            "ics = excluded.ics",
            (
                resource.event_uuid,
                resource.uid,
                resource.href_basename,
                resource.digest,
                resource.ics,
            ),
        )

    def get_desired(self, event_uuid: str) -> DesiredResource | None:
        row = self.conn.execute(
            "SELECT * FROM desired_resources WHERE event_uuid = ?", (event_uuid,)
        ).fetchone()
        return None if row is None else _row_to_desired(row)

    def all_desired(self) -> dict[str, DesiredResource]:
        rows = self.conn.execute("SELECT * FROM desired_resources").fetchall()
        return {str(row["event_uuid"]): _row_to_desired(row) for row in rows}

    def delete_desired(self, event_uuid: str) -> None:
        self.conn.execute("DELETE FROM desired_resources WHERE event_uuid = ?", (event_uuid,))

    def replace_remote_inventory(
        self, resources: Iterable[RemoteResource], generation: int, *, complete: bool
    ) -> None:
        if complete:
            self.conn.execute("DELETE FROM remote_resources")
        for resource in resources:
            self.put_remote(resource, generation)

    def _known_event_uuid(self, resource: RemoteResource) -> str | None:
        if not resource.managed or not resource.uid:
            return None
        row = self.conn.execute(
            "SELECT event_uuid FROM events WHERE canonical_href = ? "
            "AND (? = event_uuid || '@exdav')",
            (resource.href, resource.uid),
        ).fetchone()
        return None if row is None else str(row["event_uuid"])

    def put_remote(self, resource: RemoteResource, generation: int | None = None) -> None:
        event_uuid = self._known_event_uuid(resource)
        self.conn.execute(
            "INSERT OR REPLACE INTO remote_resources "
            "(href, event_uuid, uid, etag, digest, managed, last_seen_generation) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                resource.href,
                event_uuid,
                resource.uid,
                resource.etag,
                resource.digest,
                int(resource.managed),
                generation,
            ),
        )

    def get_remote(self, href: str) -> RemoteResource | None:
        row = self.conn.execute(
            "SELECT * FROM remote_resources WHERE href = ?", (href,)
        ).fetchone()
        return None if row is None else _row_to_remote(row)

    def reconcile_publication(self) -> None:
        self.conn.execute("UPDATE events SET published = 0")
        self.conn.execute(
            "UPDATE events SET published = 1 WHERE EXISTS "
            "(SELECT 1 FROM remote_resources r WHERE r.event_uuid = events.event_uuid "
            "AND r.managed = 1 AND r.href = events.canonical_href "
            "AND r.uid = events.event_uuid || '@exdav')"
        )

    def reconcile_outbox_upserts_with_remote(self, generation: int | None) -> None:
        for operation in self._unfinished_operations():
            if not operation.is_upsert or not operation.event_uuid:
                continue
            event = self.get_event(operation.event_uuid)
            desired = self.get_desired(operation.event_uuid)
            sql = "SELECT * FROM remote_resources WHERE href = ?"
            params: tuple[object, ...] = (operation.href,)
            if generation is not None:
                sql += " AND last_seen_generation = ?"
                params = (operation.href, generation)
            row = self.conn.execute(sql, params).fetchone()
            remote = None if row is None else _row_to_remote(row)
            if (
                event is not None
                and desired is not None
                and remote is not None
                and remote.etag is not None
                and remote.managed
                and remote.event_uuid == event.event_uuid
                and remote.uid == desired.uid == operation.uid
                and remote.digest == desired.digest == operation.digest
                and desired.ics == operation.payload
            ):
                self._drop_operation(operation.operation_uuid)

    def reconcile_outbox_deletes_with_remote(self) -> None:
        for operation in self._unfinished_operations():
            if operation.is_upsert:
                continue
            event = self.get_event(operation.event_uuid)
            if event is not None and not event.tombstoned:
                self._drop_operation(operation.operation_uuid)
                continue
            remote = self.get_remote(operation.href)
            if (
                remote is None
                or not remote.managed
                or remote.event_uuid != operation.event_uuid
                or remote.uid != operation.uid
            ):
                self._drop_operation(operation.operation_uuid)
                self.delete_desired(operation.event_uuid)

    def reconcile_outbox_with_local(self) -> None:
        for operation in self._unfinished_operations():
            event = self.get_event(operation.event_uuid)
            if operation.is_upsert:
                desired = self.get_desired(operation.event_uuid)
                if (
                    event is None
                    or event.tombstoned
                    or desired is None
                    or desired.uid != operation.uid
                    or desired.digest != operation.digest
                    or desired.ics != operation.payload
                    or bool(event.canonical_href and operation.href != event.canonical_href)
                ):
                    self._drop_operation(operation.operation_uuid)
            elif event is not None and not event.tombstoned:
                self._drop_operation(operation.operation_uuid)

    def delete_remote(self, href: str) -> None:
        self.conn.execute("DELETE FROM remote_resources WHERE href = ?", (href,))
