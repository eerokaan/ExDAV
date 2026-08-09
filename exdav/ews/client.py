"""Exchange connection, protocol deadlines, and reader connection façade."""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any
from zoneinfo import ZoneInfo

import urllib3
from exchangelib import (
    DELEGATE,
    Account,
    Configuration,
    Credentials,
    EWSTimeZone,
    FailFast,
    FaultTolerance,
)
from exchangelib.items import CalendarItem as CalendarItemModel
from exchangelib.protocol import BaseProtocol
from exchangelib.services import SyncFolderItems as _EwsSyncFolderItems
from exchangelib.transport import AUTH_TYPE_MAP, NTLM
from exchangelib.util import post_ratelimited
from exchangelib.version import EXCHANGE_2010
from requests.adapters import HTTPAdapter
from requests_ntlm import HttpNtlmAuth
from requests_ntlm.requests_ntlm import _get_certificate_hash

from ..config import ExchangeConfig
from ..errors import ConfigError, ExchangeError
from ..logging import get_logger
from .common import _SyncDeadlineReached, classify_exception
from .fields import DETAIL_FIELDS, TEXT_BODY_FIELD

log = get_logger("exchange")


class _ExchangeHTTPAdapter(HTTPAdapter):
    """Keep connection-oriented NTLM on HTTP/1.1."""

    @staticmethod
    def _http1_only(pool_kwargs: dict[str, Any]) -> None:
        disabled = set(pool_kwargs.get("disabled_svn", ()))
        disabled.update((urllib3.HttpVersion.h2, urllib3.HttpVersion.h3))
        pool_kwargs["disabled_svn"] = disabled

    def init_poolmanager(
        self,
        connections: int,
        maxsize: int,
        block: bool = False,
        **pool_kwargs: Any,
    ) -> None:
        self._http1_only(pool_kwargs)
        return super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)

    def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> Any:
        self._http1_only(proxy_kwargs)
        return super().proxy_manager_for(proxy, **proxy_kwargs)


class _ExchangeHttpNtlmAuth(HttpNtlmAuth):
    """Read CBT certificates from the active urllib3-future connection."""

    def _get_server_cert(self, response: Any) -> bytes | None:
        if not self.send_cbt:
            return None
        connection = response.raw.connection
        if connection is None or connection.sock is None:
            return None
        try:
            certificate = connection.sock.getpeercert(True)
        except AttributeError:
            return None
        return _get_certificate_hash(certificate)


# caldav installs urllib3-future into urllib3's import location. Constrain only
# exchangelib sessions; niquests remains free to use HTTP/2 for CalDAV.
BaseProtocol.HTTP_ADAPTER_CLS = _ExchangeHTTPAdapter
AUTH_TYPE_MAP[NTLM] = _ExchangeHttpNtlmAuth


class _TimedCredentials(Credentials):
    """Credentials whose protocol-cache identity includes its socket timeout."""

    def __init__(self, username: str, password: str, *, timeout_seconds: int) -> None:
        super().__init__(username=username, password=password)
        # Protocol caching keys on credentials equality/hash. Including the
        # timeout prevents readers with different budgets from sharing one
        # mutable Protocol instance.
        self._exdav_timeout_seconds = timeout_seconds

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _TimedCredentials):
            return False
        return (
            self.type,
            self.username,
            self.password,
            self._exdav_timeout_seconds,
        ) == (
            other.type,
            other.username,
            other.password,
            other._exdav_timeout_seconds,
        )

    def __hash__(self) -> int:
        return hash(
            (
                self.type,
                self.username,
                self.password,
                self._exdav_timeout_seconds,
            )
        )


