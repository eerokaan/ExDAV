"""Nextcloud profile.

Nextcloud does not run SOGo. It serves CalDAV from its own SabreDAV-based
backend under ``/remote.php/dav``, so its conditional-request and scheduling
behaviour is unrelated to the SOGo profiles.

Scheduling suppression uses the ``X-NC-Scheduling`` request header, which
Nextcloud checks with an exact lowercase ``false`` comparison on both the
change and the delete path (``apps/dav/lib/CalDAV/Schedule/Plugin.php``).
"""

from __future__ import annotations

from .base import ServerProfile

PROFILE = ServerProfile(
    name="nextcloud",
    caldav_features="nextcloud",
    # The header value is compared literally against the string "false".
    put_headers={"X-NC-Scheduling": "false"},
    delete_headers={"X-NC-Scheduling": "false"},
    # SabreDAV checks If-Match before the backend transaction. The referenced
    # backend then updates/deletes by URI without carrying the ETag predicate
    # into the mutation, leaving a server-side check/use race the client cannot
    # close. If-None-Match create remains a distinct, safe protocol trait.
    honours_if_none_match=True,
    honours_conditional_delete=True,
    emit_sogo_notification_marker=False,
    expected_url_hint="/remote.php/dav",
)
