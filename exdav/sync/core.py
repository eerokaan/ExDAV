"""Composed Runner façade and lifecycle behavior."""

from __future__ import annotations

import datetime as dt
import random

from ..dav import CalDAVAdapter
from ..config import Config
from ..errors import BindingError, ConfigError
from ..ews import ExchangeReader
from ..logging import get_logger
from ..models import JobBinding, OperationStatus, RenderStatus, RunCounters, RunStatus
from ..profiles import get_profile
from ..state import StateStore, utcnow
from ..ical import tzdata_version
from .common import RunOutcome, _DryRunComplete
from .phases import PhaseMixin, _FinalRevisionRejected
from .ports import CalDAVDestination, ExchangeSource

log = get_logger("runner")


class Runner(PhaseMixin):
    """Executes one synchronization cycle."""

    def __init__(
        self,
        config: Config,
        store: StateStore,
        *,
        dry_run: bool = False,
        clock: dt.datetime | None = None,
        rng: random.Random | None = None,
        fail_fast: bool = False,
        timeout_seconds: int | None = None,
        reader: ExchangeSource | None = None,
        adapter: CalDAVDestination | None = None,
    ) -> None:
        self._config = config
        self._store = store
        self._dry_run = dry_run
        self._now = clock or utcnow()
        self._rng = rng or random.Random()
        self._profile = get_profile(config.caldav.type)
        timeout_seconds = config.misc.timeout if timeout_seconds is None else timeout_seconds
        # Diagnostic runs must not retry for minutes on an unreachable host.
        self._reader = (
            reader
            if reader is not None
            else ExchangeReader(
                config.exchange,
                fail_fast=fail_fast,
                timeout_seconds=timeout_seconds,
            )
        )
        self._adapter = (
            adapter
            if adapter is not None
            else CalDAVAdapter(
                config.caldav,
                self._profile,
                timeout=timeout_seconds,
            )
        )
        self._counters = RunCounters()

    def run(self, run_id: str) -> RunOutcome:
        """Perform one cycle.

        A dry run executes every read, render and planning step inside a single
        transaction that is then rolled back, so it reports exactly what a real
        run would do without committing synchronization state. The CLI retains
        only its run record and operational logs; binding creation is exclusively
        an explicit ``init`` workflow.
        """
        if self._store.get_binding() is None:
            raise BindingError(
                "this database is not initialized; run 'python -m exdav init' deliberately "
                "before sync"
            )
        try:
            if not self._dry_run:
                return self._run_phases(run_id)
            with self._store.transaction():
                outcome = self._run_phases(run_id)
                raise _DryRunComplete(outcome)
        except _FinalRevisionRejected as rejected:
            # The sentinel reaches here only after the normal tentative
            # transaction, or the dry run's still-outer transaction, rolled back.
            outcome = rejected.outcome
            render_blocked = sum(
                event.render_status is RenderStatus.BLOCKED
                for event in self._store.all_events(include_tombstoned=False)
            )
            self._counters.blocked = render_blocked
            outcome.source_complete = False
            outcome.render_complete = False
            outcome.pending = self._store.count_operations(OperationStatus.PENDING)
            outcome.blocked = render_blocked + self._store.count_operations(
                OperationStatus.BLOCKED
            )
            outcome.status = RunStatus.INCOMPLETE
            return outcome
        except _DryRunComplete as finished:
            # Every synchronization phase update disappears with the simulated
            # state. The CLI-owned run row is finalized separately, without
            # pretending that synchronization state itself was committed.
            return finished.outcome

    def _discover_binding(self) -> JobBinding:
        """Resolve both endpoints without mutating either remote system."""
        self._reader.connect()
        self._adapter.connect()
        href = self._adapter.discover()

        if not self._adapter.check_supports_vevent():
            raise ConfigError(
                "the target CalDAV collection does not advertise VEVENT support"
            )

        return JobBinding(
            exchange_server=self._config.exchange.server.lower(),
            exchange_account=self._config.exchange.account.lower(),
            exchange_folder_id=self._reader.folder_id,
            caldav_type=self._config.caldav.type,
            caldav_origin=self._adapter.origin,
            caldav_href=href,
        )

    def initialize(self) -> tuple[JobBinding, bool]:
        """Deliberately create or verify this database's durable job binding.

        Discovery is read-only. A matching binding is an idempotent success;
        any endpoint drift fails closed without changing the existing binding.
        """
        resolved = self._discover_binding()
        existing = self._store.get_binding()
        if existing is None:
            with self._store.transaction():
                self._store.create_binding(resolved)
                self._store.set_tzdata_version(tzdata_version())
            log.info("initialized a new ExDAV job")
            return resolved, True

        mismatches = existing.mismatches(resolved)
        if mismatches:
            raise BindingError(
                "this database belongs to a different sync job (changed: "
                + ", ".join(mismatches)
                + "); restore the matching database or initialize a separate job"
            )
        return existing, False

    def _connect_and_bind(self) -> JobBinding:
        existing = self._store.get_binding()
        if existing is None:
            raise BindingError(
                "this database is not initialized; run 'python -m exdav init' deliberately "
                "before sync"
            )
        resolved = self._discover_binding()

        mismatches = existing.mismatches(resolved)
        if mismatches:
            raise BindingError(
                "this database belongs to a different sync job (changed: "
                + ", ".join(mismatches)
                + "); restore the matching database or initialize a separate job"
            )

        self._refresh_tzdata()
        return resolved

    def _refresh_tzdata(self) -> None:
        """Re-render live events when authoritative timezone rules change."""
        stored_tzdata = self._store.get_tzdata_version()
        current_tzdata = tzdata_version()
        if stored_tzdata == current_tzdata:
            return

        with self._store.transaction():
            affected = self._store.invalidate_all_renders()
            self._store.set_tzdata_version(current_tzdata)
        log.warning(f"authoritative tzdata changed; re-rendering {affected} live events")

    def close(self) -> None:
        """Release network resources held by the adapters."""
        try:
            self._adapter.close()
        finally:
            self._reader.close()
