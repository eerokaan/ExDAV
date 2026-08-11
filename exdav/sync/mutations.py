"""Conditional CalDAV mutations and post-write/delete safety fences."""

from __future__ import annotations

from dataclasses import replace

from ..errors import (
    BlockedError,
    CalDAVError,
    PreconditionFailedError,
    RateLimitedError,
    TransientError,
    UIDConflictError,
)
from ..logging import get_logger
from ..models import (
    Operation,
    OperationAction,
    RemoteResource,
)
from .common import _MAX_CONFLICT_RETRIES, RunnerContext, _ReplanRequiredError

log = get_logger("runner")


class MutationMixin(RunnerContext):
    def _execute_with_conflict_retry(self, operation: Operation) -> None:
        """Re-observe and safely retry one conditional HTTP 412 conflict."""
        current = operation
        for conflict_attempt in range(_MAX_CONFLICT_RETRIES + 1):
            try:
                if current.action is OperationAction.DELETE:
                    self._execute_delete(current)
                else:
                    self._execute_upsert(current)
            except PreconditionFailedError as exc:
                if conflict_attempt >= _MAX_CONFLICT_RETRIES:
                    raise _ReplanRequiredError(
                        "destination changed repeatedly during conditional mutation"
                    ) from exc
                replanned = self._replan_precondition_failure(current)
                if replanned is None:
                    return
                current = replanned
            else:
                return

    def _replan_precondition_failure(self, operation: Operation) -> Operation | None:
        """Build a one-shot mutation from a fresh, identity-checked observation."""
        observed = self._adapter.observe(operation.href)

        if operation.is_upsert:
            if observed is None:
                # A concurrently removed canonical target is safely recreated at
                # the same href with create semantics.
                return replace(
                    operation,
                    action=OperationAction.CREATE,
                    expected_etag=None,
                )
            if self._observation_converged(operation, observed):
                self._record_converged(operation, observed)
                return None
            if (
                not self._manages(observed, operation.event_uuid, operation.uid)
            ):
                raise _ReplanRequiredError(
                    "conditional write target changed ownership or event identity"
                )
            if observed.etag is None:
                raise TransientError("conditional write target has no fresh ETag")
            return replace(
                operation,
                action=OperationAction.UPDATE,
                expected_etag=observed.etag,
            )

        if observed is None:
            self._finish_delete(operation, already_absent=True)
            return None
        if not self._manages(observed, operation.event_uuid, operation.uid):
            raise _ReplanRequiredError("conditional delete target is no longer owned")
        if operation.uid and observed.uid != operation.uid:
            raise _ReplanRequiredError("conditional delete target changed UID")
        if observed.etag is None:
            raise TransientError("conditional delete target has no fresh ETag")
        return replace(
            operation,
            expected_etag=observed.etag,
            digest=observed.digest if operation.digest is not None else None,
        )

    def _execute_upsert(self, operation: Operation) -> None:
        if operation.payload is None:
            raise BlockedError("upsert operation has no payload")
        if not self._operation_payload_is_managed(operation):
            raise BlockedError("upsert payload lacks its management marker")

        is_create = operation.action is OperationAction.CREATE
        existing = self._adapter.observe(operation.href)
        if is_create:
            if existing is not None:
                same_identity = (
                    self._manages(existing, operation.event_uuid, operation.uid)
                )
                if not same_identity:
                    raise _ReplanRequiredError(
                        "a different resource already occupies the create target"
                    )
                # In particular, never let SOGo's unconditional CREATE PUT
                # overwrite even another event from this same job. An existing
                # same-event target is replanned as UPDATE unless the replay
                # probe above already acknowledged it as converged.
                raise _ReplanRequiredError(
                    "the create target already exists and requires update replanning"
                )
        else:
            if operation.expected_etag is None:
                raise BlockedError("update operation has no ETag precondition")
            if existing is None:
                raise _ReplanRequiredError(
                    "update target is missing; a complete inventory must replan it"
                )
            exact_owned = (
                self._manages(existing, operation.event_uuid, operation.uid)
            )
            if not exact_owned:
                raise _ReplanRequiredError(
                    "update target identity or ownership changed"
                )
            if existing.etag is None or existing.etag != operation.expected_etag:
                raise _ReplanRequiredError(
                    "update target ETag changed; replanning is required"
                )

        try:
            response_etag = self._adapter.put(
                operation.href,
                operation.payload,
                if_match=operation.expected_etag,
                if_none_match=is_create,
            )
        except UIDConflictError as exc:
            raise _ReplanRequiredError(
                "the server reports that the immutable event UID is occupied"
            ) from exc
        except RateLimitedError:
            raise
        except TransientError:
            # The write may or may not have landed. Probe before retrying, and
            # never try a second href: that is how duplicates are born.
            if self._probe_converged(operation):
                return
            raise

        self._acknowledge_write(operation, response_etag)

    def _acknowledge_write(self, operation: Operation, etag: str | None) -> None:
        """Re-read and verify, because servers normalize what they store."""
        observed = self._adapter.observe(operation.href)
        if observed is None:
            raise TransientError("resource missing immediately after a successful write")

        if not self._observation_converged(operation, observed):
            # The server rewrote the object into something semantically
            # different. Keep the operation pending and let the next run
            # replan against what is actually stored.
            raise TransientError("stored representation does not match what was written")

        self._record_converged(operation, observed)
        log.info(
            "wrote a calendar resource",
            extra={
                "event_uuid": operation.event_uuid,
                "context": {"etag": bool(observed.etag), "response_etag": bool(etag)},
            },
        )

    def _probe_converged(self, operation: Operation) -> bool:
        """Turn an uncertain write into a success when the server already has it."""
        try:
            observed = self._adapter.observe(operation.href)
        except RateLimitedError:
            raise
        except (TransientError, CalDAVError):
            return False
        if observed is None or not self._observation_converged(operation, observed):
            return False
        log.info("an uncertain write is confirmed to have landed")
        self._record_converged(operation, observed)
        return True

    def _observation_converged(
        self, operation: Operation, observed: RemoteResource
    ) -> bool:
        """Require a conditionally manageable, exact owned write result."""
        if observed.etag is None:
            raise TransientError("converged resource has no ETag")
        return (
            observed.digest == operation.digest
            and self._manages(observed, operation.event_uuid, operation.uid)
        )

    def _record_converged(
        self, operation: Operation, observed: RemoteResource
    ) -> None:
        """Persist normal, replayed and uncertain-write convergence uniformly."""
        with self._store.transaction():
            self._store.put_remote(observed)
            event = self._store.get_event(operation.event_uuid)
            if event is not None:
                event.published = True
                event.canonical_href = observed.href
                self._store.upsert_event(event)
                self._store.set_canonical_href(event.event_uuid, observed.href)

    def _execute_delete(self, operation: Operation) -> None:
        """Delete only after proving, at this instant, that we own the object."""
        observed = self._adapter.observe(operation.href)
        if observed is None:
            self._finish_delete(operation, already_absent=True)
            return

        if not self._manages(observed, operation.event_uuid, operation.uid):
            # Somebody replaced the resource between the inventory and now.
            log.warning("refusing to delete a resource that is no longer owned")
            raise _ReplanRequiredError("pre-delete ownership verification failed")

        # Prove this is still the object that was planned for removal, not a
        # different one that took over the href. Ownership alone is not enough:
        # another event of this same job could have moved here.
        if operation.uid and observed.uid != operation.uid:
            raise _ReplanRequiredError("pre-delete UID verification failed")
        if operation.expected_etag and observed.etag != operation.expected_etag:
            raise _ReplanRequiredError(
                "pre-delete ETag changed; replanning is required"
            )
        if operation.digest and observed.digest != operation.digest:
            raise _ReplanRequiredError(
                "pre-delete representation changed; replanning is required"
            )
        if observed.etag is None:
            raise TransientError("pre-delete observation has no ETag")

        status = self._adapter.delete(operation.href, if_match=observed.etag)

        # Without a conditional DELETE there is no server-side proof that the
        # object we verified is the object that was removed, so absence is
        # confirmed explicitly.
        needs_confirmation = status != 404
        if needs_confirmation and not self._adapter.confirm_absent(operation.href):
            raise TransientError("resource still present after DELETE")

        self._finish_delete(operation, already_absent=False)

    def _finish_delete(self, operation: Operation, *, already_absent: bool) -> None:
        """Record the outcome of a delete, whether it ran or was already gone."""
        with self._store.transaction():
            self._store.delete_remote(operation.href)
            event = self._store.get_event(operation.event_uuid)
            if event is not None:
                event.published = False
                self._store.upsert_event(event)
            self._store.delete_desired(operation.event_uuid)
        log.info(
            "removed a calendar resource" if not already_absent else "resource was already absent",
            extra={
                "event_uuid": operation.event_uuid,
            },
        )
