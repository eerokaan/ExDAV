"""Exchange field registration and read-only field sets."""

from __future__ import annotations

from exchangelib import ExtendedProperty
from exchangelib.items import CalendarItem as CalendarItemModel
from exchangelib.version import EXCHANGE_2010


class _AppointmentStartWhole(ExtendedProperty):
    """PidLidAppointmentStartWhole, before CalendarItem all-day conversion."""

    distinguished_property_set_id = "Appointment"
    property_id = 0x820D
    property_type = "SystemTime"


class _AppointmentEndWhole(ExtendedProperty):
    """PidLidAppointmentEndWhole, the authoritative exclusive end instant."""

    distinguished_property_set_id = "Appointment"
    property_id = 0x820E
    property_type = "SystemTime"


_RAW_START_FIELD = "exdav_appointment_start_whole"
_RAW_END_FIELD = "exdav_appointment_end_whole"


def _register_extended_field(name: str, value_cls: type[ExtendedProperty]) -> None:
    """Register one EWS extended field with the versions ExDAV supports."""
    CalendarItemModel.register(name, value_cls)
    # CalendarItem.register() cannot accept version metadata. These PidLid
    # properties predate Exchange 2010, which is ExDAV's oldest supported EWS
    # release, so make that support explicit for _supported_fields().
    CalendarItemModel.get_field_by_fieldname(name).supported_from = EXCHANGE_2010


_register_extended_field(_RAW_START_FIELD, _AppointmentStartWhole)
_register_extended_field(_RAW_END_FIELD, _AppointmentEndWhole)

#: Identity fields requested for every item on every run.
INVENTORY_FIELDS = (
    "id",
    "changekey",
    "uid",
    "type",
)

#: ``text_body`` is Exchange 2013 and newer only (supported_from 15.0.0.0), so
#: it is added at runtime once the server version is known. ``body`` is always
#: requested as the fallback source for the description.
TEXT_BODY_FIELD = "text_body"

DETAIL_FIELDS = (
    "id",
    "changekey",
    "uid",
    "type",
    "subject",
    "body",
    "location",
    "categories",
    "sensitivity",
    "legacy_free_busy_status",
    "is_all_day",
    "is_cancelled",
    "start",
    "end",
    "_start_timezone",
    "_end_timezone",
    _RAW_START_FIELD,
    _RAW_END_FIELD,
    "datetime_created",
    "last_modified_time",
    "appointment_sequence_number",
    "recurrence",
    "modified_occurrences",
    "deleted_occurrences",
    "mime_content",
)
