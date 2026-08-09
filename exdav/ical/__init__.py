"""Exchange to iCalendar transformation and semantic comparison.

Exchange MIME supplies recurrence and timezone structure, but output is rebuilt
from a strict whitelist so scheduling data is never forwarded to CalDAV.
"""

from __future__ import annotations

from .. import __version__
from .common import (
    MANAGED_PROPERTY,
    PRODID,
    SOGO_NOTIFICATION_PROPERTY,
    SOURCE_UID_PROPERTY,
    RenderResult,
    clean_text,
)
from .render import Renderer
from .semantic import extract_management, semantic_digest, semantic_projection
from .timezone import standard_vtimezone, tzdata_version

__all__ = [
    "MANAGED_PROPERTY",
    "PRODID",
    "RenderResult",
    "Renderer",
    "SOGO_NOTIFICATION_PROPERTY",
    "SOURCE_UID_PROPERTY",
    "__version__",
    "clean_text",
    "extract_management",
    "semantic_digest",
    "semantic_projection",
    "standard_vtimezone",
    "tzdata_version",
]
