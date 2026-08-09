"""Standalone SOGo profile.

SOGo ignores ``If-None-Match: *`` and does not validate DELETE. ExDAV still
sends conditional headers, but relies on random target names, fresh client-side
observations and post-write convergence checks rather than server atomicity.

SOGo suppresses appointment notifications when the VEVENT carries
``X-SOGo-Send-Appointment-Notifications``. The server tests only for the
property's *presence*, not its value
(``SoObjects/Appointments/iCalEntityObject+SOGo.m:116``).
"""

from __future__ import annotations

from .base import ServerProfile

PROFILE = ServerProfile(
    name="sogo",
    caldav_features="sogo",
    put_headers={},
    delete_headers={},
    honours_if_none_match=False,
    honours_conditional_delete=False,
    emit_sogo_notification_marker=True,
    expected_url_hint="/SOGo/dav",
    # SOGoDAVCalendarStartTimeLimit silently truncates an unfiltered
    # calendar-query (SoObjects/Appointments/SOGoAppointmentFolder.m:1921).
)
