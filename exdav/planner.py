"""Plan convergence between local intent and one CalDAV inventory.

ExDAV manages a resource only when the locally recorded target href, expected
UID, and a strict ``X-EXDAV-MANAGED:TRUE`` marker all agree. Unknown marked
resources and unmarked occupants are never adopted, overwritten, or deleted.
Absence authorizes deletion only after complete source and destination reads.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote

from .dav import InventoryResult
from .ical import extract_management
from .models import (
    DesiredResource,
    LocalEvent,
    Operation,
    OperationAction,
    OperationStatus,
    Plan,
    RemoteResource,
    new_uuid,
)
from .profiles import get_profile
from .state import StateStore


@dataclass(frozen=True, slots=True)
class PlanInputs:
    events: dict[str, LocalEvent]
    desired: dict[str, DesiredResource]
    inventory: InventoryResult
    source_complete: bool
    source_stable: bool = True


class Planner:
    def __init__(self, store: StateStore, collection_href: str) -> None:
        self._store = store
        self._collection = collection_href.rstrip("/")
        binding = store.get_binding()
        self._absence_precondition_enforced = bool(
            binding and get_profile(binding.caldav_type).honours_if_none_match
        )

    def plan(self, inputs: PlanInputs) -> Plan:
        plan = Plan()
        if not inputs.source_stable:
            plan.notes.append("all mutations suppressed: Exchange revision fence was unstable")
            return plan

        inventory = inputs.inventory
        by_href = {resource.href: resource for resource in inventory.resources}
        deletes_allowed = inputs.source_complete and inventory.complete
        if not deletes_allowed:
            reasons = []
            if not inputs.source_complete:
                reasons.append("incomplete Exchange read")
            if not inventory.complete:
                reasons.append("incomplete CalDAV inventory")
            plan.notes.append("deletes suppressed: " + ", ".join(reasons))

        for event in inputs.events.values():
            desired = inputs.desired.get(event.event_uuid)
            target = event.canonical_href or (
                self._href_for(desired.href_basename) if desired is not None else None
            )
            remote = by_href.get(target) if target else None

            if self._should_publish(event, desired):
                assert desired is not None and target is not None
                if event.canonical_href is None:
                    plan.canonical_hrefs[event.event_uuid] = target
                self._plan_publish(plan, event, desired, target, remote, inventory.complete)
                continue

            if not event.tombstoned or not deletes_allowed or target is None or remote is None:
                continue
            if not self._manages(event, remote):
                plan.notes.append(
                    f"delete for {event.event_uuid} skipped: target is unmarked or changed"
                )
                continue
            plan.add(
                Operation(
                    operation_uuid=new_uuid(),
                    event_uuid=event.event_uuid,
                    action=OperationAction.DELETE,
                    href=target,
                    expected_etag=remote.etag,
                    digest=remote.digest,
                    uid=event.uid,
                )
            )

        unknown_marked = sum(
            resource.managed
            and not any(
                event.canonical_href == resource.href and event.uid == resource.uid
                for event in inputs.events.values()
            )
            for resource in inventory.resources
        )
        if unknown_marked:
            plan.notes.append(
                f"{unknown_marked} marked destination resource(s) are unknown to local state; "
                "left untouched"
            )
        return plan

    @staticmethod
    def _should_publish(event: LocalEvent, desired: DesiredResource | None) -> bool:
        return (
            not event.tombstoned
            and desired is not None
        )

    def _plan_publish(
        self,
        plan: Plan,
        event: LocalEvent,
        desired: DesiredResource,
        target: str,
        remote: RemoteResource | None,
        inventory_complete: bool,
    ) -> None:
        managed, uid = extract_management(desired.ics)
        if not managed or uid != event.uid or desired.uid != event.uid:
            self._block(plan, event, desired, target, "desired resource lacks its marker or UID")
            return

        if remote is not None:
            if not self._manages(event, remote):
                self._block(
                    plan,
                    event,
                    desired,
                    target,
                    "target href is occupied by an unmarked or different resource",
                    remote,
                )
                return
            if remote.digest != desired.digest:
                plan.add(
                    Operation(
                        operation_uuid=new_uuid(),
                        event_uuid=event.event_uuid,
                        action=OperationAction.UPDATE,
                        href=target,
                        expected_etag=remote.etag,
                        payload=desired.ics,
                        digest=desired.digest,
                        uid=desired.uid,
                    )
                )
            return

        if not inventory_complete and not (
            self._absence_precondition_enforced and not event.published
        ):
            plan.notes.append(
                f"create for {event.event_uuid} deferred: destination inventory incomplete"
            )
            return
        plan.add(
            Operation(
                operation_uuid=new_uuid(),
                event_uuid=event.event_uuid,
                action=OperationAction.CREATE,
                href=target,
                payload=desired.ics,
                digest=desired.digest,
                uid=desired.uid,
            )
        )

    @staticmethod
    def _manages(event: LocalEvent, resource: RemoteResource) -> bool:
        return (
            bool(event.canonical_href)
            and resource.href == event.canonical_href
            and resource.managed
            and resource.uid == event.uid
        )

    @staticmethod
    def _block(
        plan: Plan,
        event: LocalEvent,
        desired: DesiredResource,
        target: str,
        reason: str,
        occupant: RemoteResource | None = None,
    ) -> None:
        plan.add(
            Operation(
                operation_uuid=new_uuid(),
                event_uuid=event.event_uuid,
                action=OperationAction.CREATE,
                href=target,
                expected_etag=None if occupant is None else occupant.etag,
                payload=desired.ics,
                digest=desired.digest,
                uid=desired.uid,
                last_error=f"replan-required: {reason}",
                status=OperationStatus.BLOCKED,
            )
        )

    def _href_for(self, basename: str) -> str:
        return f"{self._collection}/{quote(basename, safe='')}"
