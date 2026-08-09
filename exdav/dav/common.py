"""Shared CalDAV adapter state, limits, results, and request confinement."""

from __future__ import annotations

import ssl
import time
from contextlib import suppress
from dataclasses import dataclass
from functools import wraps
from typing import Any
from urllib.parse import urlparse

from caldav.collection import Calendar
from caldav.lib.error import AuthorizationError, DAVError, NotFoundError, RateLimitError
from niquests.exceptions import SSLError as NiquestsSSLError

from ..config import CalDAVConfig
from ..errors import (
    BlockedError,
    CalDAVError,
    ConfigError,
    DiscoveryError,
    RateLimitedError,
    TransientError,
)
from ..logging import get_logger
from ..models import RemoteResource
from ..profiles import ServerProfile
from .href import (
    _href_path_problem,
    _href_text_problem,
    _is_direct_child,
    canonical_href,
    origin_of,
)
from .transport import DAVClient, DAVResponseFactory

log = get_logger("caldav")

ICAL_CONTENT_TYPE = 'text/calendar; charset="utf-8"'

_RETRYABLE_CLIENT_STATUSES = frozenset({408, 423, 429})

@dataclass(frozen=True, slots=True)
class InventoryResult:
    """A complete observation of the destination calendar's VEVENTs.

    ``complete`` is the safety gate: when it is False, absence proves nothing
    and every sweep delete must be suppressed for the run.
    """

    resources: list[RemoteResource]
    complete: bool
    #: Hrefs that exist but whose body could not be read or parsed.
    unreadable: list[str]


@dataclass(frozen=True, slots=True)
class WriteResult:
    status: int
    etag: str | None
    href: str


@dataclass(frozen=True, slots=True)
class _EnumeratedHref:
    href: str
    resource_types: frozenset[str]
    manageable: bool
    malformed_depth: bool = False


@dataclass(frozen=True, slots=True)
class _EnumerationSnapshot:
    entries: dict[str, _EnumeratedHref]
    exceeded: bool = False


@dataclass(slots=True)
class _InventoryBudget:
    remaining_gets: int | None

    def reserve_get(self) -> bool:
        if self.remaining_gets is None:
            return True
        if self.remaining_gets <= 0:
            return False
        self.remaining_gets -= 1
        return True


