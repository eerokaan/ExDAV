"""GetItem detail fetches and conversion to immutable source records."""

from __future__ import annotations

from typing import Any

from exchangelib.errors import ErrorItemNotFound
from exchangelib.items import CalendarItem as CalendarItemModel
from exchangelib.properties import ItemId

from ..errors import ExchangeError, TransientError
from ..logging import get_logger
from ..models import OccurrenceDetail, SourceDetail
from .common import (
    EWS_RECURRING_MASTER,
    EWS_SINGLE,
    MAX_DETAIL_IDS,
    MIME_CONVERSION_ERRORS,
    chunks,
    classify_exception,
)
from .conversion import (
    body_text,
    calendar_item_points,
    calendar_timezone_key,
    deleted_occurrence_start,
    to_aware_datetime,
)
from .recurrence import recurrence_rrule

log = get_logger("exchange")


class DetailMixin:
    """Detail fetch methods mixed into the reader façade."""

    _acct: Any
    _fldr: Any
    _chunk_size: int
    _detail_fields: Any

    def fetch_details(
        self, ews_ids: list[str]
    ) -> tuple[dict[str, SourceDetail], dict[str, Exception]]:
        """Fetch full detail for specific items, in bounded batches.

        IDs are sent without changekeys: a stale changekey would make the
        server reject the read, and the current version is exactly what is
        wanted here.
        """
        details: dict[str, SourceDetail] = {}
        errors: dict[str, Exception] = {}
        if not ews_ids:
            return details, errors

        requested = list(dict.fromkeys(ews_ids))
        deferred = requested[MAX_DETAIL_IDS:]
        requested = requested[:MAX_DETAIL_IDS]
        if deferred:
            log.warning(
                f"detail ID budget reached; deferring {len(deferred)} deduplicated IDs"
            )
            for ews_id in deferred:
                errors[ews_id] = TransientError("detail fetch deferred by run budget")

        for batch in chunks(requested, self._chunk_size):
            ids = [ItemId(id=i, changekey=None) for i in batch]
            try:
                results = list(
                    self._acct.fetch(
                        ids=ids,
                        folder=self._fldr,
                        only_fields=self._detail_fields(),
                        chunk_size=self._chunk_size,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                if isinstance(exc, MIME_CONVERSION_ERRORS):
                    for ews_id in batch:
                        detail, error = self._retry_detail_without_mime(ews_id, exc)
                        if detail is not None:
                            details[ews_id] = detail
                        elif error is not None:
                            errors[ews_id] = error
                    continue
                classified = classify_exception(exc)
                for ews_id in batch:
                    errors[ews_id] = classified
                continue

            if len(results) != len(batch):
                error = TransientError(
                    "Exchange returned an unexpected number of detail fetch results"
                )
                for ews_id in batch:
                    errors[ews_id] = error
                continue

            for ews_id, item in zip(batch, results, strict=True):
                if isinstance(item, ErrorItemNotFound):
                    # A race with a concurrent change, not proof of deletion.
                    # The next complete generation decides.
                    errors[ews_id] = TransientError("item not found during detail fetch")
                    continue
                if isinstance(item, MIME_CONVERSION_ERRORS):
                    detail, error = self._retry_detail_without_mime(ews_id, item)
                    if detail is not None:
                        details[ews_id] = detail
                    elif error is not None:
                        errors[ews_id] = error
                    continue
                if isinstance(item, Exception):
                    errors[ews_id] = classify_exception(item)
                    continue
                if not isinstance(item, CalendarItemModel):
                    errors[ews_id] = ExchangeError("fetched item is not a calendar item")
                    continue
                try:
                    details[ews_id] = self._to_source_detail(item)
                except Exception as exc:  # noqa: BLE001
                    errors[ews_id] = classify_exception(exc)

            for ews_id in batch:
                if ews_id not in details and ews_id not in errors:
                    errors[ews_id] = TransientError("Exchange omitted an item from detail fetch")

        return details, errors

    def _retry_detail_without_mime(
        self, ews_id: str, conversion_error: BaseException
    ) -> tuple[SourceDetail | None, Exception | None]:
        """Retry a MIME conversion failure only when structured fields are sufficient."""
        try:
            results = list(
                self._acct.fetch(
                    ids=[ItemId(id=ews_id, changekey=None)],
                    folder=self._fldr,
                    only_fields=self._detail_fields(include_mime_content=False),
                    chunk_size=self._chunk_size,
                )
            )
        except Exception as exc:  # noqa: BLE001
            return None, classify_exception(exc)

        if len(results) != 1:
            return None, TransientError(
                "Exchange returned an unexpected number of detail fallback results"
            )
        item = results[0]
        if isinstance(item, ErrorItemNotFound):
            return None, TransientError("item not found during detail fetch")
        if isinstance(item, Exception):
            return None, classify_exception(item)
        if not isinstance(item, CalendarItemModel):
            return None, ExchangeError("fetched item is not a calendar item")
        if item.type == EWS_RECURRING_MASTER or item.recurrence is not None:
            return None, classify_exception(conversion_error)
        try:
            return self._to_source_detail(item), None
        except Exception as exc:  # noqa: BLE001
            return None, classify_exception(exc)

    def _to_source_detail(self, item: CalendarItemModel) -> SourceDetail:
        item_type = item.type or EWS_SINGLE
        is_recurring = item_type == EWS_RECURRING_MASTER or item.recurrence is not None
        start_timezone = calendar_timezone_key(item, "start")
        end_timezone = calendar_timezone_key(item, "end")
        start, end = calendar_item_points(
            item,
            start_timezone=start_timezone,
            end_timezone=end_timezone,
        )

        modified: list[OccurrenceDetail] = []
        occurrence_ids: list[str] = []
        for occ in item.modified_occurrences or ():
            occ_id = getattr(occ, "id", None)
            if occ_id:
                occurrence_ids.append(str(occ_id))
            modified.append(
                OccurrenceDetail(
                    ews_id=str(occ_id) if occ_id else None,
                    changekey=getattr(occ, "changekey", None),
                    original_start=to_aware_datetime(getattr(occ, "original_start", None)),
                    start=to_aware_datetime(getattr(occ, "start", None)),
                    end=to_aware_datetime(getattr(occ, "end", None)),
                )
            )

        deleted_starts = tuple(
            deleted_occurrence_start(occ) for occ in (item.deleted_occurrences or ())
        )

        recurrence_rule = None
        if is_recurring:
            recurrence_rule = recurrence_rrule(item.recurrence, item.start, start_timezone)

        return SourceDetail(
            ews_id=str(item.id),
            changekey=item.changekey,
            source_uid=item.uid,
            mime_content=bytes(item.mime_content) if item.mime_content else None,
            subject=item.subject,
            body_text=body_text(item),
            location=item.location,
            categories=tuple(item.categories or ()),
            sensitivity=item.sensitivity,
            free_busy_status=item.legacy_free_busy_status,
            is_all_day=bool(item.is_all_day),
            is_cancelled=bool(item.is_cancelled),
            start=start,
            end=end,
            start_timezone=start_timezone,
            end_timezone=end_timezone,
            created=to_aware_datetime(item.datetime_created),
            last_modified=to_aware_datetime(item.last_modified_time),
            sequence=item.appointment_sequence_number,
            is_recurring=is_recurring,
            recurrence_rrule=recurrence_rule,
            modified_occurrences=tuple(modified),
            deleted_occurrence_starts=deleted_starts,
            occurrence_ews_ids=tuple(dict.fromkeys(occurrence_ids)),
        )
