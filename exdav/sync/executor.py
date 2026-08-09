"""Durable operation revalidation, reservation, execution, and retries."""

from __future__ import annotations

import datetime as dt

from ..errors import (
    BlockedError,
    CalDAVError,
    RateLimitedError,
    TransientError,
)
from ..logging import get_logger
from ..models import (
    Operation,
    OperationAction,
)
from ..state import utcnow
from .common import (
    _BACKOFF_BASE,
    _BACKOFF_CAP,
    _BACKOFF_EXPONENT_CAP,
    _MAX_OPERATION_ATTEMPTS,
    _ReplanRequiredError,
)
from .mutations import MutationMixin

log = get_logger("runner")


class ExecutorMixin(MutationMixin):
    def _execute_due(
        self,
        *,
        deletes_allowed: bool,
        upserts_allowed: bool = True,
        inventory_complete: bool = True,
    ) -> tuple[int, int]:
        """Run every due operation, upserts before deletes.

        The ordering and persisted UUID dependency prevent a source replacement
        from briefly disappearing while its new ItemId is waiting to publish.
        """
        executed = 0
        failed = 0
        operations = self._store.due_operations(self._now)
        upserts = [op for op in operations if op.is_upsert]
        deletes = [op for op in operations if op.action is OperationAction.DELETE]
        capacity_exhausted = False

        for operation in upserts:
            if not self._remote_request_available():
                capacity_exhausted = True
                break
            if not upserts_allowed:
                # Source instability suspends durable work without changing its
                # retry state or consuming a remote-attempt reservation.
                failed += 1
                continue
            if (
                operation.action is OperationAction.CREATE
                and not inventory_complete
                and not self._profile.honours_if_none_match
            ):
                # A partial inventory may have omitted a moved owned copy. Keep
                # the durable create untouched unless If-None-Match gives this
                # profile an atomic no-overwrite guarantee. Planner-approved
                # atomic creates still pass through normal durable-state and
                # current-target revalidation in _execute_one().
                failed += 1
                continue
            if self._execute_one(operation):
                executed += 1
            else:
                failed += 1

        if capacity_exhausted:
            return executed, failed

        for operation in deletes:
            if not self._remote_request_available():
                break
            unfinished_upsert = self._store.has_unfinished_upserts(
                event_uuid=operation.event_uuid
            ) or self._store.has_unpublished_replacement(
                deleted_event_uuid=operation.event_uuid
            )
            delete_fenced = not deletes_allowed or unfinished_upsert
            if delete_fenced:
                log.warning(
                    "deferring a delete behind incomplete reads or a dependent upsert",
                    extra={"event_uuid": operation.event_uuid},
                )
                failed += 1
                continue
            if self._execute_one(operation):
                executed += 1
            else:
                failed += 1

        return executed, failed

    def _remote_request_available(self) -> bool:
        """Check adapter capacity without consuming an operation attempt."""
        try:
            self._adapter.preflight_request()
        except TransientError as exc:
            log.warning(f"CalDAV execution budget exhausted: {exc}")
            return False
        return True

    def _revalidate(self, operation: Operation) -> str | None:
        """Check a durable operation against current state before executing it.

        Operations survive across runs, so by the time one becomes due the
        world may have moved on: the event may have been deleted in Exchange or
        may already have been written by a
        run that crashed before acknowledging it. Executing a stale operation
        is how a deleted event gets republished and a returned event gets
        deleted.

        Returns a reason string when the operation should be discarded, or
        ``None`` when it is still valid.
        """
        event = self._store.get_event(operation.event_uuid)

        if operation.is_upsert:
            if event is None:
                return "event no longer exists"
            if event.tombstoned:
                return "source event was deleted in Exchange"
            desired = self._store.get_desired(event.event_uuid)
            if desired is None:
                return "no desired representation remains"
            if (
                desired.digest != operation.digest
                or desired.uid != operation.uid
                or desired.ics != operation.payload
            ):
                return "a newer representation superseded this payload"
            if not self._operation_payload_is_managed(operation):
                return "the queued payload lacks its management marker"
            if event.canonical_href and operation.href != event.canonical_href:
                return "the event adopted a different canonical href"

            remote = self._store.get_remote(operation.href)
            if (
                operation.action is OperationAction.UPDATE
                and operation.expected_etag is None
            ):
                return "an update without an ETag precondition is unsafe"

            if remote is not None:
                if remote.managed and not self._manages(
                    remote, event.event_uuid, desired.uid
                ):
                    # This is a real conflict, not successful convergence. The
                    # executor preflight will keep it durably blocked.
                    return None
                if remote.event_uuid not in (None, event.event_uuid):
                    return None
                if remote.uid not in (None, desired.uid):
                    return None
                if (
                    operation.expected_etag is not None
                    and remote.etag != operation.expected_etag
                ):
                    return "the target ETag changed after this operation was planned"
            return None

        # Deletes.
        if event is not None and not event.tombstoned:
            return "the source event returned before the delete ran"
        remote = self._store.get_remote(operation.href)
        if remote is None:
            return "the delete target is absent from the latest complete inventory"
        if not self._manages(remote, operation.event_uuid, operation.uid):
            return "the delete target is no longer managed by this event"
        if remote.event_uuid != operation.event_uuid:
            return "the delete target now belongs to a different event"
        if operation.uid and remote.uid != operation.uid:
            return "the delete target UID changed"
        return None

    def _already_applied(self, operation: Operation) -> bool:
        """Whether the server already holds exactly what this upsert would write.

        This is the crash-after-write case: the PUT succeeded but the process
        died before recording it. Replaying blindly would send a create with
        ``If-None-Match: *`` or an update with a stale ETag, both of which fail
        with 412 and would eventually be reported as blocked even though the
        resource is already correct.
        """
        if not operation.digest:
            return False
        observed = self._adapter.observe(operation.href)
        if observed is None:
            return False
        if not self._observation_converged(operation, observed):
            return False
        self._record_converged(operation, observed)
        log.info(
            "operation was already applied by an earlier run",
            extra={"event_uuid": operation.event_uuid},
        )
        return True

    def _execute_one(self, operation: Operation) -> bool:
        stale = self._revalidate(operation)
        if stale is not None:
            log.info(
                f"discarding a superseded operation: {stale}",
                extra={"event_uuid": operation.event_uuid},
            )
            with self._store.transaction():
                self._store.complete_operation(operation.operation_uuid)
            return True

        if not self._remote_request_available():
            return False
        if not self._reserve_attempt(operation):
            log.error(
                "operation retry ceiling reached before another remote request",
                extra={"event_uuid": operation.event_uuid},
            )
            return False

        try:
            # Probe every replay. The attempt and its crash-backoff deadline are
            # already durable, so a process crash after this request consumes
            # the attempt without permitting an immediate unbounded replay.
            if operation.is_upsert and self._already_applied(operation):
                with self._store.transaction():
                    self._store.complete_operation(operation.operation_uuid)
                return True
            self._execute_with_conflict_retry(operation)
        except TransientError as exc:
            retry_after = (
                exc.retry_after_seconds if isinstance(exc, RateLimitedError) else None
            )
            self._defer(operation, str(exc), retry_after_seconds=retry_after)
            return False
        except _ReplanRequiredError as exc:
            self._block(operation, f"replan-required: {exc}")
            return False
        except BlockedError as exc:
            self._block(operation, str(exc))
            return False
        except CalDAVError as exc:
            # Adapter-level generic DAV failures are malformed/permanent
            # protocol outcomes. HTTP 429/5xx use TransientError, while known
            # occupancy/ownership races use _ReplanRequiredError above.
            self._block(operation, f"permanent: {exc}")
            return False

        with self._store.transaction():
            self._store.complete_operation(operation.operation_uuid)
        return True

    def _retry_deadline(
        self, attempts: int, *, from_time: dt.datetime | None = None
    ) -> dt.datetime:
        exponent = min(max(attempts - 1, 0), _BACKOFF_EXPONENT_CAP)
        delay = min(_BACKOFF_BASE * (2**exponent), _BACKOFF_CAP)
        delay = delay * (0.5 + self._rng.random() / 2)
        return (from_time or utcnow()) + dt.timedelta(seconds=delay)

    def _reserve_attempt(self, operation: Operation) -> bool:
        """Consume one attempt transactionally before any remote request."""
        crash_retry_at = self._retry_deadline(operation.attempts + 1)
        with self._store.transaction():
            attempts = self._store.reserve_operation_attempt(
                operation.operation_uuid,
                max_attempts=_MAX_OPERATION_ATTEMPTS,
                crash_retry_at=crash_retry_at,
            )
        if attempts is None:
            return False
        operation.attempts = attempts
        return True

    def _defer(
        self,
        operation: Operation,
        error: str,
        *,
        retry_after_seconds: float | None = None,
    ) -> None:
        attempts = operation.attempts
        if attempts >= _MAX_OPERATION_ATTEMPTS:
            self._block(
                operation,
                f"gave up after {attempts} attempts: {error}",
                attempts=attempts,
            )
            return
        failed_at = utcnow()
        next_attempt = self._retry_deadline(attempts, from_time=failed_at)
        if retry_after_seconds is not None:
            server_deadline = failed_at + dt.timedelta(seconds=retry_after_seconds)
            next_attempt = max(next_attempt, server_deadline)
        with self._store.transaction():
            self._store.defer_operation(
                operation.operation_uuid,
                attempts=attempts,
                next_attempt=next_attempt,
                error=error,
            )
        log.warning(
            "operation deferred",
            extra={
                "event_uuid": operation.event_uuid,
                "context": {"attempts": attempts, "action": str(operation.action)},
            },
        )

    def _block(
        self, operation: Operation, error: str, *, attempts: int | None = None
    ) -> None:
        with self._store.transaction():
            self._store.block_operation(
                operation.operation_uuid, error, attempts=attempts
            )
        log.error(
            "operation blocked",
            extra={
                "event_uuid": operation.event_uuid,
                "context": {"action": str(operation.action)},
            },
        )