class AdapterBase:
    """Connection state and request-target safety shared by all adapter mixins."""

    def __init__(
        self,
        config: CalDAVConfig,
        profile: ServerProfile,
        *,
        timeout: int = 60,
        response_factory: DAVResponseFactory | None = None,
    ) -> None:
        self._config = config
        self._profile = profile
        self._timeout = timeout
        self._response_factory = response_factory
        self._client: DAVClient | None = None
        self._calendar: Calendar | None = None
        self._calendar_href: str | None = None
        self._origin: str | None = None
        self._deadline: float | None = None

    def connect(self) -> None:
        if self._client is not None:
            return
        self._start_request_scope()
        # Validate the configured target before credentials are handed to the
        # HTTP client. Config parsing requires an https:// prefix, while this
        # boundary also rejects malformed hosts, userinfo and URL suffixes.
        self._request_url(self._config.url)
        self._check_profile_hint(self._config.url)
        # ssl_verify_cert is left at its default. There is deliberately no
        # configuration option to disable it: a private CA belongs in the
        # system trust store, not in a flag that silently accepts any
        # certificate.
        self._client = DAVClient(
            url=self._config.url,
            username=self._config.username,
            password=str(self._config.password),
            # Build configured authentication before the first request so
            # Niquests cannot substitute credentials from .netrc. This leaves
            # its CA-bundle and proxy environment handling intact.
            auth_type="basic",
            timeout=self._timeout,
            features=self._profile.caldav_features,
            response_factory=self._response_factory,
            # The configured URL is a full DAV root; RFC 6764 discovery would
            # only add a chance of being redirected somewhere unexpected.
            enable_rfc6764=False,
        )
        self._origin = origin_of(self._config.url)

    def _start_request_scope(self) -> None:
        if self._deadline is None:
            self._deadline = time.monotonic() + self._timeout

    def preflight_request(self) -> float:
        """Return remaining time if another HTTP request may be started.

        This check deliberately does not consume request capacity. The runner
        uses it before durably reserving an operation attempt.
        """
        self._start_request_scope()
        assert self._deadline is not None
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TransientError("CalDAV operation deadline exhausted")
        return remaining

    def _request_guard(self) -> tuple[float, float, float]:
        """Reserve one request and return deadline-bounded Niquests timeouts."""
        remaining = self.preflight_request()
        timeout = min(float(self._timeout), remaining)
        # Niquests accepts (connect, read, total). The total value additionally
        # constrains internal connection retries; chunk-level monotonic checks
        # remain necessary because read timeouts are idle rather than elapsed.
        return timeout, timeout, timeout

    def _check_deadline(self) -> None:
        self._start_request_scope()
        assert self._deadline is not None
        if time.monotonic() >= self._deadline:
            raise TransientError("CalDAV operation deadline exhausted")

    def close(self) -> None:
        """Close the underlying HTTP session."""
        client, self._client = self._client, None
        self._calendar = None
        self._calendar_href = None
        self._origin = None
        self._deadline = None
        if client is None:
            return
        with suppress(Exception):
            close = getattr(client, "close", None)
            if callable(close):
                close()

    @property
    def client(self) -> DAVClient:
        if self._client is None:
            raise CalDAVError("CalDAV connection has not been established")
        self._start_request_scope()
        try:
            setattr(self._client, "_exdav_request_guard", self._request_guard)
            setattr(self._client, "_exdav_deadline_check", self._check_deadline)
        except (AttributeError, TypeError):
            raise CalDAVError("could not install CalDAV request limits") from None
        self._disable_redirects(self._client.session)
        return self._client

    @staticmethod
    def _disable_redirects(session: Any) -> None:
        """Force the pinned session instance to return every redirect."""
        if getattr(session, "_exdav_redirects_disabled", False):
            return
        request = session.request

        @wraps(request)
        def request_without_redirects(*args: Any, **kwargs: Any) -> Any:
            kwargs["allow_redirects"] = False
            response = request(*args, **kwargs)
            status = getattr(response, "status_code", getattr(response, "status", None))
            if isinstance(status, int) and 300 <= status < 400:
                with suppress(Exception):
                    response.close()
                raise CalDAVError(f"CalDAV transport refused redirect HTTP {status}")
            return response

        try:
            session.request = request_without_redirects
            vars(session)["_exdav_redirects_disabled"] = True
        except (AttributeError, TypeError):
            raise CalDAVError("could not disable CalDAV session redirects") from None

    @property
    def calendar_href(self) -> str:
        if self._calendar_href is None:
            raise CalDAVError("CalDAV calendar has not been discovered")
        return self._calendar_href

    @property
    def origin(self) -> str:
        """scheme://host:port of the bound collection."""
        return self._origin or origin_of(self._config.url)

    def _verify_same_origin(self, url: str) -> None:
        """Reject anything that left the configured origin."""
        if not url:
            return
        href_problem = _href_text_problem(url)
        if href_problem is not None:
            raise DiscoveryError(f"CalDAV resolved to a URL that {href_problem}")
        found = urlparse(url)
        if found.username is not None or found.password is not None:
            raise DiscoveryError("CalDAV resolved to a URL containing userinfo")
        if found.query or found.fragment or found.params:
            raise DiscoveryError("CalDAV resolved to a URL with a query, fragment or parameters")
        if found.scheme and found.scheme.lower() != "https":
            raise DiscoveryError(
                "CalDAV discovery resolved to a non-HTTPS URL; refusing to continue"
            )
        if found.netloc and not found.hostname:
            raise DiscoveryError("CalDAV resolved to a URL without a valid hostname")
        if not found.hostname:
            # A relative reference stays within the configured origin.
            return
        try:
            same_origin = origin_of(url) == origin_of(self._config.url)
        except ValueError:
            raise DiscoveryError("CalDAV resolved to a URL with an invalid port") from None
        if not same_origin:
            raise DiscoveryError(
                "CalDAV discovery resolved to a different origin than configured; "
                "refusing to send credentials there"
            )

    def _request_url(self, href: str) -> str:
        """Convert canonical href identity to one pinned absolute request URL."""
        if not href:
            raise CalDAVError("refusing to request an empty CalDAV href")
        self._verify_same_origin(href)
        parsed = urlparse(href)
        raw_path = parsed.path
        path_problem = _href_path_problem(raw_path)
        if path_problem is not None:
            raise CalDAVError(f"refusing a CalDAV request target that {path_problem}")

        base = self._calendar_href or canonical_href(self._config.url)
        path = canonical_href(href, base=base)
        if self._calendar_href is not None:
            collection = self._calendar_href.rstrip("/")
            if path.rstrip("/") != collection and not _is_direct_child(path, collection):
                raise CalDAVError("refusing a CalDAV request target outside the bound collection")

        configured = urlparse(self._config.url)
        if configured.scheme.lower() != "https" or not configured.hostname:
            raise DiscoveryError("caldav.url is not a valid absolute HTTPS URL")
        if configured.username is not None or configured.password is not None:
            raise DiscoveryError("caldav.url must not contain userinfo")
        if configured.query or configured.fragment or configured.params:
            raise DiscoveryError("caldav.url must not contain a query, fragment or parameters")
        return configured._replace(path=path, params="", query="", fragment="").geturl()

    def _discovery_href(self, href: str, *, base: str) -> str:
        """Validate and canonicalize a server-supplied discovery href."""
        self._verify_same_origin(href)
        parsed = urlparse(href)
        path_problem = _href_path_problem(parsed.path)
        if path_problem is not None:
            raise DiscoveryError(f"CalDAV discovery returned an href that {path_problem}")
        candidate = canonical_href(href, base=base)
        self._check_profile_hint(candidate)
        return candidate

    def _check_profile_hint(self, href: str) -> None:
        """Reject a path that contradicts the mutation-safety profile."""
        hint = self._profile.expected_url_hint
        if not hint:
            return

        def deployment_root(value: str) -> str | None:
            path = urlparse(value).path or value
            start = path.find(hint)
            while start >= 0:
                end = start + len(hint)
                if end == len(path) or path[end] == "/":
                    return path[:end]
                start = path.find(hint, start + 1)
            return None

        configured_root = deployment_root(self._config.url)
        target_path = urlparse(href).path or href
        if configured_root is None or (
            target_path != configured_root
            and not target_path.startswith(configured_root.rstrip("/") + "/")
        ):
            raise DiscoveryError(
                f"CalDAV path does not match the selected {self._profile.name} profile; "
                "refusing profile-dependent mutations"
            )

    def _safe_href(self, href: str | None) -> tuple[str | None, bool]:
        """Canonicalize a server-supplied href and confine it to the collection."""
        if not href:
            return None, False
        try:
            self._verify_same_origin(href)
        except DiscoveryError:
            log.warning("ignoring a destination href outside the configured origin")
            return None, False
        parsed = urlparse(href)
        path_problem = _href_path_problem(parsed.path)
        if path_problem is not None:
            log.warning(f"ignoring an unsafe destination href: {path_problem}")
            return None, False
        candidate = canonical_href(href, base=self.calendar_href)
        collection = self.calendar_href.rstrip("/")
        if not _is_direct_child(candidate, collection):
            log.warning("ignoring a destination href that is not a direct collection child")
            return None, False
        return candidate, True

