"""Connection lifecycle, schema initialization, and transaction ownership."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Self

from ..errors import StateError
from ..lock import _private_file_umask
from ..models import (
    DesiredResource,
    JobBinding,
    LocalEvent,
    Operation,
)
from .schema import (
    SCHEMA_VERSION,
    _SCHEMA,
    _expected_schema_shape,
    _schema_shape,
    _split_statements,
)

_PRIVATE_DIRECTORY_MODE = 0o700


class _StateCursor(sqlite3.Cursor):
    """Translate failures that SQLite reports while rows are being fetched."""

    def execute(self, sql: str, parameters: Any = (), /) -> Self:
        try:
            super().execute(sql, parameters)
        except sqlite3.Error as exc:
            raise StateError(f"database operation failed: {exc}") from None
        return self

    def executemany(self, sql: str, parameters: Any, /) -> Self:
        try:
            super().executemany(sql, parameters)
        except sqlite3.Error as exc:
            raise StateError(f"database operation failed: {exc}") from None
        return self

    def fetchone(self) -> Any:
        try:
            return super().fetchone()
        except sqlite3.Error as exc:
            raise StateError(f"database read failed: {exc}") from None

    def fetchall(self) -> list[Any]:
        try:
            return super().fetchall()
        except sqlite3.Error as exc:
            raise StateError(f"database read failed: {exc}") from None

    def __next__(self) -> Any:
        try:
            return super().__next__()
        except sqlite3.Error as exc:
            raise StateError(f"database read failed: {exc}") from None


class _StateConnection(sqlite3.Connection):
    """Create translating cursors for every state operation."""

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        try:
            return self.cursor(factory=_StateCursor).execute(sql, parameters)
        except sqlite3.Error as exc:
            raise StateError(f"database operation failed: {exc}") from None

    def executemany(self, sql: str, parameters: Any, /) -> sqlite3.Cursor:
        try:
            return self.cursor(factory=_StateCursor).executemany(sql, parameters)
        except sqlite3.Error as exc:
            raise StateError(f"database operation failed: {exc}") from None


class StateCore:
    """Own exactly one main-thread-confined SQLite connection."""

    def __init__(self, path: Path, *, busy_timeout_ms: int = 15000) -> None:
        self._path = Path(path)
        self._busy_timeout_ms = busy_timeout_ms
        self._conn: sqlite3.Connection | None = None
        self._depth = 0
        self._existed_before_open = False

    @property
    def in_transaction(self) -> bool:
        """True while a write transaction is open."""
        self._require_main_thread()
        return self._depth > 0

    @staticmethod
    def _require_main_thread() -> None:
        if threading.current_thread() is not threading.main_thread():
            raise StateError(
                "state store may only be opened and used on the main thread"
            )

    def open(self) -> None:
        self._require_main_thread()
        if self._conn is not None:
            return
        conn: sqlite3.Connection | None = None
        with _private_file_umask(StateError):
            try:
                self._path.parent.mkdir(mode=_PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)
            except OSError as exc:
                raise StateError(
                    f"cannot create directory for database {self._path}: {exc.strerror}"
                ) from None
            self._existed_before_open = self._path.exists()

            try:
                conn = sqlite3.connect(
                    self._path,
                    timeout=self._busy_timeout_ms / 1000,
                    isolation_level=None,
                    check_same_thread=True,
                    factory=_StateConnection,
                )
            except sqlite3.Error as exc:
                raise StateError(f"cannot open database {self._path}: {exc}") from None

            conn.row_factory = sqlite3.Row
            self._conn = conn
            try:
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute(f"PRAGMA busy_timeout = {int(self._busy_timeout_ms)}")
                self.initialize_schema()
                mode = str(conn.execute("PRAGMA journal_mode = WAL").fetchone()[0])
                if mode.casefold() != "wal":
                    raise StateError(f"database {self._path} could not enter WAL mode")
                conn.execute("PRAGMA synchronous = FULL")

                # Force SQLite to create WAL/SHM under the private umask.
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("ROLLBACK")
            except StateError:
                conn.close()
                self._conn = None
                raise
            except sqlite3.Error as exc:
                conn.close()
                self._conn = None
                raise StateError(f"cannot configure database {self._path}: {exc}") from None

    def close(self) -> None:
        self._require_main_thread()
        if self._conn is None:
            return
        try:
            with suppress(sqlite3.Error):
                self._conn.close()
        finally:
            self._conn = None

    def __enter__(self) -> Self:
        self.open()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @property
    def conn(self) -> sqlite3.Connection:
        self._require_main_thread()
        if self._conn is None:
            raise StateError("database is not open")
        return self._conn

    def initialize_schema(self) -> None:
        try:
            version = int(self.conn.execute("PRAGMA user_version").fetchone()[0])
            if version == SCHEMA_VERSION:
                if _schema_shape(self.conn) != _expected_schema_shape(_SCHEMA):
                    raise StateError(
                        f"database schema does not exactly match ExDAV schema v{SCHEMA_VERSION}; "
                        "restore the matching database or initialize a new job"
                    )
                self._validate_job_row()
                return
            if version != 0:
                raise StateError(
                    f"database schema version {version} is unsupported; "
                    "restore the matching database or initialize a new job"
                )
            if self._existed_before_open:
                raise StateError(
                    "pre-existing database has schema version 0; restore the matching "
                    "database or remove it only when intentionally initializing a new job"
                )
            foreign = self.conn.execute(
                "SELECT type, name FROM sqlite_schema ORDER BY type, name"
            ).fetchall()
            if foreign:
                raise StateError(
                    "new database path contains foreign SQLite objects; "
                    "initialize the job at an unused path"
                )

            with self.transaction():
                for statement in _split_statements(_SCHEMA):
                    self.conn.execute(statement)
                self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                if _schema_shape(self.conn) != _expected_schema_shape(_SCHEMA):
                    raise StateError(
                        f"database schema initialization produced an invalid v{SCHEMA_VERSION} schema; "
                        "remove the incomplete database before retrying"
                )
            self._validate_job_row()
            if _schema_shape(self.conn) != _expected_schema_shape(_SCHEMA):
                raise StateError(
                    f"database schema initialization produced an invalid v{SCHEMA_VERSION} schema; "
                    "remove the incomplete database before retrying"
                )
        except StateError:
            raise
        except sqlite3.Error as exc:
            raise StateError(
                f"database schema validation or initialization failed: {exc}; "
                "restore the matching database or remove an incomplete new database"
            ) from None

    def integrity_check(self) -> list[str]:
        try:
            rows = self.conn.execute("PRAGMA integrity_check").fetchall()
        except sqlite3.Error as exc:
            return [f"integrity check failed: {exc}"]
        problems = [row[0] for row in rows if row[0] != "ok"]
        try:
            fk_rows = self.conn.execute("PRAGMA foreign_key_check").fetchall()
        except sqlite3.Error as exc:
            problems.append(f"foreign key check failed: {exc}")
        else:
            problems.extend(
                f"foreign key violation in {row[0]} (rowid {row[1]})" for row in fk_rows
            )
        return problems

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """An explicit write transaction. Nesting reuses the outer one."""
        conn = self.conn
        if self._depth:
            self._depth += 1
            try:
                yield conn
            except sqlite3.Error as exc:
                raise StateError(f"database transaction failed: {exc}") from None
            finally:
                self._depth -= 1
            return

        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            raise StateError(f"database transaction could not start: {exc}") from None
        self._depth = 1
        try:
            yield conn
        except sqlite3.Error as exc:
            self._depth = 0
            with suppress(sqlite3.Error, StateError):
                conn.execute("ROLLBACK")
            raise StateError(f"database transaction failed: {exc}") from None
        except BaseException:
            self._depth = 0
            with suppress(sqlite3.Error, StateError):
                conn.execute("ROLLBACK")
            raise
        else:
            self._depth = 0
            try:
                conn.execute("COMMIT")
            except (sqlite3.Error, StateError) as exc:
                with suppress(sqlite3.Error, StateError):
                    conn.execute("ROLLBACK")
                raise StateError(f"database commit failed: {exc}") from None

    # Implemented by repository mixins before StateCore in the façade MRO.
    def _validate_job_row(self) -> None:
        raise NotImplementedError

    def get_binding(self) -> JobBinding | None:
        raise NotImplementedError

    def get_event(self, event_uuid: str) -> LocalEvent | None:
        raise NotImplementedError

    def get_desired(self, event_uuid: str) -> DesiredResource | None:
        raise NotImplementedError

    def _unfinished_operations(self) -> list[Operation]:
        raise NotImplementedError

    def _drop_operation(self, operation_uuid: str) -> None:
        raise NotImplementedError
