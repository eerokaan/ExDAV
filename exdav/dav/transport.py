"""Bounded Niquests transport compatible with python-caldav 3.2.1."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from caldav.davclient import DAVClient as _DAVClient
from caldav.lib import error as caldav_error
from caldav.lib.python_utilities import to_wire
from caldav.response import DAVResponse
from niquests.structures import CaseInsensitiveDict

from ..errors import CalDAVError
from . import xml

_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_RESPONSE_CHUNK_BYTES = 64 * 1024


@dataclass(frozen=True, slots=True)
class DAVRequest:
    """Low-level request identity exposed to deterministic fault injectors."""

    method: str
    url: str


@dataclass(frozen=True, slots=True)
class DAVResponseSpec:
    """One injected HTTP response that still traverses production DAV parsing."""

    status: int
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)
    reason: str = "injected response"


DAVResponseFactory = Callable[[DAVRequest], DAVResponseSpec | None]


class _InjectedHTTPResponse:
    """Small Niquests response subset backed by an immutable response spec."""

    def __init__(self, spec: DAVResponseSpec) -> None:
        if not 100 <= spec.status <= 599:
            raise CalDAVError("injected CalDAV response has an invalid HTTP status")
        self.status_code = spec.status
        self.headers = CaseInsensitiveDict(spec.headers)
        self.reason = spec.reason
        self.reason_phrase = spec.reason
        self._body = spec.body

    def iter_content(self, *, chunk_size: int) -> Any:
        if chunk_size < 1:
            raise CalDAVError("CalDAV transport requested an invalid response chunk size")
        for offset in range(0, len(self._body), chunk_size):
            yield self._body[offset : offset + chunk_size]

    def close(self) -> None:
        pass


class DAVClient(_DAVClient):
    """caldav transport that preserves structured HTTP 403 responses.

    caldav 3.2.1 normally raises ``AuthorizationError`` before constructing a
    ``DAVResponse`` for every 403. CalDAV also uses 403 for preconditions such
    as ``CALDAV:no-uid-conflict``, so those bodies must reach the adapter before
    authorization is classified. Authentication negotiation and all normal
    request preparation remain in the installed client's transport.
    """

    def __init__(
        self,
        *args: Any,
        response_factory: DAVResponseFactory | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._exdav_response_factory = response_factory

    def _raise_authorization_error(self, url_str: str, reason_source: Any) -> None:  # type: ignore[override]
        if getattr(reason_source, "status_code", None) == 403:
            return
        super()._raise_authorization_error(url_str, reason_source)

    def _sync_request(
        self,
        url: str,
        method: str = "GET",
        body: str = "",
        headers: Mapping[str, str] | None = None,
    ) -> DAVResponse:
        """Use caldav's request preparation with a bounded streaming read.

        caldav 3.2.1 otherwise accesses ``Response.content`` while constructing
        ``DAVResponse``, which buffers and parses an arbitrarily large body.
        Niquests supports streaming after all authentication, proxy, TLS and
        session preparation has happened, so only that final read boundary is
        replaced here.
        """
        url_obj, combined_headers = self._prepare_request(url, method, body, headers)
        combined_headers["Accept-Encoding"] = "identity"

        request_timeout: Any = self.timeout
        guard = getattr(self, "_exdav_request_guard", None)
        if callable(guard):
            request_timeout = guard()

        proxies = None
        if self.proxy is not None:
            proxies = {url_obj.scheme: self.proxy}

        response_factory = self._exdav_response_factory
        injected = (
            response_factory(DAVRequest(method=method, url=str(url_obj)))
            if response_factory is not None
            else None
        )
        response = (
            _InjectedHTTPResponse(injected)
            if injected is not None
            else self.session.request(
                method,
                str(url_obj),
                data=to_wire(body),
                headers=combined_headers,
                proxies=proxies,
                auth=self.auth,
                timeout=request_timeout,
                verify=self.ssl_verify_cert,
                cert=self.ssl_cert,
                stream=True,
            )
        )
        result: DAVResponse | None = None
        retry_auth = False
        deadline_check = getattr(self, "_exdav_deadline_check", None)
        try:
            if callable(deadline_check):
                deadline_check()
            response_headers = CaseInsensitiveDict(response.headers)
            status_code = response.status_code
            if not isinstance(status_code, int):
                raise CalDAVError("CalDAV transport returned no HTTP status")
            retry_after_value = response_headers.get("Retry-After")
            retry_after = (
                retry_after_value.decode("latin-1")
                if isinstance(retry_after_value, bytes)
                else retry_after_value
            )
            caldav_error.raise_if_rate_limited(
                status_code,
                str(url_obj),
                retry_after,
            )

            if self._should_negotiate_auth(status_code, response_headers):
                authenticate_value = response_headers["WWW-Authenticate"]
                authenticate = (
                    authenticate_value.decode("latin-1")
                    if isinstance(authenticate_value, bytes)
                    else authenticate_value
                )
                self._build_auth_from_401(authenticate)
                retry_auth = True
            else:
                if status_code in (401, 403):
                    self._raise_authorization_error(str(url_obj), response)

                result = _bounded_dav_response(
                    response,
                    self,
                )
        finally:
            with suppress(Exception):
                response.close()

        # Closing a streamed response and final decompressor/parser work can be
        # the step that crosses the deadline. Never return that stale result.
        if callable(deadline_check):
            deadline_check()
        if retry_auth:
            return self._sync_request(url, method, body, headers)
        if result is None:
            raise CalDAVError("CalDAV transport produced no response")
        return result


def _read_bounded_response_body(
    response: Any,
    *,
    deadline_check: Any = None,
    xml_stream: xml._BoundedXMLStream | None = None,
) -> bytes:
    """Stream one decoded response under a single size limit."""

    content_length: int | None = None
    raw_content_length = response.headers.get("Content-Length")
    if raw_content_length is not None:
        try:
            parsed_length = int(raw_content_length)
        except (TypeError, ValueError):
            parsed_length = -1
        if parsed_length >= 0:
            content_length = parsed_length
            if content_length > _MAX_RESPONSE_BYTES:
                raise xml._ResponseLimitError("CalDAV response exceeds safety limit")

    iterator = getattr(response, "iter_content", None)
    if not callable(iterator):
        raise xml._ResponseLimitError("CalDAV transport did not provide a response stream")

    decoded = bytearray()
    if callable(deadline_check):
        deadline_check()
    for chunk in iterator(chunk_size=_RESPONSE_CHUNK_BYTES):
        if callable(deadline_check):
            deadline_check()
        if not isinstance(chunk, (bytes, bytearray)):
            raise CalDAVError("CalDAV transport returned a non-byte response chunk")

        if len(decoded) + len(chunk) > _MAX_RESPONSE_BYTES:
            raise xml._ResponseLimitError("CalDAV response exceeds safety limit")

        if xml_stream is not None:
            xml_stream.feed(bytes(chunk))
        decoded.extend(chunk)
    if callable(deadline_check):
        deadline_check()
    body = bytes(decoded)
    if callable(deadline_check):
        deadline_check()
    return body


def _bounded_dav_response(response: Any, client: DAVClient) -> DAVResponse:
    """Construct the installed DAVResponse interface from bounded bytes."""
    content_type = str(response.headers.get("Content-Type", ""))
    expect_xml = content_type.startswith(("text/xml", "application/xml"))
    xml_stream = xml._BoundedXMLStream(expect_xml=expect_xml)
    deadline_check = getattr(client, "_exdav_deadline_check", None)
    body = _read_bounded_response_body(
        response,
        deadline_check=deadline_check,
        xml_stream=xml_stream,
    )
    tree = xml_stream.close() if body else None
    if callable(deadline_check):
        deadline_check()

    result = DAVResponse.__new__(DAVResponse)
    result.headers = response.headers
    result.status = response.status_code
    result._raw = body.replace(b"\r\n", b"\n") if body else ""
    result.tree = tree
    result.davclient = client
    result.huge_tree = False
    result.results = None
    result._sync_token = None
    result.reason = str(
        getattr(response, "reason_phrase", None) or getattr(response, "reason", "") or ""
    )
    if callable(deadline_check):
        deadline_check()
    return result
