"""Typed domain models.

These are the only calendar objects the planner and state
store see. In particular no exchangelib ``Item`` and no caldav ``Event`` ever
crosses this boundary, which is what makes the read-only Exchange guarantee
checkable: nothing outside :mod:`exdav.ews` holds an object with a
``save()`` method.
"""

from __future__ import annotations

import datetime as dt
import enum
import uuid
from dataclasses import dataclass, field


class ChangeAction(enum.StrEnum):
    """A change reported by the Exchange delta pass."""

    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"


class EventType(enum.StrEnum):
    """The shape of a logical source event.

    Occurrences and exceptions are never logical events of their own; they are
    resolved to their recurring master before reaching this layer.
    """

    SINGLE = "single"
    SERIES = "series"


class RenderStatus(enum.StrEnum):
    PENDING = "pending"
    OK = "ok"
    BLOCKED = "blocked"


class OperationAction(enum.StrEnum):
    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"


class OperationStatus(enum.StrEnum):
    PENDING = "pending"
    BLOCKED = "blocked"


class RunMode(enum.StrEnum):
    SYNC = "sync"
    DRY_RUN = "dry-run"


class RunStatus(enum.StrEnum):
    RUNNING = "running"
    #: A dry run completed all reads, rendering and planning successfully.
    PLANNED = "planned"
    SUCCESS = "success"
    INCOMPLETE = "incomplete"
    BLOCKED = "blocked"
    FAILED = "failed"


def new_uuid() -> str:
    return str(uuid.uuid4())


def caldav_uid(event_uuid: str) -> str:
    """Return the immutable CalDAV UID for a local event."""
    return f"{event_uuid}@exdav"


def caldav_href_basename(event_uuid: str) -> str:
    return f"{event_uuid}.ics"


@dataclass(frozen=True, slots=True)
class StagedChange:
    """One ordered entry from the Exchange delta pass."""

    action: ChangeAction
    ews_id: str
    changekey: str | None = None


@dataclass(frozen=True, slots=True)
class SourceItem:
    """One current Exchange master or single, as seen by the inventory pass.

    Deliberately identity-only: this is read for every item on every run.
    Bodies, times, and recurrence detail are fetched only for items that need
    rendering.
    """

    ews_id: str
    changekey: str | None
    source_uid: str | None
    event_type: EventType

@dataclass(frozen=True, slots=True)
class OccurrenceDetail:
    """A modified occurrence of a recurring series."""

    ews_id: str | None
    changekey: str | None
    original_start: dt.datetime | None
    start: dt.datetime | None
    end: dt.datetime | None


@dataclass(frozen=True, slots=True)
class SourceDetail:
    """Everything needed to render one logical event.

    ``mime_content`` is the preferred rendering skeleton because Exchange has
    already translated its proprietary recurrence model into iCalendar. The
    structured fields are used to validate and repair it, and as the fallback
    renderer for non-recurring items whose MIME is missing.
    """

    ews_id: str
    changekey: str | None
    source_uid: str | None
    mime_content: bytes | None
    subject: str | None
    body_text: str | None
    location: str | None
    categories: tuple[str, ...]
    sensitivity: str | None
    free_busy_status: str | None
    is_all_day: bool
    is_cancelled: bool
    start: dt.datetime | dt.date | None
    end: dt.datetime | dt.date | None
    start_timezone: str | None
    end_timezone: str | None
    created: dt.datetime | None
    last_modified: dt.datetime | None
    sequence: int | None
    is_recurring: bool
    #: Canonical RFC 5545 rule translated from Exchange's structured
    #: recurrence. ``None`` on a recurring item means that the structured
    #: pattern could not be represented faithfully and must not be guessed.
    recurrence_rrule: str | None = None
    modified_occurrences: tuple[OccurrenceDetail, ...] = ()
    deleted_occurrence_starts: tuple[dt.datetime, ...] = ()
    #: EWS IDs of modified occurrences, retained as aliases so that a later
    #: delta change on an exception resolves to this series.
    occurrence_ews_ids: tuple[str, ...] = ()


