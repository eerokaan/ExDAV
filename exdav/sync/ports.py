"""Structural dependency ports consumed by the synchronization runner."""

from __future__ import annotations

from typing import Protocol

from ..dav import InventoryResult, WriteResult
from ..ews.common import DeltaResult, GenerationResult
from ..models import RemoteResource, SourceDetail


class ExchangeSource(Protocol):
    """Read-only Exchange operations required by ``Runner``."""

    @property
    def exchange_version(self) -> str: ...

    @property
    def folder_id(self) -> str: ...

    def connect(self) -> None: ...

    def stage_delta(self, token: str | None) -> DeltaResult: ...

    def full_generation(self) -> GenerationResult: ...

    def revision_fence(self, token: str) -> DeltaResult: ...

    def fetch_details(
        self, ews_ids: list[str]
    ) -> tuple[dict[str, SourceDetail], dict[str, Exception]]: ...

    def close(self) -> None: ...


class CalDAVDestination(Protocol):
    """CalDAV operations required by ``Runner``."""

    @property
    def origin(self) -> str: ...

    @property
    def calendar_href(self) -> str: ...

    def connect(self) -> None: ...

    def discover(self) -> str: ...

    def check_supports_vevent(self) -> bool: ...

    def inventory(self, *, max_resources: int | None = None) -> InventoryResult: ...

    def preflight_request(self) -> float: ...

    def observe(self, href: str) -> RemoteResource | None: ...

    def put(
        self,
        href: str,
        payload: bytes,
        *,
        if_match: str | None = None,
        if_none_match: bool = False,
    ) -> WriteResult: ...

    def delete(self, href: str, *, if_match: str | None = None) -> int: ...

    def confirm_absent(self, href: str) -> bool: ...

    def close(self) -> None: ...
