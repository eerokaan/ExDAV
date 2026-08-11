"""Durable remote-operation queue and retry state."""

from __future__ import annotations

import datetime as dt
import sqlite3

from ..errors import StateError
from ..models import (
    Operation,
    OperationAction,
    OperationStatus,
)
from .core import StateCore
from .rows import _row_to_operation, to_iso, utcnow

_RETRY_EXHAUSTED_PREFIX = "retry-exhausted: "
_RETRY_EXHAUSTED_INPUT_PREFIX = "gave up after "
_REPLAN_REQUIRED_PREFIX = "replan-required:"


def _operations_equivalent(left: Operation, right: Operation) -> bool:
    """Whether replanning produced exactly the same remote mutation."""
    return (
        left.action is right.action
        and left.href == right.href
        and left.payload == right.payload
        and left.digest == right.digest
        and left.uid == right.uid
        and left.expected_etag == right.expected_etag
    )


def _is_replan_required(error: str | None) -> bool:
    if not error:
        return False
    return " ".join(error.split()).casefold().startswith(_REPLAN_REQUIRED_PREFIX)


class OutboxMixin(StateCore):
    def enqueue(self, operation: Operation) -> None:
        """Add an operation, coalescing it against existing work for the event."""
        existing_operations = self._existing_for_event(operation.event_uuid)
        for existing in existing_operations:
            if _operations_equivalent(existing, operation):
                if (
                    operation.status is OperationStatus.BLOCKED
                    and existing.status is not OperationStatus.BLOCKED
                ):
                    self.conn.execute(
                        "UPDATE outbox SET status = ?, next_attempt = NULL, last_error = ? "
                        "WHERE operation_uuid = ?",
                        (
                            str(OperationStatus.BLOCKED),
                            operation.last_error,
                            existing.operation_uuid,
                        ),
                    )
                    return
                if (
                    existing.status is OperationStatus.BLOCKED
                    and _is_replan_required(existing.last_error)
                    and operation.status is OperationStatus.PENDING
                ):
                    self.conn.execute(
                        "UPDATE outbox SET attempts = 0, next_attempt = NULL, "
                        "last_error = NULL, status = ? WHERE operation_uuid = ?",
                        (str(OperationStatus.PENDING), existing.operation_uuid),
                    )
                return

            self._drop_operation(existing.operation_uuid)

        self.conn.execute(
            "INSERT OR REPLACE INTO outbox (operation_uuid, event_uuid, action, href, "
            "expected_etag, payload, digest, uid, attempts, "
            " next_attempt, last_error, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                operation.operation_uuid,
                operation.event_uuid,
                str(operation.action),
                operation.href,
                operation.expected_etag,
                operation.payload,
                operation.digest,
                operation.uid,
                operation.attempts,
                None,
                operation.last_error,
                str(operation.status),
                to_iso(utcnow()),
            ),
        )

    def cancel_pending_deletes(self, event_uuid: str) -> int:
        """Drop deletes for a source event that is present again."""
        cur = self.conn.execute(
            "DELETE FROM outbox WHERE event_uuid = ? AND action = ? "
            "AND status IN (?, ?)",
            (
                event_uuid,
                str(OperationAction.DELETE),
                str(OperationStatus.PENDING),
                str(OperationStatus.BLOCKED),
            ),
        )
        return cur.rowcount or 0

    def _existing_for_event(self, event_uuid: str) -> list[Operation]:
        """Every unexecuted operation for an event, pending or blocked."""
        rows = self.conn.execute(
            "SELECT * FROM outbox WHERE event_uuid = ? AND status IN (?, ?)",
            (event_uuid, str(OperationStatus.PENDING), str(OperationStatus.BLOCKED)),
        ).fetchall()
        return [_row_to_operation(row) for row in rows]

    def _unfinished_operations(self) -> list[Operation]:
        rows = self.conn.execute(
            "SELECT * FROM outbox WHERE status IN (?, ?) ORDER BY created_at",
            (str(OperationStatus.PENDING), str(OperationStatus.BLOCKED)),
        ).fetchall()
        return [_row_to_operation(row) for row in rows]

    def _drop_operation(self, operation_uuid: str) -> None:
        self.conn.execute("DELETE FROM outbox WHERE operation_uuid = ?", (operation_uuid,))

    def due_operations(self, now: dt.datetime | None = None) -> list[Operation]:
        """Pending operations whose backoff has elapsed, upserts first."""
        moment = to_iso(now or utcnow())
        rows = self.conn.execute(
            "SELECT * FROM outbox WHERE status = ? AND (next_attempt IS NULL OR next_attempt <= ?) "
            "ORDER BY CASE action WHEN 'create' THEN 0 WHEN 'update' THEN 1 ELSE 2 END, created_at",
            (str(OperationStatus.PENDING), moment),
        ).fetchall()
        return [_row_to_operation(row) for row in rows]

    def has_unfinished_upserts(self, *, event_uuid: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM outbox WHERE action IN (?, ?) AND status IN (?, ?) "
            "AND event_uuid = ? LIMIT 1",
            (
                str(OperationAction.CREATE),
                str(OperationAction.UPDATE),
                str(OperationStatus.PENDING),
                str(OperationStatus.BLOCKED),
                event_uuid,
            ),
        ).fetchone()
        return row is not None

    def has_unpublished_replacement(self, *, deleted_event_uuid: str) -> bool:
        """Whether a live UUID-linked successor has not reached the destination."""
        row = self.conn.execute(
            "WITH RECURSIVE replacement_tree(event_uuid) AS ("
            "SELECT event_uuid FROM events WHERE replaces_event_uuid = ? "
            "UNION "
            "SELECT child.event_uuid FROM events AS child "
            "JOIN replacement_tree AS parent "
            "ON child.replaces_event_uuid = parent.event_uuid"
            ") "
            "SELECT 1 FROM replacement_tree AS dependency "
            "JOIN events AS replacement ON replacement.event_uuid = dependency.event_uuid "
            "WHERE replacement.tombstoned = 0 AND replacement.published = 0 LIMIT 1",
            (deleted_event_uuid,),
        ).fetchone()
        return row is not None

    def count_operations(self, status: OperationStatus) -> int:
        try:
            row = self.conn.execute(
                "SELECT COUNT(*) AS n FROM outbox WHERE status = ?", (str(status),)
            ).fetchone()
            return int(row["n"])
        except sqlite3.Error as exc:
            raise StateError(f"cannot count outbox operations: {exc}") from None

    def complete_operation(self, operation_uuid: str) -> None:
        self.conn.execute("DELETE FROM outbox WHERE operation_uuid = ?", (operation_uuid,))

    def reserve_operation_attempt(
        self,
        operation_uuid: str,
        *,
        max_attempts: int,
        crash_retry_at: dt.datetime,
    ) -> int | None:
        """Durably reserve one remote attempt before its first request."""
        row = self.conn.execute(
            "SELECT attempts, status FROM outbox WHERE operation_uuid = ?",
            (operation_uuid,),
        ).fetchone()
        if row is None or row["status"] != str(OperationStatus.PENDING):
            return None
        attempts = int(row["attempts"])
        if attempts >= max_attempts:
            error = (
                f"{_RETRY_EXHAUSTED_PREFIX}gave up after {attempts} attempts: "
                "the last reserved remote attempt did not complete durably"
            )
            self.conn.execute(
                "UPDATE outbox SET status = ?, next_attempt = NULL, last_error = ? "
                "WHERE operation_uuid = ?",
                (str(OperationStatus.BLOCKED), error, operation_uuid),
            )
            return None

        attempts += 1
        self.conn.execute(
            "UPDATE outbox SET attempts = ?, next_attempt = ?, last_error = ? "
            "WHERE operation_uuid = ? AND status = ?",
            (
                attempts,
                to_iso(crash_retry_at),
                f"remote attempt {attempts} reserved; completion not recorded",
                operation_uuid,
                str(OperationStatus.PENDING),
            ),
        )
        return attempts

    def defer_operation(
        self, operation_uuid: str, *, attempts: int, next_attempt: dt.datetime, error: str
    ) -> None:
        self.conn.execute(
            "UPDATE outbox SET attempts = ?, next_attempt = ?, last_error = ?, status = ? "
            "WHERE operation_uuid = ?",
            (
                attempts,
                to_iso(next_attempt),
                error,
                str(OperationStatus.PENDING),
                operation_uuid,
            ),
        )

    def block_operation(
        self, operation_uuid: str, error: str, *, attempts: int | None = None
    ) -> None:
        stored_error = (
            _RETRY_EXHAUSTED_PREFIX + error
            if error.startswith(_RETRY_EXHAUSTED_INPUT_PREFIX)
            else error
        )
        if attempts is None:
            self.conn.execute(
                "UPDATE outbox SET status = ?, next_attempt = NULL, last_error = ? "
                "WHERE operation_uuid = ?",
                (str(OperationStatus.BLOCKED), stored_error, operation_uuid),
            )
        else:
            self.conn.execute(
                "UPDATE outbox SET status = ?, attempts = ?, next_attempt = NULL, "
                "last_error = ? WHERE operation_uuid = ?",
                (
                    str(OperationStatus.BLOCKED),
                    attempts,
                    stored_error,
                    operation_uuid,
                ),
            )

    def reopen_retry_exhausted_operations(self) -> int:
        """Grant explicitly retried operations one fresh bounded attempt cycle."""
        cur = self.conn.execute(
            "UPDATE outbox SET status = ?, attempts = 0, next_attempt = NULL, "
            "last_error = NULL WHERE status = ? AND substr(last_error, 1, ?) = ?",
            (
                str(OperationStatus.PENDING),
                str(OperationStatus.BLOCKED),
                len(_RETRY_EXHAUSTED_PREFIX),
                _RETRY_EXHAUSTED_PREFIX,
            ),
        )
        return cur.rowcount or 0
