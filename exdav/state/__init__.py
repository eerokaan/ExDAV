"""SQLite state store public API."""

from __future__ import annotations

from .binding import BindingMixin
from .events import EventsMixin
from .logs import LogsMixin
from .outbox import OutboxMixin
from .remote import RemoteMixin
from .rows import from_iso_datetime, to_iso, utcnow
from .runs import RunsMixin
from .schema import SCHEMA_VERSION


class StateStore(
    LogsMixin,
    OutboxMixin,
    RemoteMixin,
    EventsMixin,
    RunsMixin,
    BindingMixin,
):
    """Composed façade over one connection and one transaction owner."""


__all__ = [
    "SCHEMA_VERSION",
    "StateStore",
    "from_iso_datetime",
    "to_iso",
    "utcnow",
]
