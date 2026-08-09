"""Bounded SyncFolderItems generation and ordered delta handling."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from exchangelib.errors import ErrorInvalidSyncStateData
from exchangelib.items import ID_ONLY
from exchangelib.items import CalendarItem as CalendarItemModel

from ..errors import ExchangeError
from ..logging import get_logger
from ..models import ChangeAction, EventType, SourceItem, StagedChange
from .client import SyncFolderItems, _DeadlineFaultTolerance
from .common import (
    EWS_EXCEPTION,
    EWS_OCCURRENCE,
    EWS_RECURRING_MASTER,
    EWS_SINGLE,
    DeltaResult,
    GenerationResult,
    OccurrenceRef,
    _SyncDeadlineReached,
    _SyncResult,
)
from .fields import INVENTORY_FIELDS

log = get_logger("exchange")


class SyncMixin:
    """Sync inventory and delta methods mixed into the reader façade."""

    _acct: Any
    _fldr: Any
    _max_changes_returned: int
    _max_sync_pages: int
    _max_sync_entries: int
    _max_sync_elapsed_seconds: float
    _timeout_seconds: int
    _supported_fields: Callable[[tuple[str, ...] | list[str]], list[str]]
    resolve_master_ids: Any

    def _sync_items(self, sync_state: str | None) -> _SyncResult:
        """Read SyncFolderItems pages without the 5.6 generator stall bug.

        ``FolderCollection.sync_items()`` stops when a server repeats a state,
        even when ``IncludesLastItemInRange`` is false. That condition is not
        completion. Calling the pinned service directly exposes both response
        values, so a repeated state can fail closed.
        """
        folder = self._fldr
        inventory_fields = self._supported_fields(INVENTORY_FIELDS)
        for field_name in inventory_fields:
            folder.validate_item_field(field=field_name, version=self._acct.version)
        additional_fields = {
            field_path
            for field_path in folder.normalize_fields(fields=inventory_fields)
            if not field_path.field.is_attribute
        }

        current_state = sync_state
        seen_state_digests = {_sync_state_digest(current_state)}
        entries: list[object] = []
        pages = 0
        started = time.monotonic()
        deadline = started + self._max_sync_elapsed_seconds
        service = SyncFolderItems(
            account=self._acct,
            deadline=deadline,
            timeout_ceiling=float(self._timeout_seconds),
        )
        retry_policy = getattr(getattr(self._acct, "protocol", None), "retry_policy", None)
        if isinstance(retry_policy, _DeadlineFaultTolerance):
            retry_policy.arm(deadline)

        try:
            while True:
                if pages >= self._max_sync_pages:
                    return _SyncResult(
                        entries=entries,
                        token=None,
                        complete=False,
                        error="SyncFolderItems page/request limit reached",
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return _SyncResult(
                        entries=entries,
                        token=None,
                        complete=False,
                        error="SyncFolderItems elapsed-time limit reached",
                    )

                # requests accepts a float timeout. The service repeats this
                # clamp immediately before each internal HTTP retry, while
                # _DeadlineFaultTolerance prevents a server-directed sleep from
                # crossing the same monotonic deadline.
                service.timeout = min(float(self._timeout_seconds), remaining)
                page: list[object] = []
                try:
                    response = service.call(
                        folder=folder,
                        shape=ID_ONLY,
                        additional_fields=additional_fields,
                        sync_state=current_state,
                        ignore=None,
                        max_changes_returned=self._max_changes_returned,
                        sync_scope=None,
                    )
                    pages += 1
                    for entry in response:
                        # exchangelib buffers and parses a non-streaming SOAP
                        # response before yielding its first entry. Python cannot
                        # safely preempt that CPU decoding without a worker or a
                        # process-global signal, so decoding may overrun the
                        # socket deadline. Check at every yielded entry and never
                        # continue page work or start another request afterward.
                        if time.monotonic() >= deadline:
                            return _SyncResult(
                                entries=entries + page,
                                token=None,
                                complete=False,
                                error="SyncFolderItems elapsed-time limit reached",
                            )
                        if isinstance(entry, ErrorInvalidSyncStateData):
                            raise entry
                        if len(entries) + len(page) >= self._max_sync_entries:
                            return _SyncResult(
                                entries=entries + page,
                                token=None,
                                complete=False,
                                error="SyncFolderItems entry limit reached",
                            )
                        page.append(entry)
                except _SyncDeadlineReached:
                    return _SyncResult(
                        entries=entries + page,
                        token=None,
                        complete=False,
                        error="SyncFolderItems elapsed-time limit reached",
                    )
                entries.extend(page)

                if time.monotonic() >= deadline:
                    return _SyncResult(
                        entries=entries,
                        token=None,
                        complete=False,
                        error="SyncFolderItems elapsed-time limit reached",
                    )

                next_state = service.sync_state
                if service.includes_last_item_in_range is True:
                    if not next_state:
                        return _SyncResult(
                            entries=entries,
                            token=None,
                            complete=False,
                            error="final SyncFolderItems page had no sync state",
                        )
                    return _SyncResult(entries=entries, token=next_state, complete=True)
                if service.includes_last_item_in_range is not False:
                    return _SyncResult(
                        entries=entries,
                        token=None,
                        complete=False,
                        error="SyncFolderItems omitted IncludesLastItemInRange",
                    )
                next_state_digest = _sync_state_digest(next_state)
                if not next_state or next_state_digest in seen_state_digests:
                    return _SyncResult(
                        entries=entries,
                        token=None,
                        complete=False,
                        error="sync state repeated before IncludesLastItemInRange",
                    )
                seen_state_digests.add(next_state_digest)
                current_state = next_state
        finally:
            if isinstance(retry_policy, _DeadlineFaultTolerance):
                retry_policy.arm(None)

    def stage_delta(self, token: str | None) -> DeltaResult:
        """Consume the ordered change list from ``token``."""
        result = DeltaResult(token=token)
        if not token:
            # No saved token: there is nothing to replay, and the tokenless
            # generation will produce a usable one.
            result.complete = True
            return result

        try:
            sync = self._sync_items(token)
            if not sync.complete:
                log.error(f"delta paging did not complete: {sync.error}")
                return result

            occurrence_refs: dict[str, OccurrenceRef] = {}
            optional_delete_refs: dict[str, OccurrenceRef] = {}
            standalone_ids: set[str] = set()
            for entry in sync.entries:
                if isinstance(entry, Exception):
                    log.error(
                        f"unreadable entry in the Exchange delta ({type(entry).__name__}); "
                        "delta is incomplete"
                    )
                    result.changes.clear()
                    return result
                if not isinstance(entry, tuple) or len(entry) != 2:
                    log.error("malformed entry in the Exchange delta; delta is incomplete")
                    result.changes.clear()
                    return result
                change_type, payload = entry
                staged = self._stage_one(change_type, payload)
                if staged is not None:
                    result.changes.append(staged)
                    if isinstance(payload, CalendarItemModel) and payload.type in (
                        EWS_OCCURRENCE,
                        EWS_EXCEPTION,
                    ):
                        occurrence_refs[staged.ews_id] = OccurrenceRef(
                            ews_id=staged.ews_id,
                            changekey=staged.changekey,
                            item_type=payload.type,
                        )
                    elif isinstance(payload, CalendarItemModel):
                        standalone_ids.add(staged.ews_id)
                    elif staged.action is ChangeAction.DELETE:
                        # A delete has no type. Probe it opportunistically: EWS
                        # resolves an occurrence ID to its surviving master, but
                        # an ordinary deleted item simply returns an item error.
                        optional_delete_refs[staged.ews_id] = OccurrenceRef(
                            ews_id=staged.ews_id,
                            changekey=staged.changekey,
                            item_type=EWS_EXCEPTION,
                        )

            probes = list(occurrence_refs.values()) + list(optional_delete_refs.values())
            resolved = self.resolve_master_ids(probes)
            if any(ews_id not in resolved for ews_id in occurrence_refs):
                log.error(
                    "an Exchange occurrence delta could not be resolved to its recurring master; "
                    "delta is incomplete"
                )
                return result
            if resolved:
                result.changes = [
                    replace(change, ews_id=resolved.get(change.ews_id, change.ews_id))
                    for change in result.changes
                ]
            result.unresolved_ids = (
                set(optional_delete_refs) - set(resolved) - standalone_ids
            )
        except ErrorInvalidSyncStateData:
            # The server rejected our token. Discard only this pass; the
            # tokenless generation still gives a complete, correct picture.
            log.warning("Exchange rejected the stored delta token; falling back to a full read")
            result.invalid_state = True
            result.changes.clear()
            result.token = None
            return result
        except Exception as exc:
            log.warning("delta pass failed; keeping the previous token", exc_info=exc)
            result.changes.clear()
            result.complete = False
            return result

        result.token = sync.token
        result.complete = True
        log.debug(f"staged {len(result.changes)} Exchange changes")
        return result

    def _stage_one(
        self, change_type: str, payload: object
    ) -> StagedChange | None:
        if change_type == "read_flag_change":
            # Read state is not synchronized and is not a calendar change.
            return None

        if change_type == ChangeAction.DELETE:
            # Deletes carry only an ItemId; there is no item body to inspect.
            item_id = payload
            ews_id = getattr(item_id, "id", None)
            if not ews_id:
                raise ExchangeError("Exchange returned a delete change without an item ID")
            return StagedChange(
                action=ChangeAction.DELETE,
                ews_id=str(ews_id),
                changekey=getattr(item_id, "changekey", None),
            )

        if not isinstance(payload, CalendarItemModel):
            # A non-calendar item in a calendar folder is not an event that was
            # deleted; ignoring it is correct, treating it as absent is not.
            log.debug("ignoring non-calendar item in delta pass")
            return None

        try:
            action = ChangeAction(change_type)
        except ValueError:
            return None

        if not payload.id:
            raise ExchangeError("Exchange returned a calendar change without an item ID")

        return StagedChange(
            action=action,
            ews_id=str(payload.id),
            changekey=payload.changekey,
        )

    def full_generation(self) -> GenerationResult:
        """Enumerate every current master/single and obtain a fresh token."""
        result = GenerationResult()
        seen: dict[str, SourceItem] = {}
        occurrence_refs: dict[str, OccurrenceRef] = {}
        try:
            sync = self._sync_items(None)
            if not sync.complete:
                log.error("full Exchange enumeration stalled; deletes suppressed")
                return result
            for entry in sync.entries:
                if isinstance(entry, Exception):
                    payload = entry
                    change_type = ""
                elif isinstance(entry, tuple) and len(entry) == 2:
                    change_type, payload = entry
                else:
                    result.items = seen
                    log.error("malformed entry in the Exchange enumeration")
                    return result
                if change_type == "read_flag_change":
                    continue
                if change_type == ChangeAction.DELETE:
                    result.items = seen
                    log.warning(
                        "full Exchange enumeration contained a delete; "
                        "source revision is incomplete"
                    )
                    return result
                if isinstance(payload, Exception):
                    # An entry we could not read is an item we cannot prove
                    # exists or not. Marking the generation complete anyway
                    # would let it be tombstoned and deleted from CalDAV.
                    log.error(
                        f"unreadable entry in the Exchange enumeration "
                        f"({type(payload).__name__}); generation is incomplete"
                    )
                    result.items = seen
                    result.complete = False
                    return result
                if not isinstance(payload, CalendarItemModel):
                    continue
                item_type = payload.type or EWS_SINGLE
                if item_type in (EWS_OCCURRENCE, EWS_EXCEPTION):
                    if not payload.id:
                        result.items = seen
                        return result
                    occurrence_refs[str(payload.id)] = OccurrenceRef(
                        ews_id=str(payload.id),
                        changekey=payload.changekey,
                        item_type=item_type,
                    )
                    continue
                item = self._to_source_item(payload)
                if item is not None:
                    seen[item.ews_id] = item
        except Exception as exc:
            # An incomplete generation must not be used for absence decisions.
            result.items = seen
            result.complete = False
            log.error("full Exchange enumeration failed; deletes suppressed", exc_info=exc)
            return result

        resolved = self.resolve_master_ids(list(occurrence_refs.values()))
        unresolved = set(occurrence_refs) - set(resolved)
        missing_masters = set(resolved.values()) - set(seen)
        if unresolved or missing_masters:
            result.items = seen
            log.error(
                f"full Exchange enumeration had {len(unresolved)} unresolved occurrences and "
                f"{len(missing_masters)} missing masters; token retained"
            )
            return result

        result.items = seen
        result.token = sync.token
        result.complete = True
        log.debug(f"enumerated {len(seen)} current Exchange items")
        return result

    def _to_source_item(self, item: CalendarItemModel) -> SourceItem | None:
        ews_id = item.id
        if not ews_id:
            raise ExchangeError("Exchange enumeration returned a calendar item without an ID")
        item_type = item.type or EWS_SINGLE
        if item_type in (EWS_OCCURRENCE, EWS_EXCEPTION):
            # Occurrences are not independent logical events. They are folded
            # into their master by the identity layer.
            return None
        event_type = (
            EventType.SERIES if item_type == EWS_RECURRING_MASTER else EventType.SINGLE
        )
        return SourceItem(
            ews_id=str(ews_id),
            changekey=item.changekey,
            source_uid=item.uid,
            event_type=event_type,
        )

    def revision_fence(self, token: str) -> DeltaResult:
        """Detect source changes made after a tokenless generation snapshot."""
        return self.stage_delta(token)


def _sync_state_digest(value: str | None) -> bytes:
    """Retain fixed-size repetition evidence instead of arbitrary server tokens."""
    encoded = b"\x00" if value is None else b"\x01" + value.encode("utf-8")
    return hashlib.sha256(encoded).digest()
