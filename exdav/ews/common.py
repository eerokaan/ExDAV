"""Shared Exchange result types, budgets, and error classification."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field

from exchangelib import errors as ews_errors
from exchangelib.errors import (
    ErrorAccessDenied,
    ErrorFolderNotFound,
    ErrorItemNotFound,
    ErrorNonExistentMailbox,
    ErrorServerBusy,
    ErrorTimeoutExpired,
    RateLimitError,
    ResponseMessageError,
    TransportError,
    UnauthorizedError,
)

from ..errors import ExchangeError, TransientError
from ..models import SourceItem, StagedChange

# The runner applies the same numerical budget separately to master admission
# and recurrence completion. Applying it again here also bounds each concrete
# EWS detail request when a caller supplies duplicate or adversarial IDs.
MAX_DETAIL_IDS = 2000

# A tokenless generation of a large mailbox can legitimately take thousands of
# 200-entry pages. These ceilings are deliberately generous while still making
# a malfunctioning server response finite in requests, retained entries, and
# wall-clock time. Constructor overrides keep focused deployments and tests
# configurable without expanding the public configuration surface.
DEFAULT_MAX_SYNC_PAGES = 10_000
DEFAULT_MAX_SYNC_ENTRIES = 1_000_000
DEFAULT_MAX_SYNC_ELAPSED_SECONDS = 15 * 60

EWS_SINGLE = "Single"
EWS_OCCURRENCE = "Occurrence"
EWS_EXCEPTION = "Exception"
EWS_RECURRING_MASTER = "RecurringMaster"


class _SyncDeadlineReached(TimeoutError):
    """The run-wide SyncFolderItems monotonic deadline was reached."""


@dataclass(slots=True)
class DeltaResult:
    """Outcome of the ordered delta pass."""

    changes: list[StagedChange] = field(default_factory=list)
    token: str | None = None
    #: The saved token was rejected; only the tokenless generation is usable.
    invalid_state: bool = False
    #: The pass ran to completion, so ``token`` may be committed.
    complete: bool = False
    #: Delete entries have no item type. IDs that could not be attributed by
    #: EWS are resolved against durable aliases by the runner; an ID still
    #: unresolved there makes the source evidence incomplete.
    unresolved_ids: set[str] = field(default_factory=set)


@dataclass(slots=True)
class GenerationResult:
    """Outcome of the tokenless full enumeration."""

    items: dict[str, SourceItem] = field(default_factory=dict)
    token: str | None = None
    #: Absence may only be treated as deletion when this is True.
    complete: bool = False


@dataclass(frozen=True, slots=True)
class OccurrenceRef:
    """One occurrence that must be attributed to its recurring master."""

    ews_id: str
    changekey: str | None
    item_type: str


@dataclass(slots=True)
class _SyncResult:
    """Internal result of explicit SyncFolderItems page consumption."""

    entries: list[object] = field(default_factory=list)
    token: str | None = None
    complete: bool = False
    error: str | None = None


#: Explicit EWS failures that indicate a retryable transport or server-side
#: condition. All other ResponseMessageError subclasses are permanent request,
#: account, access, property, or item-data failures. This ordering matters
#: because the complete response hierarchy also inherits TransportError.
_TRANSIENT_EWS_ERRORS = (
    ews_errors.CASError,
    ews_errors.ErrorADOperation,
    ews_errors.ErrorADUnavailable,
    ews_errors.ErrorBatchProcessingStopped,
    ews_errors.ErrorClientDisconnected,
    ews_errors.ErrorConnectionFailed,
    ews_errors.ErrorConnectionFailedTransientError,
    ews_errors.ErrorDataSourceOperation,
    ews_errors.ErrorExceededConnectionCount,
    ews_errors.ErrorInsufficientResources,
    ews_errors.ErrorInternalServerError,
    ews_errors.ErrorInternalServerTransientError,
    ErrorItemNotFound,
    ews_errors.ErrorMailboxFailover,
    ews_errors.ErrorMailboxMoveInProgress,
    ews_errors.ErrorMailboxStoreUnavailable,
    ews_errors.ErrorNoApplicableProxyCASServersAvailable,
    ews_errors.ErrorNoRespondingCASInDestinationSite,
    ews_errors.ErrorNotEnoughMemory,
    ews_errors.ErrorObjectTypeChanged,
    ews_errors.ErrorProxyCallFailed,
    ews_errors.ErrorProxyRequestProcessingFailed,
    ews_errors.ErrorProxyServiceDiscoveryFailed,
    ews_errors.ErrorRequestAborted,
    ErrorServerBusy,
    ews_errors.ErrorServiceDiscoveryFailed,
    ErrorTimeoutExpired,
    ews_errors.ErrorTooManyObjectsOpened,
    ews_errors.ErrorWin32InteropError,
)

# Listed separately to make the important configuration and corrupt-data cases
# auditable even though the ResponseMessageError fallback below is permanent.
_PERMANENT_ERRORS = (
    ErrorAccessDenied,
    ews_errors.ErrorAccountDisabled,
    ews_errors.ErrorCallerIsInvalidADAccount,
    ews_errors.ErrorCalendarInvalidPropertyState,
    ews_errors.ErrorCalendarInvalidPropertyValue,
    ews_errors.ErrorCorruptData,
    ews_errors.ErrorFolderCorrupt,
    ErrorFolderNotFound,
    ews_errors.ErrorFolderPropertyRequestFailed,
    ews_errors.ErrorInvalidAuthorizationContext,
    ews_errors.ErrorInvalidLogonType,
    ews_errors.ErrorInvalidMailbox,
    ews_errors.ErrorInvalidPropertyForOperation,
    ews_errors.ErrorInvalidPropertyRequest,
    ews_errors.ErrorInvalidValueForProperty,
    ews_errors.ErrorItemCorrupt,
    ews_errors.ErrorItemPropertyRequestFailed,
    ews_errors.ErrorMailboxLogonFailed,
    ErrorNonExistentMailbox,
    ews_errors.ErrorNotDelegate,
    ews_errors.ErrorPasswordChangeRequired,
    ews_errors.ErrorPasswordExpired,
    ews_errors.ErrorPropertyValidationFailure,
    ews_errors.ErrorRequiredPropertyMissing,
    UnauthorizedError,
)

MIME_CONVERSION_ERRORS = (
    ews_errors.ErrorContentConversionFailed,
    ews_errors.ErrorMimeContentConversionFailed,
)


def classify_exception(exc: BaseException) -> Exception:
    """Translate an exchangelib failure into ExDAV's retry classification."""
    if isinstance(exc, (ExchangeError, TransientError)):
        return exc
    if isinstance(exc, _TRANSIENT_EWS_ERRORS):
        return TransientError(f"{type(exc).__name__}: {exc}")
    if isinstance(exc, _PERMANENT_ERRORS):
        return ExchangeError(f"{type(exc).__name__}: {exc}")
    if isinstance(exc, ResponseMessageError):
        return ExchangeError(f"{type(exc).__name__}: {exc}")
    if isinstance(exc, RateLimitError):
        return TransientError(f"{type(exc).__name__}: {exc}")
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return TransientError(f"{type(exc).__name__}: {exc}")
    if isinstance(exc, TransportError):
        return TransientError(f"{type(exc).__name__}: {exc}")
    return ExchangeError(f"{type(exc).__name__}: {exc}")


def chunks(values: list, size: int) -> Iterator[list]:
    for start in range(0, len(values), size):
        yield values[start : start + size]
