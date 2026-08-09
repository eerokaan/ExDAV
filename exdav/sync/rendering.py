"""Bounded source-detail completion and desired-resource rendering."""

from __future__ import annotations

from ..errors import BlockedError, TransientError
from ..identity import IdentityResolver
from ..logging import get_logger
from ..models import (
    DesiredResource,
    LocalEvent,
    RenderStatus,
    SourceDetail,
)
from ..ical import Renderer
from .common import _DETAIL_MASTER_BATCH, _MAX_DETAIL_FETCH, RunnerContext

log = get_logger("runner")


class RenderingMixin(RunnerContext):
    def _render(self, dirty: set[str]) -> tuple[dict[str, DesiredResource], int, int]:
        """Render everything that needs it, and record what could not be."""
        renderer = Renderer(
            self._profile,
            self._config.exchange.zoneinfo,
        )

        candidates: list[LocalEvent] = []
        blocked = 0
        for event in self._store.all_events(include_tombstoned=False):
            if event.render_status is RenderStatus.BLOCKED and event.event_uuid not in dirty:
                # Permanent source-data failures are retried only when their
                # source or authoritative timezone data changes. Re-reading a
                # large unchanged blocked series every
                # run would starve actionable work behind it.
                blocked += 1
                continue
            needs_render = (
                event.event_uuid in dirty
                or event.render_status is RenderStatus.PENDING
                or self._store.get_desired(event.event_uuid) is None
            )
            if needs_render:
                candidates.append(event)

        candidates.sort(
            key=lambda event: (
                event.render_status is RenderStatus.BLOCKED,
                event.event_uuid,
            )
        )

        # Fetch all candidate masters in bounded requests. A transient failure
        # in one batch remains local to those IDs and cannot prevent later
        # batches from being considered.
        details: dict[str, SourceDetail] = {}
        errors: dict[str, Exception] = {}
        master_batch_size = max(1, min(_DETAIL_MASTER_BATCH, _MAX_DETAIL_FETCH))
        for offset in range(0, len(candidates), master_batch_size):
            batch = candidates[offset : offset + master_batch_size]
            master_ids = list(dict.fromkeys(event.ews_id for event in batch if event.ews_id))
            batch_details, batch_errors = self._reader.fetch_details(master_ids)
            details.update(batch_details)
            errors.update(batch_errors)

        # Admit complete recurrence units deterministically. Successful or
        # permanently failed units consume the convergence quota; retryable
        # failures do not, so a maximum-sized first series cannot repeatedly
        # starve every later event. Each exception request is independently
        # bounded and a series is rendered only when its entire set is present.
        selected: list[LocalEvent] = []
        budget_deferred: set[str] = set()
        oversized: set[str] = set()
        exception_details: dict[str, SourceDetail] = {}
        exception_errors: dict[str, Exception] = {}
        completed_work = 0
        for event in candidates:
            ews_id = event.ews_id
            probe_detail = details.get(ews_id) if ews_id else None
            if (
                probe_detail is None
                or probe_detail.ews_id != ews_id
                or probe_detail.changekey != event.changekey
            ):
                selected.append(event)
                continue

            occurrence_ids = tuple(
                dict.fromkeys(
                    occurrence_id
                    for occurrence_id in probe_detail.occurrence_ews_ids
                    if occurrence_id
                )
            )
            unit_cost = 1 + len(occurrence_ids)
            if unit_cost > _MAX_DETAIL_FETCH:
                oversized.add(event.event_uuid)
                selected.append(event)
                continue
            if completed_work and completed_work + unit_cost > _MAX_DETAIL_FETCH:
                budget_deferred.add(event.event_uuid)
                continue

            event_exception_details: dict[str, SourceDetail] = {}
            event_exception_errors: dict[str, Exception] = {}
            if occurrence_ids:
                event_exception_details, event_exception_errors = self._reader.fetch_details(
                    list(occurrence_ids)
                )
                exception_details.update(event_exception_details)
                exception_errors.update(event_exception_errors)
            selected.append(event)

            probe_changekeys: dict[str, str | None] = {}
            probe_ambiguous: set[str] = set()
            for occurrence in probe_detail.modified_occurrences:
                occurrence_id = occurrence.ews_id
                if not occurrence_id:
                    continue
                if (
                    occurrence_id in probe_changekeys
                    and probe_changekeys[occurrence_id] != occurrence.changekey
                ):
                    probe_ambiguous.add(occurrence_id)
                probe_changekeys[occurrence_id] = occurrence.changekey

            retryable = False
            for occurrence_id in occurrence_ids:
                exception = event_exception_details.get(occurrence_id)
                if exception is None:
                    reason = event_exception_errors.get(occurrence_id)
                    if isinstance(reason, TransientError) or reason is None:
                        retryable = True
                    continue
                if (
                    occurrence_id in probe_ambiguous
                    or occurrence_id not in probe_changekeys
                    or exception.ews_id != occurrence_id
                    or exception.changekey != probe_changekeys[occurrence_id]
                ):
                    retryable = True
            if not retryable:
                completed_work += unit_cost

        deferred = len(budget_deferred)
        if deferred:
            log.warning(f"detail completion quota reached; deferring {deferred} events")

        resolver = IdentityResolver(self._store)
        desired: dict[str, DesiredResource] = {}
        #: Events whose source could not be read this run. They keep their
        #: persisted PENDING status, so the work is not lost, but the run must
        #: not claim to have converged.
        raced = 0

        with self._store.transaction():
            for event in candidates:
                if event.event_uuid not in budget_deferred:
                    continue
                event.render_status = RenderStatus.PENDING
                event.render_error = None
                self._store.upsert_event(event)

            for event in selected:
                ews_id = event.ews_id
                if not ews_id:
                    continue
                detail: SourceDetail | None = details.get(ews_id)
                if detail is None:
                    error = errors.get(ews_id)
                    if isinstance(error, TransientError):
                        # A race with Exchange, not a reason to change anything.
                        # The event stays PENDING and is retried next run.
                        event.render_status = RenderStatus.PENDING
                        event.render_error = None
                        self._store.upsert_event(event)
                        log.debug("detail fetch raced", extra={"event_uuid": event.event_uuid})
                        raced += 1
                        continue
                    event.render_status = RenderStatus.BLOCKED
                    event.render_error = str(error) if error else "detail fetch failed"
                    self._store.upsert_event(event)
                    blocked += 1
                    continue

                if detail.ews_id != ews_id or detail.changekey != event.changekey:
                    # GetItem raced the inventory. Publishing this body would
                    # clear the only durable render obligation while leaving an
                    # older revision on CalDAV. Keep it pending and fetch the
                    # inventory revision again on the next run.
                    event.render_status = RenderStatus.PENDING
                    event.render_error = None
                    self._store.upsert_event(event)
                    raced += 1
                    log.debug(
                        "detail revision did not match the current inventory",
                        extra={"event_uuid": event.event_uuid},
                    )
                    continue

                if event.event_uuid in oversized:
                    event.render_status = RenderStatus.BLOCKED
                    event.render_error = (
                        "recurring series exceeds the per-event master and exception detail limit"
                    )
                    self._store.upsert_event(event)
                    blocked += 1
                    continue

                occurrence_ids = tuple(
                    dict.fromkeys(
                        occurrence_id
                        for occurrence_id in detail.occurrence_ews_ids
                        if occurrence_id
                    )
                )
                expected_changekeys: dict[str, str | None] = {}
                ambiguous_revisions: set[str] = set()
                for occurrence in detail.modified_occurrences:
                    occurrence_id = occurrence.ews_id
                    if not occurrence_id:
                        continue
                    if (
                        occurrence_id in expected_changekeys
                        and expected_changekeys[occurrence_id] != occurrence.changekey
                    ):
                        ambiguous_revisions.add(occurrence_id)
                    expected_changekeys[occurrence_id] = occurrence.changekey

                stale_exceptions = []
                for occurrence_id in occurrence_ids:
                    exception = exception_details.get(occurrence_id)
                    if exception is None:
                        continue
                    if (
                        occurrence_id in ambiguous_revisions
                        or occurrence_id not in expected_changekeys
                        or exception.ews_id != occurrence_id
                        or exception.changekey != expected_changekeys[occurrence_id]
                    ):
                        stale_exceptions.append(occurrence_id)
                if stale_exceptions:
                    # GetItem raced the modified-occurrence metadata on the
                    # master. Keep the series pending; otherwise this run would
                    # publish a mixed revision and advance beyond the evidence.
                    event.render_status = RenderStatus.PENDING
                    event.render_error = None
                    self._store.upsert_event(event)
                    raced += 1
                    log.debug(
                        "recurrence exception revision did not match its master",
                        extra={"event_uuid": event.event_uuid},
                    )
                    continue

                resolver.register_occurrence_aliases(
                    event.event_uuid, occurrence_ids
                )

                # An exception whose body could not be read must not fall back
                # to the master's content: that would overwrite a correct
                # exception's subject, time and status with the series values
                # and record it as a successful render.
                unread = [
                    occ_id
                    for occ_id in occurrence_ids
                    if occ_id not in exception_details
                ]
                if unread:
                    reason = exception_errors.get(unread[0])
                    if isinstance(reason, TransientError) or reason is None:
                        event.render_status = RenderStatus.PENDING
                        event.render_error = None
                        self._store.upsert_event(event)
                        log.debug(
                            "exception detail unavailable; retrying next run",
                            extra={"event_uuid": event.event_uuid},
                        )
                        raced += 1
                        continue
                    event.render_status = RenderStatus.BLOCKED
                    event.render_error = f"recurrence exception unreadable: {reason}"
                    self._store.upsert_event(event)
                    blocked += 1
                    continue

                try:
                    rendered = renderer.render(event, detail, exception_details)
                except BlockedError as exc:
                    # The previous remote object stays exactly as it is.
                    event.render_status = RenderStatus.BLOCKED
                    event.render_error = str(exc)
                    self._store.upsert_event(event)
                    blocked += 1
                    log.error(
                        "cannot render an event; keeping the published version",
                        extra={"event_uuid": event.event_uuid, "context": {"reason": str(exc)}},
                    )
                    continue

                resource = DesiredResource(
                    event_uuid=event.event_uuid,
                    uid=event.uid,
                    href_basename=event.href_basename,
                    digest=rendered.digest,
                    ics=rendered.ics,
                )
                self._store.put_desired(resource)
                event.render_status = RenderStatus.OK
                event.render_error = None
                self._store.upsert_event(event)
                desired[event.event_uuid] = resource

        return desired, blocked, raced + deferred
