"""Shared runner state, outcomes, constants, and ownership helpers."""

from __future__ import annotations

import datetime as dt
import random
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..errors import BlockedError
from ..models import (
    Operation,
    RemoteResource,
    RunCounters,
    RunStatus,
)
from ..ical import extract_management

if TYPE_CHECKING:
    from ..config import Config
    from ..models import JobBinding
    from ..profiles.base import ServerProfile
    from ..state import StateStore
    from .ports import CalDAVDestination, ExchangeSource


#: Backoff schedule for transient operation failures, in seconds.
_BACKOFF_BASE = 30
_BACKOFF_CAP = 3600
_BACKOFF_EXPONENT_CAP = 7
_MAX_OPERATION_ATTEMPTS = 8

#: One conditional conflict may be re-observed and retried in the same run.
#: A second conflict requires a fresh plan so a continuously changing
#: destination cannot monopolize the process.
_MAX_CONFLICT_RETRIES = 1

#: Maximum size of one complete master-plus-exceptions render unit. Requests
#: are independently bounded so a failed maximum-sized unit cannot consume the
#: opportunity to attempt later events.
_MAX_DETAIL_FETCH = 2000
_DETAIL_MASTER_BATCH = 50


@dataclass(slots=True)
class RunOutcome:
    status: RunStatus
    counters: RunCounters = field(default_factory=RunCounters)
    source_complete: bool = True
    render_complete: bool = True
    inventory_complete: bool = True
    notes: list[str] = field(default_factory=list)
    pending: int = 0
    blocked: int = 0


class _DryRunComplete(Exception):
    """Carries a finished dry-run result out through a rolled-back transaction."""

    def __init__(self, outcome: RunOutcome) -> None:
        super().__init__("dry run complete")
        self.outcome = outcome


class _ReplanRequiredError(BlockedError):
    """A runtime race that only a fresh inventory and plan may reopen."""


class RunnerContext:
    """Runtime state shared by the composed runner behavior modules."""

    _config: Config
    _store: StateStore
    _dry_run: bool
    _now: dt.datetime
    _rng: random.Random
    _profile: ServerProfile
    _reader: ExchangeSource
    _adapter: CalDAVDestination
    _counters: RunCounters

    def _connect_and_bind(self) -> JobBinding:
        """Core façade hook required by phase orchestration."""
        raise NotImplementedError

    def _manages(
        self, resource: RemoteResource, event_uuid: str | None, uid: str | None
    ) -> bool:
        if not event_uuid or not uid:
            return False
        event = self._store.get_event(event_uuid)
        return bool(
            event
            and event.canonical_href
            and resource.href == event.canonical_href
            and resource.managed
            and resource.uid == uid
        )

    def _operation_payload_is_managed(self, operation: Operation) -> bool:
        if operation.payload is None:
            return False
        managed, uid = extract_management(operation.payload)
        return managed and uid == operation.uid
