"""Exact Exchange ItemId correlation.

An ItemId identifies one logical event. A new ItemId always receives a new
ExDAV UUID, even when it shares an iCalendar UID with an older item. Complete
source evidence alone may tombstone an ItemId that disappeared.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .models import (
    ChangeAction,
    EventType,
    LocalEvent,
    RenderStatus,
    SourceItem,
    StagedChange,
    new_uuid,
)
from .state import StateStore


@dataclass(slots=True)
class CorrelationResult:
    dirty: set[str] = field(default_factory=set)
    notes: list[str] = field(default_factory=list)


class IdentityResolver:
    def __init__(self, store: StateStore) -> None:
        self._store = store

    def correlate(
        self,
        *,
        current: dict[str, SourceItem],
        staged: list[StagedChange],
        source_complete: bool,
        refresh_all_series: bool = False,
    ) -> CorrelationResult:
        result = CorrelationResult()
        events = self._store.all_events()
        by_ews_id = {event.ews_id: event for event in events if event.ews_id}
        new_events: list[LocalEvent] = []

        for ews_id, item in current.items():
            event = by_ews_id.get(ews_id)
            if event is None:
                if not source_complete:
                    continue
                event = LocalEvent(
                    event_uuid=new_uuid(),
                    ews_id=ews_id,
                    source_uid=item.source_uid,
                    changekey=item.changekey,
                    event_type=item.event_type,
                    render_status=RenderStatus.PENDING,
                )
                self._store.upsert_event(event)
                new_events.append(event)
                result.dirty.add(event.event_uuid)
                continue

            dirty = (
                event.changekey != item.changekey
                or event.source_uid != item.source_uid
                or event.event_type != item.event_type
                or event.tombstoned
                or event.render_status is RenderStatus.PENDING
            )
            event.source_uid = item.source_uid
            event.changekey = item.changekey
            event.event_type = item.event_type
            if event.tombstoned:
                event.tombstoned = False
                self._store.cancel_pending_deletes(event.event_uuid)
            if dirty:
                event.render_status = RenderStatus.PENDING
                event.render_error = None
                result.dirty.add(event.event_uuid)
            self._store.upsert_event(event)

        missing = [
            event
            for event in events
            if not event.tombstoned and event.ews_id and event.ews_id not in current
        ]
        if source_complete:
            new_by_uid: dict[str, list[LocalEvent]] = {}
            missing_by_uid: dict[str, list[LocalEvent]] = {}
            for event in new_events:
                if event.source_uid is not None and event.source_uid != "":
                    new_by_uid.setdefault(event.source_uid, []).append(event)
            for event in missing:
                if event.source_uid is not None and event.source_uid != "":
                    missing_by_uid.setdefault(event.source_uid, []).append(event)
            for source_uid, replacements in new_by_uid.items():
                predecessors = missing_by_uid.get(source_uid, [])
                if len(replacements) == 1 and len(predecessors) == 1:
                    replacement = replacements[0]
                    predecessor = predecessors[0]
                    self._store.record_replacement(
                        replacement.event_uuid, predecessor.event_uuid
                    )
                    replacement.replaces_event_uuid = predecessor.event_uuid

            for event in missing:
                event.tombstoned = True
                event.render_status = RenderStatus.OK
                event.render_error = None
                self._store.delete_desired(event.event_uuid)
                self._store.upsert_event(event)
        elif missing:
            result.notes.append(
                f"{len(missing)} source events unseen; deletion suppressed because the "
                "source read was incomplete"
            )

        for change in staged:
            owner = self._resolve_event_uuid(change.ews_id)
            if owner is None:
                continue
            event = self._store.get_event(owner)
            if event is None:
                continue
            if change.action is ChangeAction.DELETE and event.ews_id in current:
                self._mark_dirty(event, result)
            elif change.action is not ChangeAction.DELETE:
                self._mark_dirty(event, result)

        if refresh_all_series:
            for event in self._store.all_events(include_tombstoned=False):
                if event.event_type is EventType.SERIES:
                    self._mark_dirty(event, result)
        return result

    def _mark_dirty(self, event: LocalEvent, result: CorrelationResult) -> None:
        result.dirty.add(event.event_uuid)
        if event.render_status is not RenderStatus.PENDING or event.render_error is not None:
            event.render_status = RenderStatus.PENDING
            event.render_error = None
            self._store.upsert_event(event)

    def _resolve_event_uuid(self, ews_id: str) -> str | None:
        event = self._store.get_event_by_ews_id(ews_id)
        return event.event_uuid if event is not None else self._store.resolve_alias(ews_id)

    def register_occurrence_aliases(self, event_uuid: str, occurrence_ids: tuple[str, ...]) -> None:
        for occurrence_id in occurrence_ids:
            if occurrence_id:
                self._store.add_alias(occurrence_id, event_uuid)
