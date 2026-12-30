"""SQLite storage layer for Volna messenger.

Uses the standard library ``sqlite3`` module (no ORM, no extra dependencies).
All access goes through a single connection protected by a re-entrant lock,
which is plenty for the free-tier single-instance deployment.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterable

_DEFAULT_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "volna.db"
)
DB_PATH = os.environ.get("DATABASE_PATH", _DEFAULT_PATH)

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None


def now_ms() -> int:
    return int(time.time() * 1000)


def _connect() -> sqlite3.Connection:
    global _conn
    if _conn is not None:
        return _conn
    parent = os.path.dirname(os.path.abspath(DB_PATH))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    _conn = conn
    _init_schema(conn)
    return conn


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            display_name  TEXT NOT NULL,
            avatar_color  TEXT NOT NULL DEFAULT '#2B8CFF',
            avatar_url    TEXT,
            phone         TEXT NOT NULL DEFAULT '',
            bio           TEXT NOT NULL DEFAULT '',
            balance       INTEGER NOT NULL DEFAULT 500,
            last_bonus_date TEXT,
            created_at    INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tokens (
            token      TEXT PRIMARY KEY,
            user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS chats (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS chat_members (
            chat_id              INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
            user_id              INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            last_read_message_id INTEGER NOT NULL DEFAULT 0,
            joined_at            INTEGER NOT NULL,
            PRIMARY KEY (chat_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS messages (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id    INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
            sender_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            type       TEXT NOT NULL DEFAULT 'text',
            text       TEXT,
            gift_id    TEXT,
            client_id  TEXT,
            status     TEXT NOT NULL DEFAULT 'sent',
            created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id, id);
        CREATE TABLE IF NOT EXISTS inventory (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            gift_id     TEXT NOT NULL,
            purchased_at INTEGER NOT NULL,
            used_at     INTEGER
        );
        CREATE TABLE IF NOT EXISTS wallet_transactions (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            amount     INTEGER NOT NULL,
            kind       TEXT NOT NULL,
            note       TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS redeem_codes (
            code       TEXT PRIMARY KEY,
            coins      INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            used_by    INTEGER REFERENCES users(id) ON DELETE SET NULL,
            used_at    INTEGER,
            batch      TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_redeem_codes_code ON redeem_codes(code);
        CREATE INDEX IF NOT EXISTS idx_redeem_codes_used_by ON redeem_codes(used_by);
        """
    )
    # Миграции: добавляем новые колонки в существующие БД.
    cols = {row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
    for _col, _ddl in (
        ("avatar_url", "TEXT"),
        ("phone", "TEXT NOT NULL DEFAULT ''"),
        ("bio", "TEXT NOT NULL DEFAULT ''"),
    ):
        if _col not in cols:
            conn.execute(f"ALTER TABLE users ADD COLUMN {_col} {_ddl}")
    conn.commit()


@contextmanager
def transaction():
    conn = _connect()
    with _lock:
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def query(sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
    conn = _connect()
    with _lock:
        rows = conn.execute(sql, tuple(params)).fetchall()
    return [dict(r) for r in rows]


def query_one(sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
    conn = _connect()
    with _lock:
        row = conn.execute(sql, tuple(params)).fetchone()
    return dict(row) if row is not None else None


def execute(sql: str, params: Iterable[Any] = ()) -> int:
    conn = _connect()
    with _lock:
        cur = conn.execute(sql, tuple(params))
        conn.commit()
        return int(cur.lastrowid)


def reset_for_tests(path: str) -> None:
    """Close and reopen the DB at ``path`` (used by the automated tests)."""
    global _conn, DB_PATH
    with _lock:
        if _conn is not None:
            _conn.close()
        _conn = None
        DB_PATH = path
