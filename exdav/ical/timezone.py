"""Small IANA timezone helpers for recurring iCalendar output."""

from __future__ import annotations

import datetime as dt
import importlib.metadata
from functools import lru_cache
from pathlib import Path
from zoneinfo import TZPATH, ZoneInfo, ZoneInfoNotFoundError

from icalendar import Timezone

from ..errors import BlockedError


def tzdata_version() -> str:
    """Return the selected system or package tzdata release identifier."""
    version: str | None = None
    for root in map(Path, TZPATH):
        source = root / "tzdata.zi"
        try:
            with source.open("r", encoding="utf-8") as stream:
                first_line = stream.readline().strip()
        except OSError:
            continue
        if first_line.startswith("# version "):
            version = first_line.removeprefix("# version ").strip()
            break
    if version is None:
        try:
            version = importlib.metadata.version("tzdata")
        except importlib.metadata.PackageNotFoundError:
            version = "system-unknown"
    return version


@lru_cache(maxsize=128)
def _vtimezone_bytes(tzid: str) -> bytes:
    try:
        zone = ZoneInfo(tzid)
    except (ZoneInfoNotFoundError, ValueError, ModuleNotFoundError):
        raise BlockedError(f"Exchange timezone {tzid!r} is not a known IANA timezone") from None
    component = Timezone.from_tzinfo(
        zone,
        tzid=tzid,
        first_date=dt.date(1970, 1, 1),
        last_date=dt.date(2100, 1, 1),
    )
    component.pop("COMMENT", None)
    return component.to_ical()


def standard_vtimezone(tzid: str) -> Timezone:
    """Return a fresh library-generated VTIMEZONE for one IANA TZID."""
    value = Timezone.from_ical(_vtimezone_bytes(tzid))
    if not isinstance(value, Timezone):
        raise BlockedError(f"could not generate VTIMEZONE for {tzid!r}")
    return value
