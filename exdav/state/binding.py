"""Job binding and synchronization metadata repository."""

from __future__ import annotations

import datetime as dt
import sqlite3

from ..errors import StateError
from ..models import JobBinding, RenderStatus
from .core import StateCore
from .rows import from_iso_datetime, to_iso, utcnow
from .schema import SCHEMA_VERSION


class BindingMixin(StateCore):
    def _validate_job_row(self) -> None:
        rows = self.conn.execute(
            "SELECT id FROM job"
        ).fetchall()
        try:
            wrong_id = bool(rows and int(rows[0]["id"]) != 1)
        except (TypeError, ValueError):
            wrong_id = True
        if len(rows) > 1 or wrong_id:
            raise StateError(f"database contains a malformed ExDAV schema v{SCHEMA_VERSION} job row")

    def get_binding(self) -> JobBinding | None:
        row = self.conn.execute(
            "SELECT exchange_server, exchange_account, exchange_folder_id, "
            "caldav_type, caldav_origin, caldav_href FROM job WHERE id = 1"
        ).fetchone()
        if row is None:
            return None
        return JobBinding(
            exchange_server=row["exchange_server"],
            exchange_account=row["exchange_account"],
            exchange_folder_id=row["exchange_folder_id"],
            caldav_type=row["caldav_type"],
            caldav_origin=row["caldav_origin"],
            caldav_href=row["caldav_href"],
        )

    def create_binding(self, binding: JobBinding) -> None:
        self.conn.execute(
            "INSERT INTO job (id, exchange_server, exchange_account, "
            "exchange_folder_id, caldav_type, caldav_origin, caldav_href) "
            "VALUES (1, ?, ?, ?, ?, ?, ?)",
            (
                binding.exchange_server,
                binding.exchange_account,
                binding.exchange_folder_id,
                binding.caldav_type,
                binding.caldav_origin,
                binding.caldav_href,
            ),
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO sync_state (id, delta_token) VALUES (1, NULL)"
        )

    def get_tzdata_version(self) -> str | None:
        row = self._sync_row()
        if row is None:
            return None
        value = row["tzdata_version"]
        return str(value) if value else None

    def set_tzdata_version(self, version: str) -> None:
        if not version:
            raise StateError("tzdata version must not be empty")
        self.conn.execute(
            "INSERT INTO sync_state (id, tzdata_version) VALUES (1, ?) "
            "ON CONFLICT (id) DO UPDATE SET tzdata_version = excluded.tzdata_version",
            (version,),
        )

    def invalidate_all_renders(self) -> int:
        """Force every event to be re-rendered while retaining last-good bytes."""
        cur = self.conn.execute(
            "UPDATE events SET render_status = ?, render_error = NULL "
            "WHERE tombstoned = 0 AND (render_status != ? OR render_error IS NOT NULL)",
            (str(RenderStatus.PENDING), str(RenderStatus.PENDING)),
        )
        return cur.rowcount or 0

    def _sync_row(self) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM sync_state WHERE id = 1").fetchone()

    def get_delta_token(self) -> str | None:
        row = self._sync_row()
        return None if row is None else row["delta_token"]

    def set_delta_token(self, token: str | None) -> None:
        self.conn.execute(
            "INSERT INTO sync_state (id, delta_token) VALUES (1, ?) "
            "ON CONFLICT (id) DO UPDATE SET delta_token = excluded.delta_token",
            (token,),
        )

    def next_inventory_generation(self) -> int:
        row = self._sync_row()
        generation = 1 if row is None else int(row["inventory_generation"]) + 1
        self.conn.execute(
            "INSERT INTO sync_state (id, inventory_generation) VALUES (1, ?) "
            "ON CONFLICT (id) DO UPDATE SET inventory_generation = excluded.inventory_generation",
            (generation,),
        )
        return generation

    def get_inventory_generation(self) -> int:
        row = self._sync_row()
        return 0 if row is None else int(row["inventory_generation"])

    def get_last_success(self) -> dt.datetime | None:
        row = self._sync_row()
        return None if row is None else from_iso_datetime(row["last_success_at"])

    def mark_success(self, when: dt.datetime | None = None) -> None:
        """Advance the last-successful-convergence marker."""
        self.conn.execute(
            "INSERT INTO sync_state (id, last_success_at) VALUES (1, ?) "
            "ON CONFLICT (id) DO UPDATE SET last_success_at = excluded.last_success_at",
            (to_iso(when or utcnow()),),
        )
