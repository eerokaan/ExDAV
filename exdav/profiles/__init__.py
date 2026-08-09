"""CalDAV server compatibility profiles."""

from __future__ import annotations

from ..errors import ConfigError
from .base import ServerProfile
from .mailcow import PROFILE as MAILCOW
from .nextcloud import PROFILE as NEXTCLOUD
from .sogo import PROFILE as SOGO

_PROFILES: dict[str, ServerProfile] = {
    NEXTCLOUD.name: NEXTCLOUD,
    SOGO.name: SOGO,
    MAILCOW.name: MAILCOW,
}


def get_profile(name: str) -> ServerProfile:
    try:
        return _PROFILES[name]
    except KeyError:
        raise ConfigError(
            f"unsupported caldav.type {name!r}; supported: {', '.join(sorted(_PROFILES))}"
        ) from None


__all__ = ["MAILCOW", "NEXTCLOUD", "SOGO", "ServerProfile", "get_profile"]
