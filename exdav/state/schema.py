"""Exact SQLite schema definition and shape validation."""

from __future__ import annotations

import re
import sqlite3

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE job (
    id                  INTEGER PRIMARY KEY CHECK (id = 1),
    exchange_server     TEXT    NOT NULL,
    exchange_account    TEXT    NOT NULL,
    exchange_folder_id  TEXT    NOT NULL,
    caldav_type         TEXT    NOT NULL,
    caldav_origin       TEXT    NOT NULL,
    caldav_href         TEXT    NOT NULL
);

CREATE TABLE sync_state (
    id                    INTEGER PRIMARY KEY CHECK (id = 1),
    delta_token           TEXT,
    last_success_at       TEXT,
    tzdata_version        TEXT,
    inventory_generation  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE runs (
    run_id              TEXT PRIMARY KEY,
    mode                TEXT NOT NULL,
    started_at          TEXT NOT NULL,
    ended_at            TEXT,
    counters            TEXT,
    status              TEXT NOT NULL
);

CREATE TABLE events (
    event_uuid       TEXT PRIMARY KEY,
    ews_id           TEXT    NOT NULL UNIQUE,
    source_uid       TEXT,
    changekey        TEXT,
    event_type       TEXT    NOT NULL,
    tombstoned       INTEGER NOT NULL DEFAULT 0,
    render_status    TEXT    NOT NULL DEFAULT 'pending',
    render_error     TEXT,
    published        INTEGER NOT NULL DEFAULT 0,
    canonical_href      TEXT,
    replaces_event_uuid TEXT REFERENCES events (event_uuid)
        CHECK (
            replaces_event_uuid IS NULL
            OR replaces_event_uuid <> event_uuid
        )
);

CREATE INDEX idx_events_tombstoned ON events (tombstoned);
CREATE UNIQUE INDEX idx_events_canonical_href
    ON events (canonical_href) WHERE canonical_href IS NOT NULL;
CREATE INDEX idx_events_replaces_event_uuid
    ON events (replaces_event_uuid) WHERE replaces_event_uuid IS NOT NULL;

CREATE TABLE occurrence_aliases (
    ews_id      TEXT PRIMARY KEY,
    event_uuid  TEXT NOT NULL REFERENCES events (event_uuid) ON DELETE CASCADE
);

CREATE INDEX idx_occurrence_alias_event ON occurrence_aliases (event_uuid);

CREATE TABLE desired_resources (
    event_uuid      TEXT PRIMARY KEY REFERENCES events (event_uuid) ON DELETE CASCADE,
    uid             TEXT NOT NULL,
    href_basename   TEXT NOT NULL,
    digest          TEXT NOT NULL,
    ics             BLOB NOT NULL
);

CREATE TABLE remote_resources (
    href                 TEXT PRIMARY KEY,
    event_uuid           TEXT,
    uid                  TEXT,
    etag                 TEXT,
    digest               TEXT,
    managed              INTEGER NOT NULL DEFAULT 0,
    last_seen_generation INTEGER
);

CREATE INDEX idx_remote_event ON remote_resources (event_uuid);

CREATE TABLE outbox (
    operation_uuid  TEXT PRIMARY KEY,
    event_uuid      TEXT NOT NULL,
    action          TEXT NOT NULL,
    href            TEXT NOT NULL,
    expected_etag   TEXT,
    payload         BLOB,
    digest          TEXT,
    uid             TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt    TEXT,
    last_error      TEXT,
    status          TEXT NOT NULL DEFAULT 'pending',
    created_at      TEXT NOT NULL
);

CREATE INDEX idx_outbox_status ON outbox (status, next_attempt);
CREATE INDEX idx_outbox_event ON outbox (event_uuid);

CREATE TABLE logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    level      TEXT NOT NULL,
    component  TEXT NOT NULL,
    run_id     TEXT,
    event_uuid TEXT,
    message    TEXT NOT NULL,
    context    TEXT
);

CREATE INDEX idx_logs_ts ON logs (ts, id);
"""


def _split_statements(script: str) -> list[str]:
    return [statement.strip() for statement in script.split(";") if statement.strip()]


def _normalized_sql(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = " ".join(value.split()).casefold()
    return re.sub(r"\s*([(),])\s*", r"\1", normalized)


def _pragma_argument(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _schema_shape(conn: sqlite3.Connection) -> tuple[object, ...]:
    objects = tuple(
        sorted(
            (str(row[0]), str(row[1]), str(row[2]), _normalized_sql(row[3]))
            for row in conn.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_schema"
            ).fetchall()
        )
    )
    tables = sorted(row[1] for row in objects if row[0] == "table")
    columns = []
    foreign_keys = []
    indexes = []
    for table in tables:
        columns.append(
            (table, tuple(tuple(row) for row in conn.execute(
                f"PRAGMA table_xinfo({_pragma_argument(table)})"
            ).fetchall()))
        )
        foreign_keys.append(
            (table, tuple(sorted(tuple(row) for row in conn.execute(
                f"PRAGMA foreign_key_list({_pragma_argument(table)})"
            ).fetchall())))
        )
        table_indexes = []
        for row in conn.execute(f"PRAGMA index_list({_pragma_argument(table)})").fetchall():
            name = str(row[1])
            detail = conn.execute(f"PRAGMA index_xinfo({_pragma_argument(name)})").fetchall()
            table_indexes.append(
                (name, int(row[2]), str(row[3]), int(row[4]), tuple(tuple(item) for item in detail))
            )
        indexes.append((table, tuple(sorted(table_indexes))))
    return (objects, tuple(columns), tuple(foreign_keys), tuple(indexes))


def _expected_schema_shape(script: str) -> tuple[object, ...]:
    expected = sqlite3.connect(":memory:", isolation_level=None)
    try:
        for statement in _split_statements(script):
            expected.execute(statement)
        return _schema_shape(expected)
    finally:
        expected.close()
