"""Exact EWS recurrence to RFC 5545 translation."""

from __future__ import annotations

import calendar
import datetime as dt
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from exchangelib.recurrence import (
    AbsoluteMonthlyPattern,
    AbsoluteYearlyPattern,
    DailyPattern,
    EndDatePattern,
    NoEndPattern,
    NumberedPattern,
    RelativeMonthlyPattern,
    RelativeYearlyPattern,
    WeeklyPattern,
)

from .conversion import to_python_point

_MONTH_NUMBERS = {
    name: number
    for number, name in enumerate(
        (
            "January",
            "February",
            "March",
            "April",
            "May",
            "June",
            "July",
            "August",
            "September",
            "October",
            "November",
            "December",
        ),
        start=1,
    )
}
_WEEKDAYS = {
    "Monday": "MO",
    "Tuesday": "TU",
    "Wednesday": "WE",
    "Thursday": "TH",
    "Friday": "FR",
    "Saturday": "SA",
    "Sunday": "SU",
}
_RFC_WEEKDAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
_WEEKDAY_CODES = {
    1: ("MO",),
    2: ("TU",),
    3: ("WE",),
    4: ("TH",),
    5: ("FR",),
    6: ("SA",),
    7: ("SU",),
    8: _RFC_WEEKDAYS,
    9: ("MO", "TU", "WE", "TH", "FR"),
    10: ("SA", "SU"),
}
_COMPOSITE_WEEKDAYS = {
    "Day": _RFC_WEEKDAYS,
    "Weekday": ("MO", "TU", "WE", "TH", "FR"),
    "WeekendDay": ("SA", "SU"),
}
_WEEK_ORDINALS = {"First": 1, "Second": 2, "Third": 3, "Fourth": 4, "Last": -1}
_WEEK_ORDINAL_CODES = {1: 1, 2: 2, 3: 3, 4: 4, 5: -1}


def recurrence_rrule(
    recurrence: object, item_start: object, start_timezone: str | None = None
) -> str | None:
    """Translate an EWS recurrence only when RFC 5545 is semantically exact."""
    if recurrence is None:
        return None
    pattern = getattr(recurrence, "pattern", None)
    boundary = getattr(recurrence, "boundary", None)

    try:
        parts = recurrence_pattern_parts(pattern)
        ending = recurrence_boundary_part(boundary, item_start, start_timezone)
    except (AttributeError, TypeError, ValueError, OverflowError, ZoneInfoNotFoundError):
        return None
    if parts is None or ending is None:
        return None
    if ending:
        parts.append(ending)
    return ";".join(parts)


def recurrence_pattern_parts(pattern: object) -> list[str] | None:
    if isinstance(pattern, DailyPattern):
        return ["FREQ=DAILY", f"INTERVAL={int(pattern.interval)}"]

    if isinstance(pattern, WeeklyPattern):
        raw_weekdays = pattern.weekdays
        weekday_values = (
            (raw_weekdays,) if isinstance(raw_weekdays, (int, str)) else raw_weekdays
        )
        weekdays: list[str] = []
        for value in weekday_values:
            expanded = weekday_names(value)
            if expanded is None:
                return None
            weekdays.extend(expanded)
        weekdays = list(dict.fromkeys(weekdays))
        if not weekdays:
            return None
        week_start = weekday_name(pattern.first_day_of_week)
        if week_start is None:
            return None
        return [
            "FREQ=WEEKLY",
            f"INTERVAL={int(pattern.interval)}",
            "BYDAY=" + ",".join(weekdays),
            f"WKST={week_start}",
        ]

    if isinstance(pattern, AbsoluteMonthlyPattern):
        day = int(pattern.day_of_month)
        month_days = substituting_month_day_parts(day, minimum_days=28)
        if month_days is None:
            return None
        return [
            "FREQ=MONTHLY",
            f"INTERVAL={int(pattern.interval)}",
            *month_days,
        ]

    if isinstance(pattern, RelativeMonthlyPattern):
        relative = relative_weekday_parts(pattern.weekday, pattern.week_number)
        if relative is None:
            return None
        return ["FREQ=MONTHLY", f"INTERVAL={int(pattern.interval)}", *relative]

    if isinstance(pattern, AbsoluteYearlyPattern):
        month = month_number(pattern.month)
        day = int(pattern.day_of_month)
        if month is None:
            return None
        common_days = calendar.monthrange(2023, month)[1]
        leap_days = calendar.monthrange(2024, month)[1]
        month_days = substituting_month_day_parts(
            day, minimum_days=min(common_days, leap_days)
        )
        if month_days is None:
            return None
        return ["FREQ=YEARLY", f"BYMONTH={month}", *month_days]

    if isinstance(pattern, RelativeYearlyPattern):
        month = month_number(pattern.month)
        relative = relative_weekday_parts(pattern.weekday, pattern.week_number)
        if month is None or relative is None:
            return None
        return ["FREQ=YEARLY", f"BYMONTH={month}", *relative]

    return None


