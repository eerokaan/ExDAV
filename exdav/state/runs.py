"""Run history repository."""

from __future__ import annotations

import json
from typing import Any

from ..models import RunCounters, RunMode, RunStatus, new_uuid
from .core import StateCore
from .rows import to_iso, utcnow


class RunsMixin(StateCore):
    def begin_run(self, mode: RunMode) -> str:
        run_id = new_uuid()
        self.conn.execute(
            "INSERT INTO runs (run_id, mode, started_at, status) VALUES (?, ?, ?, ?)",
            (run_id, str(mode), to_iso(utcnow()), str(RunStatus.RUNNING)),
        )
        return run_id

    def finalize_run(
        self,
        run_id: str,
        *,
        status: RunStatus,
        counters: RunCounters,
    ) -> None:
        self.conn.execute(
            "UPDATE runs SET ended_at = ?, status = ?, counters = ? WHERE run_id = ?",
            (
                to_iso(utcnow()),
                str(status),
                json.dumps(counters.as_dict(), sort_keys=True),
                run_id,
            ),
        )
        self.prune_runs()

    def last_run(self) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM runs ORDER BY started_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
        return None if row is None else dict(row)

    def prune_runs(self, keep: int = 200) -> None:
        self.conn.execute(
            "DELETE FROM runs WHERE run_id NOT IN "
            "(SELECT run_id FROM runs ORDER BY started_at DESC, rowid DESC LIMIT ?)",
            (keep,),
        )
