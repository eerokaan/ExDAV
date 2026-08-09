"""Conditional CalDAV PUT and DELETE operations."""

from __future__ import annotations

from caldav.lib.error import RateLimitError

from ..errors import (
    BlockedError,
    CalDAVError,
    PreconditionFailedError,
    TransientError,
    UIDConflictError,
)
from .common import (
    ICAL_CONTENT_TYPE,
    WriteResult,
    _classify,
    _is_transient_http_status,
    _normalize_etag,
)
from .inventory import InventoryMixin
from .xml import _dav_error_tags

_DAV_NS = "DAV:"
_CALDAV_NS = "urn:ietf:params:xml:ns:caldav"


class MutationsMixin(InventoryMixin):
    """Perform best-effort conditional mutations followed by client verification."""

    def put(
        self,
        href: str,
        payload: bytes,
        *,
        if_match: str | None = None,
        if_none_match: bool = False,
    ) -> WriteResult:
        """Write a resource with explicit preconditions."""
        headers = {"Content-Type": ICAL_CONTENT_TYPE}
        headers.update(self._profile.put_headers)
        valid_if_match = _normalize_etag(if_match)
        if if_match is not None and valid_if_match is None:
            raise CalDAVError("refusing to PUT with an invalid strong ETag")
        if valid_if_match is not None and if_none_match:
            raise CalDAVError("refusing a PUT with contradictory preconditions")
        if valid_if_match is not None:
            headers["If-Match"] = valid_if_match
        elif if_none_match:
            headers["If-None-Match"] = "*"
        else:
            # An update with no ETag would be an unconditional overwrite of
            # whatever is there now, including a change made since the
            # inventory was read.
            raise CalDAVError("refusing to overwrite a resource without an ETag precondition")

        canonical, usable = self._safe_href(href)
        if not usable or canonical is None:
            raise CalDAVError("refusing to PUT an unsafe resource href")
        try:
            response = self.client.request(
                self._request_url(canonical), "PUT", payload.decode("utf-8"), headers
            )
        except Exception as exc:  # noqa: BLE001
            raise _classify(exc, "PUT failed", mutation=True) from None

        status = response.status
        if _is_transient_http_status(status):
            raise TransientError(f"PUT returned HTTP {status}")
        if status == 202:
            raise TransientError(
                "PUT returned HTTP 202; completion is uncertain until exact convergence "
                "is observed"
            )
        if status == 412:
            raise PreconditionFailedError(
                "PUT returned HTTP 412; the observed resource changed before mutation"
            )
        if status in (403, 409):
            errors = _dav_error_tags(response)
            if f"{{{_CALDAV_NS}}}no-uid-conflict" in errors:
                raise UIDConflictError(f"PUT rejected with HTTP {status}: no-uid-conflict")
        if status == 409:
            blocked = {
                f"{{{_DAV_NS}}}need-privileges",
                f"{{{_CALDAV_NS}}}valid-calendar-data",
                f"{{{_CALDAV_NS}}}valid-calendar-object-resource",
                f"{{{_CALDAV_NS}}}supported-calendar-data",
                f"{{{_CALDAV_NS}}}supported-calendar-component",
                f"{{{_CALDAV_NS}}}max-resource-size",
            }
            if errors & blocked:
                raise BlockedError(f"PUT rejected with HTTP {status} and a DAV precondition")
            raise BlockedError(f"PUT rejected with HTTP {status} without no-uid-conflict")
        if 400 <= status < 500:
            raise BlockedError(f"PUT rejected with HTTP {status}")
        if status not in (200, 201, 204):
            raise CalDAVError(f"PUT returned HTTP {status}")

        return WriteResult(
            status=status,
            etag=_normalize_etag(response.headers.get("ETag")),
            href=canonical,
        )

    def delete(self, href: str, *, if_match: str | None = None) -> int:
        """Delete a resource with a server-enforced ETag condition."""
        headers = dict(self._profile.delete_headers)
        valid_if_match = _normalize_etag(if_match)
        if if_match is not None and valid_if_match is None:
            raise CalDAVError("refusing to DELETE with an invalid strong ETag")
        if valid_if_match is None:
            raise CalDAVError("refusing to delete without an ETag precondition")
        headers["If-Match"] = valid_if_match

        canonical, usable = self._safe_href(href)
        if not usable or canonical is None:
            raise CalDAVError("refusing to DELETE an unsafe resource href")
        try:
            response = self.client.request(self._request_url(canonical), "DELETE", "", headers)
        except Exception as exc:  # noqa: BLE001
            raise _classify(exc, "DELETE failed", mutation=True) from None

        status = response.status
        if _is_transient_http_status(status):
            raise TransientError(f"DELETE returned HTTP {status}")
        if status == 202:
            raise TransientError(
                "DELETE returned HTTP 202; completion is uncertain until absence is observed"
            )
        if status == 412:
            raise PreconditionFailedError(
                "DELETE returned HTTP 412; the observed resource changed before mutation"
            )
        if status == 404:
            return status
        if 400 <= status < 500:
            raise BlockedError(f"DELETE rejected with HTTP {status}")
        if status not in (200, 204):
            raise CalDAVError(f"DELETE returned HTTP {status}")
        return status

    def confirm_absent(self, href: str) -> bool:
        """Verify a resource is really gone."""
        try:
            status, _, _ = self.get(href)
        except RateLimitError:
            raise
        except TransientError:
            return False
        return status == 404
