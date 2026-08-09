"""Database logs and status reporting repository."""

from __future__ import annotations

import datetime as dt
import sqlite3
from collections.abc import Iterable, Iterator
from typing import Any

from ..errors import StateError
from ..models import LocalEvent, OperationStatus, RenderStatus
from .core import StateCore
from .rows import _row_to_event, to_iso, utcnow


class LogsMixin(StateCore):
    def insert_logs(self, rows: Iterable[tuple[Any, ...]]) -> None:
        self.conn.executemany(
            "INSERT INTO logs (ts, level, component, run_id, event_uuid, message, context) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            list(rows),
        )

    def prune_logs(self, retention_days: int, now: dt.datetime | None = None) -> int:
        """Delete rows strictly older than the cutoff. ``0`` retains forever."""
        if retention_days <= 0:
            return 0
        cutoff = (now or utcnow()) - dt.timedelta(days=retention_days)
        cur = self.conn.execute("DELETE FROM logs WHERE ts < ?", (to_iso(cutoff),))
        return cur.rowcount or 0

    def iter_logs(self) -> Iterator[sqlite3.Row]:
        yield from self.conn.execute(
            "SELECT id, ts, level, component, run_id, event_uuid, message, context "
            "FROM logs ORDER BY ts, id"
        )

    def counts(self) -> dict[str, int]:
        def scalar(sql: str, params: tuple[Any, ...] = ()) -> int:
            return int(self.conn.execute(sql, params).fetchone()[0])

        try:
            return {
                "events": scalar("SELECT COUNT(*) FROM events WHERE tombstoned = 0"),
                "tombstoned": scalar("SELECT COUNT(*) FROM events WHERE tombstoned = 1"),
                "blocked_events": scalar(
                    "SELECT COUNT(*) FROM events WHERE tombstoned = 0 AND render_status = ?",
                    (str(RenderStatus.BLOCKED),),
                ),
                "published": scalar(
                    "SELECT COUNT(*) FROM events WHERE tombstoned = 0 AND published = 1"
                ),
                "managed_remote": scalar(
                    "SELECT COUNT(*) FROM remote_resources "
                    "WHERE managed = 1 AND event_uuid IS NOT NULL"
                ),
                "pending_operations": scalar(
                    "SELECT COUNT(*) FROM outbox WHERE status = ?",
                    (str(OperationStatus.PENDING),),
                ),
                "blocked_operations": scalar(
                    "SELECT COUNT(*) FROM outbox WHERE status = ?",
                    (str(OperationStatus.BLOCKED),),
                ),
                "logs": scalar("SELECT COUNT(*) FROM logs"),
            }
        except sqlite3.Error as exc:
            raise StateError(f"cannot read database status counts: {exc}") from None

    def blocked_events(self) -> list[LocalEvent]:
        try:
            rows = self.conn.execute(
                "SELECT * FROM events WHERE tombstoned = 0 AND render_status = ?",
                (str(RenderStatus.BLOCKED),),
            ).fetchall()
            return [_row_to_event(row) for row in rows]
        except sqlite3.Error as exc:
            raise StateError(f"cannot read blocked event status: {exc}") from None
