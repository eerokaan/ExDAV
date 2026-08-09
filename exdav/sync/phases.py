"""Synchronization phase orchestration and source acceptance fences."""

from __future__ import annotations

from ..ews.common import DeltaResult, GenerationResult
from ..identity import IdentityResolver
from ..logging import get_logger
from ..models import (
    OperationAction,
    OperationStatus,
    Plan,
    RunStatus,
)
from ..planner import PlanInputs, Planner
from .common import RunOutcome
from .executor import ExecutorMixin
from .rendering import RenderingMixin
from .status import StatusMixin

log = get_logger("runner")


class _FinalRevisionRejected(Exception):
    """Carry a late-fence outcome through tentative-state rollback."""

    def __init__(self, outcome: RunOutcome) -> None:
        super().__init__("final Exchange revision fence rejected tentative state")
        self.outcome = outcome


class PhaseMixin(RenderingMixin, ExecutorMixin, StatusMixin):
    def _run_phases(self, run_id: str) -> RunOutcome:
        outcome = RunOutcome(status=RunStatus.RUNNING, counters=self._counters)

        self._phase(run_id, "connect")
        self._connect_and_bind()

        self._phase(run_id, "delta")
        saved_token = self._store.get_delta_token()
        delta = self._reader.stage_delta(saved_token)
        delta_attributed = self._delta_attribution_complete(delta)
        delta_usable = delta.complete and delta_attributed and not delta.invalid_state
        if not delta_usable:
            outcome.notes.append(
                "ordered Exchange delta or occurrence attribution was incomplete; "
                "requesting a complete full-generation recovery baseline"
            )

        self._phase(run_id, "generation")
        generation_result = self._reader.full_generation()

        # Close the saved-delta/full-generation handoff. Full-generation
        # occurrence rows prove attribution but are not changes by themselves;
        # replaying from the delta pass's end token identifies only actual
        # creates, updates and deletes that happened while the full snapshot was
        # being built. Changes after the full token are also seen here, but the
        # later revision fence prevents that older source token from committing.
        handoff = DeltaResult(complete=True)
        if (
            generation_result.complete
            and delta.complete
            and delta_attributed
            and not delta.invalid_state
            and delta.token
        ):
            handoff = self._reader.stage_delta(delta.token)
        handoff_attributed = self._delta_attribution_complete(handoff)
        handoff_usable = handoff.complete and not handoff.invalid_state and handoff_attributed

        normal_handoff = (
            generation_result.complete and delta_usable and handoff_usable
        )
        full_baseline_recovery = bool(
            generation_result.complete
            and generation_result.token
            and (not delta_usable or not handoff_usable)
        )
        source_read_complete = normal_handoff or full_baseline_recovery
        if normal_handoff:
            staged_changes = [
                *delta.changes,
                *handoff.changes,
            ]
        else:
            # An unusable ordered stream is not partial change evidence. The
            # complete generation supplies master/single absence decisions and
            # every series receives a durable refresh obligation below.
            staged_changes = []
        if full_baseline_recovery:
            outcome.notes.append(
                "accepted a complete Exchange generation as the new baseline; "
                "all live series were durably scheduled for refresh"
            )
        self._counters.staged_changes = len(staged_changes)
        outcome.source_complete = source_read_complete
        self._counters.source_items = len(generation_result.items)

        self._phase(run_id, "revision-fence")
        source_revision_stable = self._revision_fence(generation_result, outcome)
        outcome.source_complete = source_read_complete and source_revision_stable

        # Correlation and rendering are tentative until the second fence proves
        # that their source generation remained current through planning. The
        # nested transactions used by those phases deliberately reuse this one.
        with self._store.transaction():
            if source_revision_stable:
                self._phase(run_id, "correlate")
                resolver = IdentityResolver(self._store)
                correlation = resolver.correlate(
                    current=generation_result.items,
                    staged=staged_changes,
                    source_complete=source_read_complete,
                    # Without a usable baseline, absence of an occurrence cannot be
                    # diffed. Refreshing every series is limited to that fallback;
                    # normal handoffs use the explicit catch-up delta above.
                    refresh_all_series=generation_result.complete
                    and (saved_token is None or full_baseline_recovery),
                )
                outcome.notes.extend(correlation.notes)

                self._phase(run_id, "render")
                desired, blocked, unrendered = self._render(correlation.dirty)
            else:
                # Retain the previously accepted event, desired and outbox state.
                # Neither old queued work nor a new plan may publish this stale
                # source snapshot.
                desired = {}
                blocked = 0
                unrendered = 0
                outcome.render_complete = False
                outcome.notes.append(
                    "rendering and all CalDAV mutations suspended because the "
                    "Exchange revision fence was unstable"
                )
            self._counters.rendered = len(desired)
            self._counters.blocked = blocked
            if source_revision_stable:
                outcome.render_complete = not blocked and not unrendered
            if blocked:
                outcome.notes.append(f"{blocked} events remain blocked in rendering")
            if unrendered:
                # Source data that should have been rendered was not. Reporting
                # success here is what would let a stale representation survive.
                outcome.notes.append(f"{unrendered} events could not be rendered this run")

            self._phase(run_id, "inventory")
            inventory = self._adapter.inventory()
            outcome.inventory_complete = inventory.complete
            self._phase(run_id, "plan")
            events = {e.event_uuid: e for e in self._store.all_events()}
            stored_desired = self._store.all_desired()
            stored_desired.update(desired)

            planner = Planner(
                self._store,
                self._adapter.calendar_href,
            )
            plan = planner.plan(
                PlanInputs(
                    events=events,
                    desired=stored_desired,
                    inventory=inventory,
                    source_complete=source_read_complete,
                    source_stable=source_revision_stable,
                )
            )
            outcome.notes.extend(plan.notes)
            self._tally(plan)

            if source_revision_stable:
                self._phase(run_id, "final-revision-fence")
                source_revision_stable = self._revision_fence(generation_result, outcome)
                if not source_revision_stable:
                    raise _FinalRevisionRejected(outcome)

        if not source_revision_stable:
            outcome.pending = self._store.count_operations(OperationStatus.PENDING)
            outcome.blocked = blocked + self._store.count_operations(OperationStatus.BLOCKED)
            outcome.status = RunStatus.INCOMPLETE
            return outcome

        if self._dry_run:
            # The outer dry-run transaction is rolled back. Apply the actual
            # canonical/outbox coalescing rules inside it so counts describe the
            # durable rows a real commit would produce, not arithmetic over two
            # overlapping sets of operations.
            with self._store.transaction():
                generation = self._store.next_inventory_generation()
                self._store.replace_remote_inventory(
                    inventory.resources, generation, complete=inventory.complete
                )
                if inventory.complete:
                    self._store.reconcile_publication()
                for event_uuid, href in plan.canonical_hrefs.items():
                    self._store.set_canonical_href(event_uuid, href)
                self._store.reconcile_outbox_upserts_with_remote(generation)
                if source_revision_stable:
                    self._store.reconcile_outbox_with_local()
                if inventory.complete:
                    self._store.reconcile_outbox_deletes_with_remote()
                if source_revision_stable:
                    for event in events.values():
                        if not event.tombstoned and event.event_uuid in stored_desired:
                            self._store.cancel_pending_deletes(event.event_uuid)
                for operation in plan.operations:
                    self._store.enqueue(operation)
                outcome.pending = self._store.count_operations(OperationStatus.PENDING)
                outcome.blocked = blocked + self._store.count_operations(
                    OperationStatus.BLOCKED
                )
            outcome.status = self._dry_run_status(outcome)
            return outcome

        self._phase(run_id, "commit")
        deletes_allowed = (
            source_read_complete and source_revision_stable and inventory.complete
        )
        token_commit_allowed = source_read_complete and source_revision_stable
        with self._store.transaction():
            generation = self._store.next_inventory_generation()
            self._store.replace_remote_inventory(
                inventory.resources, generation, complete=inventory.complete
            )
            if inventory.complete:
                self._store.reconcile_publication()
            for event_uuid, href in plan.canonical_hrefs.items():
                self._store.set_canonical_href(event_uuid, href)
            self._store.reconcile_outbox_upserts_with_remote(generation)
            if source_revision_stable:
                self._store.reconcile_outbox_with_local()
            if inventory.complete:
                self._store.reconcile_outbox_deletes_with_remote()
            if source_revision_stable:
                for event in events.values():
                    if (
                        not event.tombstoned and event.event_uuid in stored_desired
                    ):
                        self._store.cancel_pending_deletes(event.event_uuid)
            if token_commit_allowed and generation_result.token:
                # The token may only advance past changes the run has durably
                # accounted for. Advancing it after a partial generation would
                # let a create or delete fall between the token and the
                # incomplete snapshot, and never be seen again.
                self._store.set_delta_token(generation_result.token)
            for operation in plan.operations:
                self._store.enqueue(operation)

        self._phase(run_id, "execute")
        executed, failed = self._execute_due(
            deletes_allowed=deletes_allowed,
            upserts_allowed=source_revision_stable,
            inventory_complete=inventory.complete,
        )
        self._counters.executed = executed
        self._counters.failed = failed

        self._phase(run_id, "finalize")
        outcome.pending = self._store.count_operations(OperationStatus.PENDING)
        outcome.blocked = self._store.count_operations(OperationStatus.BLOCKED) + blocked
        outcome.status = self._final_status(outcome)

        if outcome.status is RunStatus.SUCCESS:
            with self._store.transaction():
                self._store.mark_success(self._now)

        return outcome

    def _phase(self, run_id: str, name: str) -> None:
        log.debug(f"phase {name}", extra={"run_id": run_id})

    def _delta_attribution_complete(self, delta: DeltaResult) -> bool:
        """Resolve type-less delta deletes through durable source aliases."""
        unresolved: list[str] = []
        for ews_id in delta.unresolved_ids:
            event = self._store.get_event_by_ews_id(ews_id)
            alias = self._store.resolve_alias(ews_id)
            if event is None and alias is None:
                unresolved.append(ews_id)
        if unresolved:
            log.error(
                f"{len(unresolved)} Exchange delta IDs could not be attributed to a master "
                "or single item"
            )
            return False
        return True

    def _revision_fence(
        self, generation: GenerationResult, outcome: RunOutcome
    ) -> bool:
        """Fail the source snapshot closed if Exchange changed after it."""
        if not generation.complete or not generation.token:
            outcome.notes.append(
                "Exchange revision fence could not be established; all CalDAV "
                "mutations and token commit suppressed"
            )
            return False
        tail = self._reader.revision_fence(generation.token)
        attributed = self._delta_attribution_complete(tail)
        stable = (
            tail.complete
            and bool(tail.token)
            and not tail.invalid_state
            and attributed
            and not tail.changes
        )
        if stable:
            return True

        if tail.changes:
            outcome.notes.append(
                "Exchange changed during source evaluation; "
                "all CalDAV mutations and token commit suppressed"
            )
        else:
            outcome.notes.append(
                "Exchange revision fence was incomplete; "
                "all CalDAV mutations and token commit suppressed"
            )
        return False

    def _tally(self, plan: Plan) -> None:
        for operation in plan.operations:
            if operation.action is OperationAction.CREATE:
                self._counters.creates += 1
            elif operation.action is OperationAction.UPDATE:
                self._counters.updates += 1
            else:
                self._counters.deletes += 1
