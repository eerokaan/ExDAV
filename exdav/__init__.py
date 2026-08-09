"""ExDAV: one-way Microsoft Exchange to CalDAV calendar synchronization.

Exchange is authoritative and is never written to. Each run converges one
CalDAV calendar toward the mailbox's default Exchange calendar.
"""

__version__ = "1.0.0"

DIGEST_VERSION = 1

__all__ = ["DIGEST_VERSION", "__version__"]
