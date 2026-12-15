"""SQLite storage. One shared connection guarded by a re-entrant lock."""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Sequence

SCHEMA = """
CREATE TABLE IF NOT EXISTS surveys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    definition TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    survey_id INTEGER NOT NULL REFERENCES surveys(id),
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    max_attempts INTEGER NOT NULL DEFAULT 3,
    retry_gap_s INTEGER NOT NULL DEFAULT 7200,
    window_start TEXT,
    window_end TEXT,
    concurrency INTEGER NOT NULL DEFAULT 5,
    ring_timeout_s INTEGER NOT NULL DEFAULT 45,
    created_at REAL NOT NULL,
    launched_at REAL,
    completed_at REAL
);
CREATE TABLE IF NOT EXISTS respondents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
    phone TEXT NOT NULL,
    name TEXT,
    lang TEXT NOT NULL,
    whatsapp INTEGER NOT NULL DEFAULT 0,
    consented INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL,
    last_outcome TEXT,
    created_at REAL NOT NULL,
    UNIQUE (campaign_id, phone)
);
CREATE INDEX IF NOT EXISTS idx_resp_campaign_status ON respondents (campaign_id, status);
CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY,
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
    respondent_id INTEGER NOT NULL REFERENCES respondents(id),
    status TEXT NOT NULL,
    provider TEXT NOT NULL,
    provider_sid TEXT,
    attempt_no INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    answered_at REAL,
    ended_at REAL,
    last_activity REAL NOT NULL,
    end_reason TEXT,
    state TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_calls_campaign ON calls (campaign_id, status);
CREATE INDEX IF NOT EXISTS idx_calls_respondent ON calls (respondent_id);
CREATE TABLE IF NOT EXISTS answers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id TEXT NOT NULL REFERENCES calls(id),
    campaign_id INTEGER NOT NULL,
    respondent_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    qid TEXT NOT NULL,
    qtype TEXT NOT NULL,
    value TEXT,
    display TEXT,
    transcript TEXT,
    lang TEXT,
    detected_lang TEXT,
    confidence REAL,
    method TEXT NOT NULL,
    low_confidence INTEGER NOT NULL DEFAULT 0,
    confirmed INTEGER NOT NULL DEFAULT 0,
    corrections INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0,
    audio TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_answers_campaign ON answers (campaign_id);
CREATE INDEX IF NOT EXISTS idx_answers_respondent ON answers (respondent_id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id TEXT NOT NULL,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_call ON events (call_id, id);
CREATE TABLE IF NOT EXISTS whatsapp_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id INTEGER,
    respondent_id INTEGER,
    phone TEXT NOT NULL,
    direction TEXT NOT NULL,
    body TEXT,
    media_url TEXT,
    status TEXT NOT NULL,
    error TEXT,
    provider_sid TEXT,
    created_at REAL NOT NULL,
    sent_at REAL
);
CREATE INDEX IF NOT EXISTS idx_wa_campaign ON whatsapp_messages (campaign_id, id);
"""


class Database:
    def __init__(self, path: Any):
        self.path = str(path)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.path, timeout=30, isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.executescript(SCHEMA)

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, tuple(params))

    def insert(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            return int(cur.lastrowid)

    def query(self, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, tuple(params)).fetchall()]

    def one(self, sql: str, params: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(sql, tuple(params)).fetchone()
            return dict(row) if row else None

    def scalar(self, sql: str, params: Sequence[Any] = (), default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute(sql, tuple(params)).fetchone()
            return row[0] if row and row[0] is not None else default

    @contextmanager
    def tx(self) -> Iterator[None]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def close(self) -> None:
        with self._lock:
            self._conn.close()
