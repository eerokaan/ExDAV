"""Read-only Exchange reader façade composed from cohesive behavior mixins."""

from __future__ import annotations

from exchangelib import Account

from ..config import ExchangeConfig
from .client import ConnectionMixin
from .common import (
    DEFAULT_MAX_SYNC_ELAPSED_SECONDS,
    DEFAULT_MAX_SYNC_ENTRIES,
    DEFAULT_MAX_SYNC_PAGES,
)
from .details import DetailMixin
from .sync import SyncMixin
from .view import ViewMixin


class ExchangeReader(SyncMixin, DetailMixin, ViewMixin, ConnectionMixin):
    """Read-only access to one mailbox's default calendar."""

    def __init__(
        self,
        config: ExchangeConfig,
        *,
        max_changes_returned: int = 200,
        chunk_size: int = 50,
        # Long enough to ride out a brief outage or a throttling burst, short
        # enough that a scheduled run fails and exits rather than overlapping
        # the next one.
        max_wait_seconds: int = 120,
        fail_fast: bool = False,
        timeout_seconds: int = 60,
        max_sync_pages: int = DEFAULT_MAX_SYNC_PAGES,
        max_sync_entries: int = DEFAULT_MAX_SYNC_ENTRIES,
        max_sync_elapsed_seconds: float = DEFAULT_MAX_SYNC_ELAPSED_SECONDS,
    ) -> None:
        if max_sync_pages <= 0:
            raise ValueError("max_sync_pages must be positive")
        if max_sync_entries <= 0:
            raise ValueError("max_sync_entries must be positive")
        if max_sync_elapsed_seconds <= 0:
            raise ValueError("max_sync_elapsed_seconds must be positive")
        self._config = config
        self._max_changes_returned = max_changes_returned
        self._chunk_size = chunk_size
        self._max_wait_seconds = max_wait_seconds
        #: Diagnostics use fail-fast so that an unreachable server is reported
        #: immediately instead of being retried for minutes.
        self._fail_fast = fail_fast
        self._timeout_seconds = timeout_seconds
        self._max_sync_pages = max_sync_pages
        self._max_sync_entries = max_sync_entries
        self._max_sync_elapsed_seconds = max_sync_elapsed_seconds
        self._account: Account | None = None
        self._folder = None
