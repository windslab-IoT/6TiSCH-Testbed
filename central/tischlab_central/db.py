"""SQLite persistence. All access happens on the event-loop thread."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    pw_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin', 'researcher')),
    full_name TEXT DEFAULT '',
    email TEXT DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tokens (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('session', 'api')),
    name TEXT DEFAULT '',
    created_at REAL NOT NULL,
    expires_at REAL,
    last_used REAL
);
CREATE TABLE IF NOT EXISTS gateways (
    id TEXT PRIMARY KEY,
    name TEXT DEFAULT '',
    location TEXT DEFAULT '',
    token_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_seen REAL,
    info_json TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS nodes (
    id INTEGER PRIMARY KEY,
    gateway_id TEXT NOT NULL REFERENCES gateways(id),
    probe_serial TEXT NOT NULL UNIQUE,
    board TEXT NOT NULL,
    eui64 TEXT DEFAULT '',
    label TEXT DEFAULT '',
    x REAL, y REAL, z REAL,
    notes TEXT DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    hub_location TEXT DEFAULT '',
    hub_port INTEGER,
    current_fw_id INTEGER,
    current_fw_sha TEXT DEFAULT '',
    fw_flashed_at REAL,
    status TEXT DEFAULT 'offline'
);
CREATE TABLE IF NOT EXISTS firmware (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    filename TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    format TEXT NOT NULL,
    family TEXT DEFAULT '',
    board TEXT DEFAULT '',
    description TEXT DEFAULT '',
    meta_json TEXT DEFAULT '{}',
    owner_id INTEGER REFERENCES users(id),
    public INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS firmware_sha ON firmware(sha256);
CREATE TABLE IF NOT EXISTS reservations (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    start_ts REAL NOT NULL,
    end_ts REAL NOT NULL,
    node_ids TEXT NOT NULL,
    purpose TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'cancelled', 'released')),
    experiment_id INTEGER,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS experiments (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    description TEXT DEFAULT '',
    spec_json TEXT NOT NULL,
    status TEXT NOT NULL,
    reservation_id INTEGER,
    created_at REAL NOT NULL,
    scheduled_start REAL NOT NULL,
    started_at REAL,
    t0 REAL,
    ended_at REAL,
    result_json TEXT DEFAULT '{}',
    error TEXT DEFAULT '',
    parent_id INTEGER
);
CREATE TABLE IF NOT EXISTS deployments (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    experiment_id INTEGER,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    finished_at REAL,
    spec_json TEXT NOT NULL,
    results_json TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    user_id INTEGER,
    node_id INTEGER,
    experiment_id INTEGER,
    message TEXT DEFAULT '',
    data_json TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class DB:
    """One SQLite connection shared by the event loop and worker threads; every
    statement (and every transaction) runs under a re-entrant lock."""

    def __init__(self, path: str):
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        with self.lock:
            cursor = self.conn.execute("PRAGMA table_info(nodes)")
            columns = {row[1] for row in cursor.fetchall()}
            if "status" not in columns:
                self.conn.execute("ALTER TABLE nodes ADD COLUMN status TEXT DEFAULT 'offline'")

    def q(self, sql: str, *args: Any) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def one(self, sql: str, *args: Any) -> dict | None:
        with self.lock:
            r = self.conn.execute(sql, args).fetchone()
            return dict(r) if r else None

    def x(self, sql: str, *args: Any) -> int:
        with self.lock:
            return self.conn.execute(sql, args).lastrowid

    @contextmanager
    def tx(self) -> Iterator[None]:
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            else:
                self.conn.execute("COMMIT")

    # -- convenience -------------------------------------------------------
    def event(self, kind: str, message: str = "", *, user_id: int | None = None,
              node_id: int | None = None, experiment_id: int | None = None,
              data: dict | None = None) -> int:
        return self.x(
            "INSERT INTO events(ts, kind, user_id, node_id, experiment_id, message, data_json)"
            " VALUES (?,?,?,?,?,?,?)", time.time(), kind, user_id, node_id, experiment_id,
            message, json.dumps(data or {}))

    def get_setting(self, key: str, default: str = "") -> str:
        r = self.one("SELECT value FROM settings WHERE key=?", key)
        return r["value"] if r else default

    def set_setting(self, key: str, value: str) -> None:
        self.x("INSERT INTO settings(key, value) VALUES (?, ?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value", key, value)
