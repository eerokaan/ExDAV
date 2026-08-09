"""mailcow profile.

mailcow proxies SOGo, so the CalDAV protocol behaviour is SOGo's. It differs
only in deployment: the collections live under ``/SOGo/dav/<user>/`` behind
mailcow's nginx, ``.well-known/caldav`` is a 301 redirect to ``/SOGo/dav/``
(``data/conf/nginx/templates/sites-default.conf.j2:87``), and the login
identifier is always the complete mailbox email address.
"""

from __future__ import annotations

from .base import ServerProfile

PROFILE = ServerProfile(
    name="mailcow",
    # python-caldav ships no mailcow hint set; the server is SOGo.
    caldav_features="sogo",
    put_headers={},
    delete_headers={},
    honours_if_none_match=False,
    honours_conditional_delete=False,
    emit_sogo_notification_marker=True,
    expected_url_hint="/SOGo/dav",
)