class SyncFolderItems(_EwsSyncFolderItems):
    """Sync service that reapplies the run deadline to every HTTP attempt.

    exchangelib may retry a single service call internally. A timeout assigned
    before ``call()`` would otherwise be reused by each retry even after most of
    the run budget had elapsed.
    """

    timeout: float | None

    def __init__(
        self,
        *args,
        deadline: float | None = None,
        timeout_ceiling: float | None = None,
        **kwargs,
    ) -> None:
        self._exdav_deadline = deadline
        self._exdav_timeout_ceiling = timeout_ceiling
        super().__init__(*args, **kwargs)

    def _clamp_request_timeout(self) -> float | None:
        if self._exdav_deadline is None:
            return self.timeout
        remaining = self._exdav_deadline - time.monotonic()
        if remaining <= 0:
            raise _SyncDeadlineReached("SyncFolderItems elapsed-time limit reached")
        # post_ratelimited() sleeps for an existing policy backoff before it
        # opens the socket. Reserve that sleep now so the timeout handed to the
        # subsequent request still fits inside the same monotonic budget.
        protocol = getattr(self, "protocol", None)
        retry_policy = getattr(protocol, "retry_policy", None)
        back_off_until = getattr(retry_policy, "back_off_until", None)
        if back_off_until is not None:
            backoff = max(
                0.0,
                (back_off_until - dt.datetime.now()).total_seconds(),
            )
            remaining -= backoff
            if remaining <= 0:
                raise _SyncDeadlineReached(
                    "SyncFolderItems retry would exceed elapsed limit"
                )
        ceiling = self._exdav_timeout_ceiling
        self.timeout = remaining if ceiling is None else min(float(ceiling), remaining)
        return self.timeout

    def _get_response(self, payload, api_version):
        # This hook runs for every exchangelib retry and API-version attempt,
        # immediately before it enters the synchronous HTTP transport. This is
        # the pinned exchangelib 5.6 implementation with the clamp deliberately
        # placed after session acquisition, so waiting for a pooled session
        # cannot lead to a new request starting after the deadline.
        if self.streaming:
            self.stop_streaming()
        session = self.protocol.get_session()
        try:
            timeout = self._clamp_request_timeout()
        except _SyncDeadlineReached:
            with suppress(Exception):
                self.protocol.release_session(session)
            raise
        response, session = post_ratelimited(
            protocol=self.protocol,
            session=session,
            url=self.protocol.service_endpoint,
            headers=self._extra_headers(),
            data=self.wrap(content=payload, api_version=api_version),
            stream=self.streaming,
            timeout=timeout,
        )
        self._handle_response_cookies(session)
        if self.streaming:
            self._streaming_session, self._streaming_response = session, response
        else:
            self.protocol.release_session(session)
        if (
            self._exdav_deadline is not None
            and time.monotonic() >= self._exdav_deadline
        ):
            # requests has returned, so closing is safe and prevents XML work
            # from continuing after a network call consumed the whole budget.
            with suppress(Exception):
                response.close()
            raise _SyncDeadlineReached("SyncFolderItems elapsed-time limit reached")
        return response