def recurrence_boundary_part(
    boundary: object, item_start: object, start_timezone: str | None = None
) -> str | None:
    if isinstance(boundary, NoEndPattern):
        return ""
    if isinstance(boundary, NumberedPattern):
        number = int(boundary.number)
        return f"COUNT={number}" if number > 0 else None
    if not isinstance(boundary, EndDatePattern):
        return None

    converted_start = to_python_point(item_start)
    converted_end = to_python_point(boundary.end)
    if converted_end is None:
        return None
    if isinstance(converted_start, dt.datetime):
        if converted_start.tzinfo is None or start_timezone is None:
            return None
        recurrence_zone = ZoneInfo(start_timezone)
        local_start = converted_start.astimezone(recurrence_zone)
        if isinstance(converted_end, dt.datetime):
            if converted_end.tzinfo is None:
                return None
            end_day = converted_end.astimezone(recurrence_zone).date()
        else:
            end_day = converted_end
        local_until = dt.datetime(
            end_day.year,
            end_day.month,
            end_day.day,
            local_start.hour,
            local_start.minute,
            local_start.second,
            local_start.microsecond,
            tzinfo=recurrence_zone,
            fold=local_start.fold,
        )
        return "UNTIL=" + local_until.astimezone(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    if isinstance(converted_start, dt.date):
        end_day = converted_end.date() if isinstance(converted_end, dt.datetime) else converted_end
        return "UNTIL=" + end_day.strftime("%Y%m%d")
    return None


def relative_weekday_parts(weekday: object, week_number: object) -> list[str] | None:
    ordinal = enum_value(week_number, _WEEK_ORDINALS, _WEEK_ORDINAL_CODES)
    if ordinal is None:
        return None
    values = weekday_names(weekday)
    if values is None:
        return None
    if len(values) == 1:
        return [f"BYDAY={ordinal}{values[0]}"]
    return ["BYDAY=" + ",".join(values), f"BYSETPOS={ordinal}"]


def substituting_month_day_parts(day: int, *, minimum_days: int) -> list[str] | None:
    """Represent EWS's 'use the month's last day' rule exactly."""
    if not 1 <= day <= 31 or not 1 <= minimum_days <= 31:
        return None
    if day <= minimum_days:
        return [f"BYMONTHDAY={day}"]
    candidates = ",".join(str(value) for value in range(minimum_days, day + 1))
    return [f"BYMONTHDAY={candidates}", "BYSETPOS=-1"]


def month_number(value: object) -> int | None:
    if isinstance(value, int):
        return value if 1 <= value <= 12 else None
    if str(value).isdigit():
        number = int(str(value))
        return number if 1 <= number <= 12 else None
    return _MONTH_NUMBERS.get(str(value))


def weekday_name(value: object) -> str | None:
    values = weekday_names(value)
    return values[0] if values is not None and len(values) == 1 else None


def weekday_names(value: object) -> tuple[str, ...] | None:
    name = str(value)
    if isinstance(value, int) or name.isdigit():
        return _WEEKDAY_CODES.get(int(name))
    simple = _WEEKDAYS.get(name)
    if simple is not None:
        return (simple,)
    return _COMPOSITE_WEEKDAYS.get(name)


def enum_value(
    value: object, values: dict[str, int], numeric_values: dict[int, int]
) -> int | None:
    name = str(value)
    if isinstance(value, int) or name.isdigit():
        return numeric_values.get(int(name))
    return values.get(str(value))