def _is_transient_http_status(status: int) -> bool:
    """Whether retrying an HTTP response can plausibly succeed unchanged."""
    return status in _RETRYABLE_CLIENT_STATUSES or 500 <= status < 600


def _raise_if_transient_status(status: int | None, context: str, kind: str) -> None:
    if status is not None and _is_transient_http_status(status):
        raise TransientError(f"{context} returned {kind} {status}")


def _occupancy_resource(href: str, etag: str | None = None) -> RemoteResource:
    """Represent an occupied href without assigning ownership or a CalDAV UID."""
    return RemoteResource(
        href=href,
        etag=_normalize_etag(etag),
        uid=None,
        managed=False,
        event_uuid=None,
        digest=None,
    )


def _normalize_etag(etag: str | None) -> str | None:
    """Return one valid strong entity-tag exactly as the server sent it."""
    if etag is None or len(etag) < 2 or etag[0] != '"' or etag[-1] != '"':
        return None
    for char in etag[1:-1]:
        codepoint = ord(char)
        if codepoint == 0x21 or 0x23 <= codepoint <= 0x7E or 0x80 <= codepoint <= 0xFF:
            continue
        return None
    return etag


def _classify(exc: BaseException, context: str, *, mutation: bool = False) -> Exception:
    """Map a transport failure onto ExDAV's retry classification."""
    if isinstance(exc, (TransientError, BlockedError, CalDAVError, ConfigError)):
        return exc
    if isinstance(
        exc,
        (NiquestsSSLError, ssl.CertificateError, ssl.SSLCertVerificationError),
    ):
        return ConfigError(f"{context}: TLS certificate verification failed")
    if isinstance(exc, NotFoundError):
        return CalDAVError(f"{context}: not found")
    if isinstance(exc, AuthorizationError):
        error_type = BlockedError if mutation else ConfigError
        return error_type(f"{context}: authorization refused")
    if isinstance(exc, RateLimitError):
        return RateLimitedError(
            f"{context}: rate limited",
            retry_after_seconds=exc.retry_after_seconds,
        )
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return TransientError(f"{context}: {type(exc).__name__}")
    if isinstance(exc, DAVError):
        return CalDAVError(f"{context}: {type(exc).__name__}")
    return CalDAVError(f"{context}: {type(exc).__name__}")