class _DeadlineFaultTolerance(FaultTolerance):
    """FaultTolerance that cannot sleep or retry beyond an armed deadline."""

    def __init__(self, max_wait: int) -> None:
        super().__init__(max_wait=max_wait)
        self._deadline: float | None = None
        self._clock: Callable[[], float] | None = None

    def arm(
        self,
        deadline: float | None,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._deadline = deadline
        self._clock = clock

    def _remaining(self) -> float | None:
        if self._deadline is None:
            return None
        now = self._clock() if self._clock is not None else time.monotonic()
        remaining = self._deadline - now
        if remaining <= 0:
            raise _SyncDeadlineReached("SyncFolderItems elapsed-time limit reached")
        return remaining

    @property
    def back_off_until(self):
        remaining = self._remaining()
        value = super().back_off_until
        if value is not None and remaining is not None:
            wait = (value - dt.datetime.now()).total_seconds()
            if wait >= remaining:
                raise _SyncDeadlineReached("SyncFolderItems retry would exceed elapsed limit")
        return value

    @back_off_until.setter
    def back_off_until(self, value):
        FaultTolerance.back_off_until.fset(self, value)

    def back_off(self, seconds):
        remaining = self._remaining()
        wait = self.DEFAULT_BACKOFF if seconds is None else float(seconds)
        if remaining is not None and wait >= remaining:
            raise _SyncDeadlineReached("SyncFolderItems retry would exceed elapsed limit")
        super().back_off(seconds)


class ConnectionMixin:
    """Connection and shared field/deadline behavior for one reader instance."""

    _config: ExchangeConfig
    _max_wait_seconds: int
    _fail_fast: bool
    _timeout_seconds: int
    _account: Account | None
    _folder: object | None

    def connect(self) -> None:
        """Establish the EWS connection. Never triggers autodiscovery."""
        if self._account is not None:
            return

        tz = EWSTimeZone.from_timezone(ZoneInfo(self._config.timezone))
        credentials = _TimedCredentials(
            username=self._config.username,
            password=str(self._config.password),
            timeout_seconds=self._timeout_seconds,
        )
        # FaultTolerance rather than the default FailFast: a read-only sync
        # should ride out throttling and transient server busy responses, and
        # FailFast turns a server back-off request into a ValueError. Note that
        # FaultTolerance also retries connection failures, so diagnostics ask
        # for FailFast to avoid waiting minutes on an unreachable host.
        retry_policy = (
            FailFast()
            if self._fail_fast
            else _DeadlineFaultTolerance(max_wait=self._max_wait_seconds)
        )
        configuration = Configuration(
            server=self._config.server,
            credentials=credentials,
            retry_policy=retry_policy,
        )
        try:
            account = Account(
                primary_smtp_address=self._config.account,
                config=configuration,
                autodiscover=False,
                access_type=DELEGATE,
                default_timezone=tz,
            )
            # Account construction creates but does not contact its Protocol.
            # Set the per-protocol timeout before resolving the calendar, which
            # is the first operation that may perform EWS requests.
            account.protocol.TIMEOUT = self._timeout_seconds
            folder = account.calendar
        except Exception as exc:  # noqa: BLE001
            raise classify_exception(exc) from None

        try:
            version = account.version
            build = version.build
        except Exception as exc:  # noqa: BLE001
            with suppress(Exception):
                account.protocol.close()
            raise classify_exception(exc) from None
        if build is None:
            with suppress(Exception):
                account.protocol.close()
            raise ExchangeError(
                "Exchange did not report a server build; ExDAV requires Exchange 2010 or newer"
            )
        if build < EXCHANGE_2010:
            with suppress(Exception):
                account.protocol.close()
            raise ConfigError(
                "Exchange 2007 is unsupported because its all-day parsing can depend on the "
                "process host timezone; ExDAV requires Exchange 2010 or newer"
            )

        self._account = account
        self._folder = folder
        log.debug(
            "connected to Exchange",
            extra={"context": {"version": self.exchange_version, "folder_id": bool(folder.id)}},
        )

    def close(self) -> None:
        """Close this reader's exchangelib session pool."""
        account = self._account
        self._folder = None
        self._account = None
        if account is not None:
            account.protocol.close()

    @property
    def _acct(self) -> Account:
        """The raw exchangelib account, deliberately private."""
        if self._account is None:
            raise ExchangeError("Exchange connection has not been established")
        return self._account

    @property
    def _fldr(self):
        """The raw exchangelib folder, deliberately private."""
        if self._folder is None:
            raise ExchangeError("Exchange connection has not been established")
        return self._folder

    @property
    def folder_id(self) -> str:
        """A stable identifier for the bound calendar folder."""
        folder_id = self._fldr.id
        if folder_id:
            return str(folder_id)
        return f"distinguished:calendar:{self._config.account.lower()}"

    @property
    def exchange_version(self) -> str:
        try:
            version = self._acct.version
            build = str(version.build) if version.build is not None else "unknown"
        except Exception:  # noqa: BLE001
            return "unknown"
        return f"{version.fullname} (API {version.api_version}, build {build})"

    def _supported_fields(self, fields: tuple[str, ...] | list[str]) -> list[str]:
        """Return only calendar fields supported by the negotiated EWS version."""
        version = self._acct.version
        return [
            field_name
            for field_name in fields
            if CalendarItemModel.get_field_by_fieldname(field_name).supports_version(version)
        ]

    def _detail_fields(self, *, include_mime_content: bool = True) -> list[str]:
        """Detail fields narrowed to what this server version supports."""
        fields = [
            field_name
            for field_name in DETAIL_FIELDS
            if include_mime_content or field_name != "mime_content"
        ]
        field = CalendarItemModel.get_field_by_fieldname(TEXT_BODY_FIELD)
        text_body_supported = field.supports_version(self._acct.version)
        if text_body_supported:
            fields.append(TEXT_BODY_FIELD)
        return self._supported_fields(fields)
