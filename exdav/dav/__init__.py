"""CalDAV adapter public API.

python-caldav is used for discovery and transport, but mutations use the
low-level request path so ExDAV controls exact bytes and preconditions.
"""

from .common import ICAL_CONTENT_TYPE, InventoryResult
from .href import canonical_href, origin_of
from .mutations import MutationsMixin
from .transport import DAVClient


class CalDAVAdapter(MutationsMixin):
    """Discovery, inventory, and conditional writes against one calendar."""

__all__ = [
    "ICAL_CONTENT_TYPE",
    "CalDAVAdapter",
    "DAVClient",
    "InventoryResult",
    "canonical_href",
    "origin_of",
]