@dataclass(slots=True)
class LocalEvent:
    """A logical source event and its stable destination identity.

    ``event_uuid`` is generated locally before anything else and never changes.
    Everything the destination sees (UID, href) derives from it. Exchange
    A new Exchange ItemId is deliberately a distinct local event.
    """

    event_uuid: str
    ews_id: str
    source_uid: str | None
    changekey: str | None
    event_type: EventType
    #: Set when Exchange no longer has the item at all.
    tombstoned: bool = False
    render_status: RenderStatus = RenderStatus.PENDING
    render_error: str | None = None
    #: True once a resource for this event exists in the destination.
    published: bool = False
    #: The write-once CalDAV target selected for this event.
    canonical_href: str | None = None
    #: The prior event whose delete waits for this event to publish. This is
    #: ordering metadata only and never transfers source or destination identity.
    replaces_event_uuid: str | None = None

    @property
    def uid(self) -> str:
        return caldav_uid(self.event_uuid)

    @property
    def href_basename(self) -> str:
        return caldav_href_basename(self.event_uuid)


@dataclass(frozen=True, slots=True)
class DesiredResource:
    """The complete iCalendar representation ExDAV wants the server to hold."""

    event_uuid: str
    uid: str
    href_basename: str
    digest: str
    ics: bytes


@dataclass(frozen=True, slots=True)
class RemoteResource:
    """One VEVENT resource observed in the destination calendar."""

    href: str
    etag: str | None
    uid: str | None
    #: A strict X-EXDAV-MANAGED:TRUE marker was found on the master VEVENT.
    managed: bool
    #: Assigned only by local state when href and UID match a known event.
    event_uuid: str | None
    #: None for UID-only occupancy that is valid but cannot be managed safely.
    digest: str | None
@dataclass(slots=True)
class Operation:
    """A durable CalDAV mutation.

    Operations are persisted before execution and acknowledged individually, so
    a crash at any point leaves either a replayable operation or a recorded
    result, never a silent loss.
    """

    operation_uuid: str
    event_uuid: str
    action: OperationAction
    href: str
    expected_etag: str | None = None
    payload: bytes | None = None
    digest: str | None = None
    uid: str | None = None
    attempts: int = 0
    last_error: str | None = None
    status: OperationStatus = OperationStatus.PENDING

    @property
    def is_upsert(self) -> bool:
        return self.action in (OperationAction.CREATE, OperationAction.UPDATE)


@dataclass(slots=True)
class RunCounters:
    """Per-run tallies, reported by ``status`` and the end-of-run summary."""

    staged_changes: int = 0
    source_items: int = 0
    rendered: int = 0
    blocked: int = 0
    creates: int = 0
    updates: int = 0
    deletes: int = 0
    executed: int = 0
    failed: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "staged_changes": self.staged_changes,
            "source_items": self.source_items,
            "rendered": self.rendered,
            "blocked": self.blocked,
            "creates": self.creates,
            "updates": self.updates,
            "deletes": self.deletes,
            "executed": self.executed,
            "failed": self.failed,
        }


@dataclass(slots=True)
class JobBinding:
    """The identity of the sync job a database belongs to.

    A change to any of these fields means the database describes a different
    job. ExDAV refuses to continue rather than risk mutating resources it
    cannot prove it owns.
    """

    exchange_server: str
    exchange_account: str
    exchange_folder_id: str
    caldav_type: str
    #: scheme://host:port of the destination. Stored separately because the
    #: collection path alone is not unique across servers: the same path on a
    #: different host would otherwise pass binding validation and let ExDAV
    #: reuse another server's ownership state.
    caldav_origin: str
    caldav_href: str

    def mismatches(self, other: JobBinding) -> list[str]:
        fields = (
            "exchange_server",
            "exchange_account",
            "exchange_folder_id",
            "caldav_type",
            "caldav_origin",
            "caldav_href",
        )
        return [f for f in fields if getattr(self, f) != getattr(other, f)]


@dataclass(slots=True)
class Plan:
    """The outcome of comparing desired and remote state."""

    operations: list[Operation] = field(default_factory=list)
    #: Canonical href decisions made from a complete destination inventory.
    #: The runner persists these in the same transaction as the inventory and
    #: outbox, rather than letting planning mutate durable state piecemeal.
    canonical_hrefs: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def add(self, operation: Operation) -> None:
        self.operations.append(operation)
