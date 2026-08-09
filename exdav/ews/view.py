"""Recurring-occurrence to master attribution."""

from __future__ import annotations

from typing import Any

from exchangelib import CalendarItem
from exchangelib.items import CalendarItem as CalendarItemModel

from .common import EWS_EXCEPTION, EWS_OCCURRENCE, OccurrenceRef, chunks


class ViewMixin:
    _acct: Any
    _fldr: Any
    _chunk_size: int

    def resolve_master_ids(self, occurrences: list[OccurrenceRef]) -> dict[str, str]:
        """Map occurrence ItemIds to recurring-master ItemIds."""
        resolved: dict[str, str] = {}
        for batch in chunks(occurrences, self._chunk_size):
            probes = []
            order: list[str] = []
            for ref in batch:
                if ref.item_type not in (EWS_OCCURRENCE, EWS_EXCEPTION):
                    continue
                item = CalendarItem(
                    account=self._acct,
                    folder=self._fldr,
                    id=ref.ews_id,
                    changekey=ref.changekey,
                )
                probes.append(item.recurring_master())
                order.append(ref.ews_id)
            if not probes:
                continue
            try:
                results = list(
                    self._acct.fetch(
                        ids=probes,
                        folder=self._fldr,
                        only_fields=["id", "changekey", "uid"],
                        chunk_size=self._chunk_size,
                    )
                )
            except Exception:  # noqa: BLE001 - incomplete attribution fails the caller closed
                continue
            if len(results) != len(order):
                continue
            for occurrence_id, item in zip(order, results, strict=True):
                if isinstance(item, CalendarItemModel) and item.id:
                    resolved[occurrence_id] = str(item.id)
        return resolved
