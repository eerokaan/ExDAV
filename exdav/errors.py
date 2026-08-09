"""Exception taxonomy and process exit codes.

Failures are classified rather than caught uniformly, because the classification
decides three separate things: whether the run may retry the operation later,
whether absence may be interpreted as a deletion, and which exit code the
process returns.
"""

from __future__ import annotations

import enum


class ExitCode(enum.IntEnum):
    """Process exit codes.

    ``sync`` returns SUCCESS only when the full reconciliation succeeded and no
    operation is left pending or blocked.
    """

    SUCCESS = 0
    BROKEN = 1
    RETRY = 2

    # Descriptive aliases keep internal call sites readable while exposing only
    # three process outcomes to operators.
    INTERNAL = BROKEN
    CONFIG = BROKEN
    BLOCKED = BROKEN
    LOCKED = RETRY
    INCOMPLETE = RETRY


class ExdavError(Exception):
    """Base class for every ExDAV-raised error."""


class ConfigError(ExdavError):
    """Configuration is missing, malformed or internally inconsistent."""


class BindingError(ConfigError):
    """Persisted job binding does not match the resolved source/destination.

    A binding mismatch means the database describes a different sync job than
    the one now configured. Continuing could delete or overwrite resources that
    belong to something else, so ExDAV fails closed and requires the matching
    database to be restored or a deliberately separate job to be initialized.
    """


class LockError(ExdavError):
    """The lock artifact is unsafe, inaccessible or otherwise unusable."""


class LockContentionError(LockError):
    """A live ExDAV process currently holds the database lock."""


class StateError(ExdavError):
    """The SQLite state store is unusable, corrupt or from a newer schema.

    State failures are operationally configuration failures, not retryable sync
    incompleteness, and therefore always map to exit code 1 at the CLI boundary.
    """


class TransientError(ExdavError):
    """A failure that is expected to succeed on a later attempt.

    Network errors, timeouts, HTTP 429 and 5xx. Operations failing this way stay
    in the outbox with a backoff and are retried, including on later runs.
    """


class RateLimitedError(TransientError):
    """A transient CalDAV throttle with optional server retry guidance."""

    def __init__(self, message: str, *, retry_after_seconds: float | None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class BlockedError(ExdavError):
    """A failure that will not resolve by retrying the same inputs.

    Malformed iCalendar, unmappable timezones and structurally irreparable
    recurrence. The prior remote representation is kept untouched, the item is
    recorded as blocked, and the run exits nonzero.
    """


class ExchangeError(ExdavError):
    """Exchange read failure that is neither clearly transient nor blocked."""


class CalDAVError(ExdavError):
    """CalDAV request failure that is neither clearly transient nor blocked."""


class PreconditionFailedError(CalDAVError):
    """A CalDAV HTTP 412 requires an ownership/ETag re-read and replanning.

    This is distinct from a generic permanent CalDAV failure so the runner can
    integrate a same-run conflict recovery path without treating the request as
    an authentication/configuration failure or blindly retrying the write.
    """


class DiscoveryError(ConfigError):
    """CalDAV discovery could not resolve exactly one usable target calendar."""


class UIDConflictError(CalDAVError):
    """The server rejected a create because the UID is already in use."""
