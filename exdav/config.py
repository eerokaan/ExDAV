"""Strict parsing and validation of ``config.toml``."""

from __future__ import annotations

import ipaddress
import os
import re
import stat
import tomllib
import zoneinfo
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .errors import ConfigError

CONFIG_FILENAME = "config.toml"

#: Retaining logs for at most ten years avoids pathological cutoffs and storage.
MAX_LOG_RETENTION_DAYS = 3650
MAX_TIMEOUT_SECONDS = 3600
# Long enough for normal absolute WebDAV hrefs while bounding every later URI
# normalization and percent-decoding pass.
MAX_CALDAV_HREF_BYTES = 16 * 1024

_CONFIG_FILE_MODE = 0o600

CALDAV_TYPES = ("nextcloud", "sogo", "mailcow")

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

_HOST_LABEL = re.compile(r"(?!-)[A-Za-z0-9-]{1,63}(?<!-)\Z")
_MAILBOX_LOCAL = re.compile(
    r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
    r"(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*\Z"
)

_DEFAULTS: dict[str, Any] = {
    "loglevel": "INFO",
    "logretention": 90,
    "timeout": 60,
}


class _Redacted(str):
    """A string that refuses to reveal itself in a repr.

    Passwords end up inside dataclass reprs, tracebacks and log context by
    accident far too easily. Wrapping them means the accident is harmless: the
    value is still usable as a ``str`` where a password is genuinely needed, but
    printing it yields a placeholder.
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return "'***'"


@dataclass(frozen=True)
class ExchangeConfig:
    server: str
    account: str
    username: str
    password: _Redacted = field(repr=False)
    timezone: str

    @property
    def zoneinfo(self) -> zoneinfo.ZoneInfo:
        return zoneinfo.ZoneInfo(self.timezone)


@dataclass(frozen=True)
class CalDAVConfig:
    type: str
    url: str
    username: str
    password: _Redacted = field(repr=False)
    calendar: str


@dataclass(frozen=True)
class MiscConfig:
    database: Path
    loglevel: str
    logretention: int
    timeout: int


@dataclass(frozen=True)
class Config:
    """A fully validated configuration."""

    exchange: ExchangeConfig
    caldav: CalDAVConfig
    misc: MiscConfig
    #: Directory containing config.toml.
    base_dir: Path
    #: Non-fatal problems worth reporting once logging is available.
    warnings: tuple[str, ...] = ()

    @property
    def lock_path(self) -> Path:
        return self.misc.database.with_name(self.misc.database.name + ".lock")


def load() -> Config:
    """Load and validate ``config.toml`` from the current working directory.

    Raises :class:`ConfigError` with a message safe to print on stderr.
    """
    path = Path.cwd().resolve() / CONFIG_FILENAME
    warnings: list[str] = []

    raw_bytes = _read_config(path)

    try:
        raw = tomllib.loads(raw_bytes.decode("utf-8"))
    except UnicodeDecodeError:
        raise ConfigError(f"configuration file {path} is not valid UTF-8") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"configuration file {path} is not valid TOML: {exc}") from None

    exchange = _parse_exchange(_section(raw, "exchange"))
    caldav = _parse_caldav(_section(raw, "caldav"))
    misc = _parse_misc(_section(raw, "misc"), path.parent)
    warnings.extend(_check_state_permissions(misc.database))

    _check_unknown_keys(raw)

    return Config(
        exchange=exchange,
        caldav=caldav,
        misc=misc,
        base_dir=path.parent,
        warnings=tuple(warnings),
    )


def _read_config(path: Path) -> bytes:
    """Validate and read the password-bearing config through one descriptor."""
    try:
        fd = os.open(
            path,
            os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
    except FileNotFoundError:
        raise ConfigError(f"configuration file not found: {path}") from None
    except OSError as exc:
        raise ConfigError(
            f"cannot securely open configuration file {path}: {exc.strerror or 'I/O error'}"
        ) from None

    try:
        try:
            details = os.fstat(fd)
        except OSError as exc:
            raise ConfigError(
                f"cannot inspect configuration file {path}: {exc.strerror or 'I/O error'}"
            ) from None

        problem: str | None = None
        if not stat.S_ISREG(details.st_mode):
            problem = "is not a regular file"
        elif stat.S_IMODE(details.st_mode) != _CONFIG_FILE_MODE:
            problem = "must have mode 0600"
        if problem:
            raise ConfigError(f"unsafe configuration file {path}: {problem}")

        try:
            stream = os.fdopen(fd, "rb")
            fd = -1
            with stream:
                return stream.read()
        except OSError as exc:
            raise ConfigError(
                f"cannot read configuration file {path}: {exc.strerror or 'I/O error'}"
            ) from None
    finally:
        if fd >= 0:
            os.close(fd)


def _check_state_permissions(database: Path) -> list[str]:
    """Warn about existing state artifacts that can disclose calendar data."""
    artifacts = (
        (database, "state database"),
        (Path(f"{database}-wal"), "state database WAL"),
        (Path(f"{database}-shm"), "state database shared-memory file"),
        (database.with_name(database.name + ".lock"), "state lock file"),
    )
    warnings: list[str] = []
    for artifact, label in artifacts:
        try:
            details = artifact.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            continue
        mode = details.st_mode
        if not stat.S_ISREG(mode):
            warnings.append(f"{label} is not a regular file; inspect it before running ExDAV")
            continue
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            warnings.append(
                f"{label} is group/world accessible (mode {stat.S_IMODE(mode):04o}); "
                "it may contain calendar data, use chmod 600"
            )
    return warnings


def _section(raw: dict[str, Any], name: str) -> dict[str, Any]:
    try:
        value = raw[name]
    except KeyError:
        raise ConfigError(f"missing required configuration section [{name}]") from None
    if not isinstance(value, dict):
        raise ConfigError(f"configuration section [{name}] must be a table")
    return value


def _check_unknown_keys(raw: dict[str, Any]) -> None:
    """Reject unrecognized keys rather than silently ignoring typos."""
    known = {
        "exchange": {"server", "account", "username", "password", "timezone"},
        "caldav": {"type", "url", "username", "password", "calendar"},
        "misc": {"database", "loglevel", "logretention", "timeout"},
    }
    for section, keys in known.items():
        extra = sorted(set(raw.get(section, {})) - keys)
        if extra:
            raise ConfigError(
                f"[{section}] contains unrecognized keys: {', '.join(extra)}; "
                f"supported keys are {', '.join(sorted(keys))}"
            )
    extra_sections = sorted(set(raw) - set(known))
    if extra_sections:
        raise ConfigError(f"unrecognized configuration sections: {', '.join(extra_sections)}")


def _require_str(section: str, data: dict[str, Any], key: str) -> str:
    try:
        value = data[key]
    except KeyError:
        raise ConfigError(f"missing required setting {section}.{key}") from None
    if not isinstance(value, str):
        raise ConfigError(f"{section}.{key} must be a string")
    value = value.strip()
    if not value:
        raise ConfigError(f"{section}.{key} must not be empty")
    return value


def _require_secret(section: str, data: dict[str, Any], key: str) -> _Redacted:
    """Read a nonempty secret without changing any of its characters."""
    try:
        value = data[key]
    except KeyError:
        raise ConfigError(f"missing required setting {section}.{key}") from None
    if not isinstance(value, str):
        raise ConfigError(f"{section}.{key} must be a string")
    if value == "":
        raise ConfigError(f"{section}.{key} must not be empty")
    return _Redacted(value)


def _require_endpoint_str(section: str, data: dict[str, Any], key: str) -> str:
    value = _require_str(section, data, key)
    if value != data[key] or any(char.isspace() for char in value):
        raise ConfigError(f"{section}.{key} must not contain whitespace")
    return value


def _validate_host(value: str, setting: str) -> None:
    """Require an IP literal or a syntactically valid DNS hostname."""
    if not value or "%" in value:
        raise ConfigError(f"{setting} must contain a valid hostname or IP address")

    try:
        ipaddress.ip_address(value)
    except ValueError:
        pass
    else:
        return

    # A dotted decimal-looking value should not fall back to being accepted as
    # a DNS name when it is not a valid IPv4 address.
    if re.fullmatch(r"[0-9.]+", value):
        raise ConfigError(f"{setting} must contain a valid hostname or IP address")

    try:
        ascii_hostname = canonical_host(value)
    except (UnicodeError, ValueError):
        raise ConfigError(f"{setting} must contain a valid hostname or IP address") from None
    if (
        not ascii_hostname
        or len(ascii_hostname) > 253
        or any(not _HOST_LABEL.fullmatch(label) for label in ascii_hostname.split("."))
    ):
        raise ConfigError(f"{setting} must contain a valid hostname or IP address")


def canonical_host(value: str) -> str:
    """Return one comparison spelling for a DNS name or IP address."""
    host = value[:-1] if value.endswith(".") else value
    if not host:
        raise ValueError("empty host")
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass

    # Round-trip A-labels through Unicode so Unicode and already-IDNA forms use
    # the same lower-case wire spelling and malformed A-labels fail closed.
    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
        unicode_host = ascii_host.encode("ascii").decode("idna")
        return unicode_host.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise ValueError("invalid IDNA hostname") from exc


def _validate_mailbox(value: str, setting: str) -> None:
    """Validate the practical dot-atom mailbox form accepted by ExDAV."""
    if len(value) > 254 or value.count("@") != 1:
        raise ConfigError(f"{setting} must be a complete mailbox email address")
    local, domain = value.rsplit("@", 1)
    if len(local) > 64 or not _MAILBOX_LOCAL.fullmatch(local):
        raise ConfigError(f"{setting} must be a complete mailbox email address")
    if not domain or domain.endswith(".") or domain.casefold() == "localhost":
        raise ConfigError(f"{setting} must be a complete mailbox email address")
    try:
        ipaddress.ip_address(domain.strip("[]"))
    except ValueError:
        pass
    else:
        raise ConfigError(f"{setting} must use a DNS mailbox domain, not an IP address")
    if ":" in domain or domain.startswith("[") or domain.endswith("]"):
        raise ConfigError(f"{setting} must use a DNS mailbox domain, not an IP address")
    try:
        ascii_domain = domain.encode("idna").decode("ascii")
        _validate_host(domain, setting)
    except (ConfigError, UnicodeError):
        raise ConfigError(f"{setting} must be a complete mailbox email address") from None
    labels = ascii_domain.split(".")
    if len(labels) < 2 or not any(char.isalpha() for char in labels[-1]):
        raise ConfigError(f"{setting} must use a plausible dot-atom DNS domain containing a dot")


def _require_nonnegative_int(
    section: str, data: dict[str, Any], key: str, default: int, maximum: int
) -> int:
    if key not in data:
        return default
    value = data[key]
    # bool is an int subclass and should not be accepted as a day count.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{section}.{key} must be a nonnegative integer number of days")
    if value < 0:
        raise ConfigError(f"{section}.{key} must be a nonnegative integer number of days")
    if value > maximum:
        raise ConfigError(f"{section}.{key} must not exceed {maximum} days")
    return value


def _parse_exchange(data: dict[str, Any]) -> ExchangeConfig:
    server = _require_endpoint_str("exchange", data, "server")
    try:
        _validate_host(server, "exchange.server")
    except ConfigError:
        raise ConfigError(
            "exchange.server must be a bare valid hostname or IP address, not a URL, "
            "port, path, query, fragment or userinfo"
        ) from None
    # exchangelib interpolates this field into an HTTPS URL. Configuration
    # still requires a bare IPv6 address, but the transport form needs URL
    # brackets to keep its colons from being interpreted as a port delimiter.
    transport_server = f"[{server}]" if ":" in server else server

    account = _require_str("exchange", data, "account")
    _validate_mailbox(account, "exchange.account")

    tz_name = _require_str("exchange", data, "timezone")
    try:
        zoneinfo.ZoneInfo(tz_name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, ModuleNotFoundError):
        raise ConfigError(
            f"exchange.timezone {tz_name!r} is not a known IANA timezone name"
        ) from None

    return ExchangeConfig(
        server=transport_server,
        account=account,
        username=_require_str("exchange", data, "username"),
        password=_require_secret("exchange", data, "password"),
        timezone=tz_name,
    )


def _parse_caldav(data: dict[str, Any]) -> CalDAVConfig:
    server_type = _require_str("caldav", data, "type").lower()
    if server_type not in CALDAV_TYPES:
        raise ConfigError(
            f"caldav.type must be one of {', '.join(CALDAV_TYPES)}; got {server_type!r}"
        )

    url = _require_endpoint_str("caldav", data, "url")
    if len(url) > MAX_CALDAV_HREF_BYTES:
        raise ConfigError(f"caldav.url must not exceed {MAX_CALDAV_HREF_BYTES} encoded bytes")
    try:
        encoded_url = url.encode("utf-8")
    except UnicodeEncodeError:
        raise ConfigError("caldav.url is not valid Unicode") from None
    if len(encoded_url) > MAX_CALDAV_HREF_BYTES:
        raise ConfigError(f"caldav.url must not exceed {MAX_CALDAV_HREF_BYTES} encoded bytes")
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ConfigError(f"caldav.url is not a valid HTTPS URL: {exc}") from None
    if parsed.scheme.lower() != "https" or not parsed.netloc or not hostname:
        # An http:// URL would send Basic credentials in cleartext.
        raise ConfigError("caldav.url must be an HTTPS URL with a nonempty host")
    if "@" in parsed.netloc:
        raise ConfigError("caldav.url must not contain userinfo")
    if "?" in url or "#" in url:
        raise ConfigError("caldav.url must not contain a query or fragment")
    if parsed.netloc.endswith(":") or port == 0:
        raise ConfigError("caldav.url contains an invalid port")
    _validate_host(hostname, "caldav.url")

    username = _require_str("caldav", data, "username")
    if server_type == "mailcow":
        _validate_mailbox(username, "caldav.username")

    return CalDAVConfig(
        type=server_type,
        # WebDAV collection URLs may distinguish the slash form. Redirects are
        # deliberately refused, so preserve the operator's canonical endpoint
        # byte-for-byte rather than manufacturing a different request target.
        url=url,
        username=username,
        password=_require_secret("caldav", data, "password"),
        calendar=_require_str("caldav", data, "calendar"),
    )


def _parse_misc(data: dict[str, Any], base_dir: Path) -> MiscConfig:
    database_value = _require_str("misc", data, "database")
    raw_database_value = data["database"]
    if isinstance(raw_database_value, str) and any(
        not char.isprintable() for char in raw_database_value
    ):
        raise ConfigError("misc.database must not contain NUL or control characters")
    if database_value.startswith("~"):
        raise ConfigError("misc.database must not use a tilde-based path")
    if database_value.rsplit(os.sep, 1)[-1] in {"", ".", ".."}:
        raise ConfigError("misc.database must name a file")
    try:
        database = Path(database_value)
        if not database.is_absolute():
            # Resolve against the config file, so cron's working directory is
            # irrelevant and a relative path always names the same database.
            database = base_dir / database
        database.with_name(database.name + ".lock")
        os.fsencode(database)
    except (OSError, UnicodeError, ValueError):
        raise ConfigError("misc.database is not a usable file path") from None
    try:
        database_details = database.lstat()
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        raise ConfigError("misc.database is not a usable file path") from None
    else:
        if not stat.S_ISREG(database_details.st_mode):
            raise ConfigError("misc.database must name a regular file")

    loglevel = data.get("loglevel", _DEFAULTS["loglevel"])
    if not isinstance(loglevel, str):
        raise ConfigError("misc.loglevel must be a string")
    loglevel = loglevel.strip().upper()
    if loglevel not in LOG_LEVELS:
        raise ConfigError(f"misc.loglevel must be one of {', '.join(LOG_LEVELS)}")

    timeout = data.get("timeout", _DEFAULTS["timeout"])
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
        raise ConfigError("misc.timeout must be a positive integer number of seconds")
    if timeout > MAX_TIMEOUT_SECONDS:
        raise ConfigError(f"misc.timeout must not exceed {MAX_TIMEOUT_SECONDS} seconds")

    return MiscConfig(
        database=database,
        loglevel=loglevel,
        logretention=_require_nonnegative_int(
            "misc",
            data,
            "logretention",
            _DEFAULTS["logretention"],
            MAX_LOG_RETENTION_DAYS,
        ),
        timeout=timeout,
    )
