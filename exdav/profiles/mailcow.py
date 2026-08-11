"""mailcow profile.

mailcow proxies SOGo, so the CalDAV protocol behaviour is SOGo's. It differs
only in deployment: the collections live under ``/SOGo/dav/<user>/`` behind
mailcow's nginx, ``.well-known/caldav`` is a 301 redirect to ``/SOGo/dav/``
(``data/conf/nginx/templates/sites-default.conf.j2:87``), and the login
identifier is always the complete mailbox email address.
"""

from __future__ import annotations

from dataclasses import replace

from .sogo import PROFILE as SOGO_PROFILE

PROFILE = replace(
    SOGO_PROFILE,
    name="mailcow",
)
