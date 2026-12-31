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

        CREATE TABLE IF NOT EXISTS email_codes (
            email      TEXT NOT NULL,
            purpose    TEXT NOT NULL,
            code       TEXT NOT NULL,
            payload    TEXT,
            expires_at INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            attempts   INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (email, purpose)
        );
        CREATE TABLE IF NOT EXISTS payment_requests (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            kind        TEXT NOT NULL DEFAULT 'topup',
            plan        TEXT NOT NULL DEFAULT '',
            amount      INTEGER NOT NULL DEFAULT 0,
            comment     TEXT NOT NULL DEFAULT '',
            receipt_url TEXT NOT NULL DEFAULT '',
            status      TEXT NOT NULL DEFAULT 'pending',
            code        TEXT NOT NULL DEFAULT '',
            created_at  INTEGER NOT NULL,
            reviewed_at INTEGER,
            reviewed_by INTEGER,
            auto        INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_payment_requests_status ON payment_requests(status, created_at);
        CREATE TABLE IF NOT EXISTS message_reactions (
            message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
            user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            emoji      TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            PRIMARY KEY (message_id, user_id, emoji)
        );
        CREATE TABLE IF NOT EXISTS message_hidden (
            message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
            user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            PRIMARY KEY (message_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS gift_progress (
            user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            gift_id   TEXT NOT NULL,
            xp        INTEGER NOT NULL DEFAULT 0,
            sent      INTEGER NOT NULL DEFAULT 0,
            received  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, gift_id)
        );
        CREATE TABLE IF NOT EXISTS sticker_packs (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name        TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            published   INTEGER NOT NULL DEFAULT 0,
            created_at  INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS stickers (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            pack_id    INTEGER NOT NULL REFERENCES sticker_packs(id) ON DELETE CASCADE,
            url        TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS user_sticker_packs (
            user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            pack_id      INTEGER NOT NULL REFERENCES sticker_packs(id) ON DELETE CASCADE,
            installed_at INTEGER NOT NULL,
            PRIMARY KEY (user_id, pack_id)
        );
        CREATE TABLE IF NOT EXISTS app_settings (
            key        TEXT PRIMARY KEY,
            value      TEXT NOT NULL DEFAULT '',
            updated_at INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS user_preferences (
            user_id      INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            app_icon     TEXT NOT NULL DEFAULT 'default',
            theme        TEXT NOT NULL DEFAULT 'default',
            updated_at   INTEGER NOT NULL
        );
        """
    )
    # Миграции: добавляем новые колонки в существующие БД.
    def add_cols(table: str, specs: list[tuple[str, str]]) -> None:
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for col, ddl in specs:
            if col not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

    add_cols("users", [
        ("avatar_url", "TEXT"),
        ("phone", "TEXT NOT NULL DEFAULT ''"),
        ("phone_norm", "TEXT NOT NULL DEFAULT ''"),
        ("phone_verified", "INTEGER NOT NULL DEFAULT 0"),
        ("bio", "TEXT NOT NULL DEFAULT ''"),
        ("email", "TEXT"),
        ("email_verified", "INTEGER NOT NULL DEFAULT 0"),
        ("verified", "INTEGER NOT NULL DEFAULT 0"),
        ("is_bot", "INTEGER NOT NULL DEFAULT 0"),
        ("emoji_status", "TEXT NOT NULL DEFAULT ''"),
        ("premium_plan", "TEXT NOT NULL DEFAULT ''"),
        ("premium_until", "INTEGER NOT NULL DEFAULT 0"),
    ])
    add_cols("chats", [
        ("kind", "TEXT NOT NULL DEFAULT 'dm'"),
        ("title", "TEXT NOT NULL DEFAULT ''"),
        ("username", "TEXT"),
        ("description", "TEXT NOT NULL DEFAULT ''"),
        ("owner_id", "INTEGER"),
        ("avatar_url", "TEXT"),
        ("pinned", "INTEGER NOT NULL DEFAULT 0"),
        ("updated_at", "INTEGER NOT NULL DEFAULT 0"),
    ])
    add_cols("chat_members", [
        ("role", "TEXT NOT NULL DEFAULT 'member'"),
        ("muted", "INTEGER NOT NULL DEFAULT 0"),
    ])
    add_cols("messages", [
        ("reply_to_id", "INTEGER"),
        ("edited_at", "INTEGER"),
        ("deleted_for_all", "INTEGER NOT NULL DEFAULT 0"),
        ("forwarded_from", "TEXT NOT NULL DEFAULT ''"),
        ("media_url", "TEXT NOT NULL DEFAULT ''"),
        ("media_type", "TEXT NOT NULL DEFAULT ''"),
        ("media_name", "TEXT NOT NULL DEFAULT ''"),
        ("media_size", "INTEGER NOT NULL DEFAULT 0"),
        ("duration_ms", "INTEGER NOT NULL DEFAULT 0"),
        ("sticker_id", "INTEGER"),
        ("call_status", "TEXT NOT NULL DEFAULT ''"),
        ("call_duration", "INTEGER NOT NULL DEFAULT 0"),
        ("call_video", "INTEGER NOT NULL DEFAULT 0"),
        ("service", "TEXT NOT NULL DEFAULT ''"),
    ])
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(lower(email)) WHERE email IS NOT NULL AND email != ''")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_chats_username ON chats(lower(username)) WHERE username IS NOT NULL AND username != ''")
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
