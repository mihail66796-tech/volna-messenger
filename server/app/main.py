"""Волна (Volna) messenger — FastAPI + SQLite + WebSocket backend.

REST + realtime API for a private-chat messenger with a playful "рублики"
wallet and animated gift messages. No secrets required: everything is
configured through optional environment variables (see README / render.yaml).
"""
from __future__ import annotations

import asyncio
import hmac
import os
import re
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from . import db
from .codes import normalize_code
from .gifts import DAILY_BONUS, GIFT_BY_ID, GIFTS, START_BALANCE
from .security import hash_password, new_token, pick_avatar_color, verify_password

USERNAME_RE = re.compile(r"^[a-zA-Z0-9_]{5,32}$")
RESERVED_USERNAMES = {"volna", "owner", "volna_news"}
MAX_TEXT_LEN = 4096
MAX_CAPTION_LEN = 1024
MAX_NAME_LEN = 64
MAX_BIO_LEN = 70
MAX_CHANNEL_TITLE = 128
MAX_CHANNEL_DESC = 255
MAX_STICKER_PACK_NAME = 30
RESERVED_STICKER_NAMES = {"Волна", "Volna", "volna"}

app = FastAPI(title="Волна API", version="2.0.0", docs_url="/docs", redoc_url=None)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# --------------------------------------------------------------------------- #
# Pydantic schemas
# --------------------------------------------------------------------------- #
class RegisterIn(BaseModel):
    username: str = Field(min_length=5, max_length=32)
    password: str = Field(min_length=4, max_length=128)
    display_name: str = Field(min_length=1, max_length=64)
    email: str | None = Field(default=None, max_length=254)


class LoginIn(BaseModel):
    username: str
    password: str


class ProfileUpdateIn(BaseModel):
    display_name: str | None = Field(default=None, max_length=120)
    username: str | None = Field(default=None, max_length=40)
    phone: str | None = Field(default=None, max_length=24)
    bio: str | None = Field(default=None, max_length=200)
    emoji_status: str | None = Field(default=None, max_length=16)


class ChatCreateIn(BaseModel):
    username: str | None = None
    user_id: int | None = None


class MessageIn(BaseModel):
    text: str = Field(default="", max_length=6000)
    client_id: str | None = Field(default=None, max_length=64)
    type: str = Field(default="text", max_length=16)
    reply_to_id: int | None = None
    media_url: str = Field(default="", max_length=512)
    media_type: str = Field(default="", max_length=32)
    media_name: str = Field(default="", max_length=255)
    media_size: int = Field(default=0, ge=0)
    duration_ms: int = Field(default=0, ge=0)
    sticker_id: int | None = None


class ReadIn(BaseModel):
    message_id: int | None = None


class TypingIn(BaseModel):
    typing: bool = True


class BuyGiftIn(BaseModel):
    gift_id: str


class SendGiftIn(BaseModel):
    chat_id: int
    gift_id: str
    text: str | None = None
    client_id: str | None = None


class TopUpIn(BaseModel):
    amount: int = Field(default=100, ge=1, le=100000)


class RedeemIn(BaseModel):
    code: str = Field(default="", max_length=128)


# --------------------------------------------------------------------------- #
# Realtime connection manager
# --------------------------------------------------------------------------- #
class ConnectionManager:
    def __init__(self) -> None:
        self._connections: dict[int, set[WebSocket]] = {}
        self._lock = asyncio.Lock()

    async def connect(self, user_id: int, ws: WebSocket) -> bool:
        """Register a socket. Returns True if the user just came online."""
        async with self._lock:
            was_offline = not self._connections.get(user_id)
            self._connections.setdefault(user_id, set()).add(ws)
            return was_offline

    async def disconnect(self, user_id: int, ws: WebSocket) -> bool:
        """Unregister a socket. Returns True if the user went offline."""
        async with self._lock:
            socks = self._connections.get(user_id)
            if socks and ws in socks:
                socks.discard(ws)
            if not socks:
                self._connections.pop(user_id, None)
                return True
            return False

    def is_online(self, user_id: int) -> bool:
        return bool(self._connections.get(user_id))

    def online_ids(self) -> list[int]:
        return list(self._connections.keys())

    async def send_to_user(self, user_id: int, payload: dict[str, Any]) -> bool:
        socks = list(self._connections.get(user_id, ()))
        delivered = False
        for ws in socks:
            try:
                await ws.send_json(payload)
                delivered = True
            except Exception:
                pass
        return delivered

    async def broadcast(self, user_ids: list[int], payload: dict[str, Any], skip: int | None = None) -> None:
        for uid in set(user_ids):
            if skip is not None and uid == skip:
                continue
            await self.send_to_user(uid, payload)

    async def broadcast_all(self, payload: dict[str, Any]) -> None:
        """Отправить событие всем онлайн-пользователям (например, обновление аватара)."""
        for uid in list(self._connections.keys()):
            await self.send_to_user(uid, payload)


manager = ConnectionManager()


# --------------------------------------------------------------------------- #
# Auth helpers & data helpers
# --------------------------------------------------------------------------- #
def bearer_token(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Требуется авторизация")
    return authorization[7:].strip()


def normalize_phone(raw: str) -> tuple[str, str] | None:
    digits = "".join(ch for ch in raw if ch.isdigit())
    if not digits:
        return None
    if len(digits) == 11 and digits[0] in ("7", "8"):
        digits = "7" + digits[1:]
    elif len(digits) == 10:
        digits = "7" + digits
    if len(digits) != 11 or not digits.startswith("7"):
        return None
    return "+" + digits, digits


def get_user(user_id: int) -> dict[str, Any] | None:
    return db.query_one("SELECT * FROM users WHERE id=?", (user_id,))


def get_user_by_token(token: str | None) -> dict[str, Any] | None:
    if not token:
        return None
    return db.query_one(
        """SELECT u.* FROM users u JOIN tokens t ON t.user_id=u.id WHERE t.token=?""",
        (token,),
    )


def current_user(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    token = bearer_token(authorization)
    row = db.query_one(
        """SELECT u.* FROM users u JOIN tokens t ON t.user_id=u.id WHERE t.token=?""",
        (token,),
    )
    if not row:
        raise HTTPException(status_code=401, detail="Сессия истекла — войдите заново")
    return row


def optional_user(authorization: str | None = Header(default=None)) -> dict[str, Any] | None:
    try:
        return current_user(authorization)
    except HTTPException:
        return None


def public_user(row: dict[str, Any]) -> dict[str, Any]:
    now = db.now_ms()
    premium_until = int(row.get("premium_until") or 0)
    plan = row.get("premium_plan") or ""
    active = premium_until > now and plan in ("premium", "premium_plus")
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"],
        "avatar_color": row["avatar_color"],
        "avatar_url": row.get("avatar_url"),
        "phone": row.get("phone") or "",
        "phone_verified": bool(row.get("phone_verified", 0)),
        "bio": row.get("bio") or "",
        "email": row.get("email") or "",
        "email_verified": bool(row.get("email_verified", 0)),
        "verified": bool(row.get("verified", 0)),
        "is_bot": bool(row.get("is_bot", 0)),
        "emoji_status": row.get("emoji_status") or "",
        "premium_plan": plan if active else "",
        "premium_active": active,
        "premium_until": premium_until if active else 0,
        "online": manager.is_online(row["id"]),
    }


EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
AVATAR_FILENAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
MAX_AVATAR_BYTES = 4 * 1024 * 1024


def avatar_dir() -> str:
    """Каталог для файлов аватаров (рядом с БД, если не задан AVATAR_DIR)."""
    path = os.environ.get("AVATAR_DIR") or os.path.join(
        os.path.dirname(os.path.abspath(db.DB_PATH)), "avatars"
    )
    os.makedirs(path, exist_ok=True)
    return path


def remove_avatar_file(avatar_url: str | None) -> None:
    if not avatar_url or not avatar_url.startswith("/avatars/"):
        return
    name = avatar_url[len("/avatars/"):]
    if not AVATAR_FILENAME_RE.match(name):
        return
    try:
        os.remove(os.path.join(avatar_dir(), name))
    except OSError:
        pass


def detect_image_ext(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


TEST_USER_PATTERNS = [
    "pub_alice%", "pub_bob%", "pub_%", "probe_%", "test_%", "test%",
    "seed_%", "seed%", "e2e_%", "smoke_%", "demo_%", "admin_test%",
]
TEST_CODE_BATCH_PATTERNS = [
    "pubtest%", "test-%", "test_%", "seed%", "e2e%", "smoke%", "pytest%",
]


def cleanup_test_data() -> dict[str, Any]:
    """Удаляет тестовые аккаунты/чаты/коды, не трогая обычных пользователей."""
    where = " OR ".join(["username LIKE ?"] * len(TEST_USER_PATTERNS))
    rows = db.query(f"SELECT id, username FROM users WHERE {where}", TEST_USER_PATTERNS)
    ids = [r["id"] for r in rows]
    deleted_users = 0
    deleted_chats = 0
    deleted_codes = 0
    if ids:
        ph = ",".join("?" * len(ids))
        with db.transaction() as conn:
            # ORM нет: FK ON DELETE CASCADE удалит токены, членство, сообщения,
            # инвентарь и транзакции; redeem_codes.used_by станет NULL.
            conn.execute(f"DELETE FROM users WHERE id IN ({ph})", ids)
            deleted_users = len(ids)
            # Удаляем чаты, в которых не осталось участников (тестовые диалоги).
            cur = conn.execute(
                "DELETE FROM chats WHERE id NOT IN (SELECT DISTINCT chat_id FROM chat_members)"
            )
            deleted_chats = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            code_where = " OR ".join(["batch LIKE ?"] * len(TEST_CODE_BATCH_PATTERNS))
            cur = conn.execute(
                f"DELETE FROM redeem_codes WHERE ({code_where}) OR "
                "(used_by IS NULL AND batch IS NOT NULL AND (batch LIKE 'pubtest%' OR batch LIKE 'test%'))",
                TEST_CODE_BATCH_PATTERNS,
            )
            deleted_codes = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    remaining = db.query_one("SELECT COUNT(*) AS c FROM users")["c"]
    return {
        "ok": True,
        "deleted_users": deleted_users,
        "deleted_chats": deleted_chats,
        "deleted_codes": deleted_codes,
        "remaining_users": remaining,
    }


def wallet_payload(user_id: int) -> dict[str, Any]:
    row = db.query_one("SELECT balance, last_bonus_date FROM users WHERE id=?", (user_id,))
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    last = row["last_bonus_date"] if row else None
    return {
        "balance": row["balance"] if row else 0,
        "currency": "рублики",
        "daily_bonus": DAILY_BONUS,
        "can_claim_bonus": bool(row) and last != today,
        "last_bonus_date": last,
    }


def serialize_message(row: dict[str, Any]) -> dict[str, Any]:
    sender = get_user(int(row["sender_id"]))
    gift = GIFT_BY_ID.get(row.get("gift_id") or "")
    reply = None
    if row.get("reply_to_id"):
        rrow = db.query_one("SELECT * FROM messages WHERE id=?", (row["reply_to_id"],))
        if rrow:
            ruser = get_user(int(rrow["sender_id"]))
            reply = {
                "id": rrow["id"],
                "sender_id": rrow["sender_id"],
                "sender_name": (ruser or {}).get("display_name") or "Пользователь",
                "text": "" if rrow.get("deleted_for_all") else (rrow.get("text") or "")[:200],
                "type": rrow.get("type") or "text",
                "media_type": rrow.get("media_type") or "",
                "deleted": bool(rrow.get("deleted_for_all")),
            }
    reaction_rows = db.query(
        "SELECT emoji, user_id FROM message_reactions WHERE message_id=? ORDER BY created_at",
        (row["id"],),
    ) if not row.get("deleted_for_all") else []
    grouped: dict[str, list[int]] = {}
    for rr in reaction_rows:
        grouped.setdefault(rr["emoji"], []).append(int(rr["user_id"]))
    reactions = [
        {"emoji": emoji, "count": len(users), "user_ids": users}
        for emoji, users in grouped.items()
    ]
    gift_payload = None
    if gift:
        gift_payload = dict(gift)
        prog = db.query_one(
            "SELECT xp FROM gift_progress WHERE user_id=? AND gift_id=?",
            (row["sender_id"], gift["id"]),
        )
        gift_payload["level"] = min(5, 1 + int((prog or {}).get("xp") or 0) // 50)
    return {
        "id": row["id"],
        "chat_id": row["chat_id"],
        "sender_id": row["sender_id"],
        "sender_name": (sender or {}).get("display_name") or "Пользователь",
        "sender_username": (sender or {}).get("username") or "",
        "sender_avatar_url": (sender or {}).get("avatar_url"),
        "sender_avatar_color": (sender or {}).get("avatar_color") or "#2B8CFF",
        "sender_verified": bool((sender or {}).get("verified", 0)),
        "sender_is_bot": bool((sender or {}).get("is_bot", 0)),
        "type": row.get("type") or "text",
        "text": "" if row.get("deleted_for_all") else row["text"],
        "gift": None if row.get("deleted_for_all") else gift_payload,
        "gift_id": None if row.get("deleted_for_all") else row.get("gift_id"),
        "client_id": row.get("client_id"),
        "status": row.get("status") or "sent",
        "created_at": row["created_at"],
        "edited_at": row.get("edited_at"),
        "deleted_for_all": bool(row.get("deleted_for_all", 0)),
        "forwarded_from": row.get("forwarded_from") or "",
        "media_url": "" if row.get("deleted_for_all") else (row.get("media_url") or ""),
        "media_type": "" if row.get("deleted_for_all") else (row.get("media_type") or ""),
        "media_name": "" if row.get("deleted_for_all") else (row.get("media_name") or ""),
        "media_size": 0 if row.get("deleted_for_all") else int(row.get("media_size") or 0),
        "duration_ms": 0 if row.get("deleted_for_all") else int(row.get("duration_ms") or 0),
        "sticker_id": None if row.get("deleted_for_all") else row.get("sticker_id"),
        "call_status": row.get("call_status") or "",
        "call_duration": int(row.get("call_duration") or 0),
        "call_video": bool(row.get("call_video", 0)),
        "service": row.get("service") or "",
        "reply_to": reply,
        "reactions": reactions,
    }


def require_member(chat_id: int, user_id: int) -> dict[str, Any]:
    member = db.query_one(
        "SELECT * FROM chat_members WHERE chat_id=? AND user_id=?", (chat_id, user_id)
    )
    if not member:
        raise HTTPException(status_code=404, detail="Чат не найден")
    return member


def chat_member_ids(chat_id: int) -> list[int]:
    rows = db.query("SELECT user_id FROM chat_members WHERE chat_id=?", (chat_id,))
    return [r["user_id"] for r in rows]


def chat_peer(chat_id: int, viewer_id: int) -> dict[str, Any] | None:
    row = db.query_one(
        """SELECT u.* FROM chat_members cm JOIN users u ON u.id = cm.user_id
           WHERE cm.chat_id=? AND cm.user_id != ? LIMIT 1""",
        (chat_id, viewer_id),
    )
    return row


def serialize_chat(chat_id: int, viewer_id: int) -> dict[str, Any]:
    chat_row = db.query_one("SELECT * FROM chats WHERE id=?", (chat_id,)) or {}
    kind = chat_row.get("kind") or "dm"
    member = db.query_one("SELECT last_read_message_id FROM chat_members WHERE chat_id=? AND user_id=?", (chat_id, viewer_id))
    last_id = int((member or {}).get("last_read_message_id") or 0)
    unread = db.query_one(
        """SELECT COUNT(*) AS c FROM messages
           WHERE chat_id=? AND id > ? AND sender_id != ?
             AND deleted_for_all=0
             AND id NOT IN (SELECT message_id FROM message_hidden WHERE user_id=?)""",
        (chat_id, last_id, viewer_id, viewer_id),
    )
    last_row = None
    if kind != "saved":
        last_row = db.query_one(
            "SELECT * FROM messages WHERE chat_id=? AND deleted_for_all=0 ORDER BY id DESC LIMIT 1",
            (chat_id,),
        )
    peer = None
    title = chat_row.get("title") or ""
    if kind == "dm":
        other = db.query_one(
            "SELECT user_id FROM chat_members WHERE chat_id=? AND user_id != ? LIMIT 1",
            (chat_id, viewer_id),
        )
        if other:
            peer_row = get_user(int(other["user_id"]))
            if peer_row:
                peer = public_user(peer_row)
                title = peer["display_name"]
    elif kind == "saved":
        title = "Избранные"
    elif kind == "channel":
        title = title or "Канал"
    elif kind == "bot":
        bot = db.query_one("SELECT * FROM users WHERE username='volna'")
        if bot:
            peer = public_user(bot)
            title = peer["display_name"]
    updated = int(chat_row.get("updated_at") or 0)
    if last_row:
        updated = max(updated, int(last_row["created_at"]))
    channel = None
    if kind == "channel":
        owner = get_user(int(chat_row.get("owner_id") or 0))
        subs = db.query_one("SELECT COUNT(*) AS c FROM chat_members WHERE chat_id=?", (chat_id,))
        channel = {
            "id": chat_id,
            "title": title,
            "username": chat_row.get("username") or "",
            "description": chat_row.get("description") or "",
            "owner_id": chat_row.get("owner_id"),
            "owner_name": (owner or {}).get("display_name") or ("Волна" if chat_row.get("username") == "volna_news" else ""),
            "subscribers": int(subs["c"]) if subs else 0,
            "subscribed": bool(member),
            "announcements": (chat_row.get("username") == "volna_news"),
        }
    return {
        "id": chat_id,
        "kind": kind,
        "title": title,
        "username": chat_row.get("username") or "",
        "description": chat_row.get("description") or "",
        "pinned": bool(chat_row.get("pinned", 0)) or (kind == "channel" and chat_row.get("username") == "volna_news"),
        "peer": peer,
        "channel": channel,
        "last_message": serialize_message(last_row) if last_row else None,
        "unread_count": int(unread["c"]) if unread else 0,
        "updated_at": updated,
        "created_at": chat_row.get("created_at"),
        "owner_id": chat_row.get("owner_id"),
    }


def get_or_create_chat(user_id: int, peer_id: int) -> int:
    if peer_id == user_id:
        raise HTTPException(status_code=400, detail="Нельзя создать чат с самим собой")
    if not get_user(peer_id):
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    existing = db.query_one(
        """SELECT cm1.chat_id FROM chat_members cm1
           JOIN chat_members cm2 ON cm1.chat_id = cm2.chat_id
           JOIN chats c ON c.id = cm1.chat_id AND c.kind='dm'
           WHERE cm1.user_id=? AND cm2.user_id=? LIMIT 1""",
        (user_id, peer_id),
    )
    if existing:
        return existing["chat_id"]
    now = db.now_ms()
    with db.transaction() as conn:
        cur = conn.execute("INSERT INTO chats(created_at) VALUES (?)", (now,))
        chat_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO chat_members(chat_id, user_id, joined_at) VALUES (?,?,?)",
            (chat_id, user_id, now),
        )
        conn.execute(
            "INSERT INTO chat_members(chat_id, user_id, joined_at) VALUES (?,?,?)",
            (chat_id, peer_id, now),
        )
    return chat_id


def create_message(
    chat_id: int,
    sender_id: int,
    *,
    mtype: str = "text",
    text: str = "",
    gift_id: str | None = None,
    client_id: str | None = None,
    reply_to_id: int | None = None,
    forwarded_from: str = "",
    media_url: str = "",
    media_type: str = "",
    media_name: str = "",
    media_size: int = 0,
    duration_ms: int = 0,
    sticker_id: int | None = None,
    call_status: str = "",
    call_duration: int = 0,
    call_video: bool = False,
    service: str = "",
) -> dict[str, Any]:
    now = db.now_ms()
    msg_id = db.execute(
        """INSERT INTO messages(chat_id, sender_id, type, text, gift_id, client_id, status, created_at,
                                reply_to_id, forwarded_from, media_url, media_type, media_name, media_size,
                                duration_ms, sticker_id, call_status, call_duration, call_video, service)
           VALUES (?,?,?,?,?,?, 'sent', ?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            chat_id, sender_id, mtype, text, gift_id, client_id, now,
            reply_to_id, forwarded_from, media_url, media_type, media_name, media_size,
            duration_ms, sticker_id, call_status, call_duration, 1 if call_video else 0, service,
        ),
    )
    row = db.query_one("SELECT * FROM messages WHERE id=?", (msg_id,))
    assert row is not None
    return row


async def push_message(message_row: dict[str, Any]) -> None:
    """Deliver a new message to all chat members and update delivered status."""
    chat_id = message_row["chat_id"]
    sender_id = message_row["sender_id"]
    member_ids = chat_member_ids(chat_id)
    others = [uid for uid in member_ids if uid != sender_id]

    # Sender always gets an echo (ack + sync across devices).
    await manager.send_to_user(sender_id, {"type": "message", "message": serialize_message(message_row)})
    # If the sender has no socket (message sent over REST with WS closed),
    # nothing else to do for the sender.

    any_delivered = False
    for uid in others:
        if manager.is_online(uid):
            await manager.send_to_user(uid, {"type": "message", "message": serialize_message(message_row)})
            any_delivered = True

    if any_delivered:
        db.execute("UPDATE messages SET status='delivered' WHERE id=? AND status='sent'", (message_row["id"],))
        updated = db.query_one("SELECT * FROM messages WHERE id=?", (message_row["id"],))
        if updated:
            await manager.broadcast(
                member_ids,
                {"type": "message_status", "chat_id": chat_id, "message_id": updated["id"], "status": "delivered"},
            )


async def mark_read(chat_id: int, user_id: int, message_id: int | None = None) -> dict[str, Any]:
    member = require_member(chat_id, user_id)
    last_row = db.query_one(
        "SELECT MAX(id) AS max_id FROM messages WHERE chat_id=?", (chat_id,)
    )
    max_id = int((last_row or {}).get("max_id") or 0)
    if message_id is not None:
        max_id = min(max_id, message_id)
    new_last_read = max(int(member["last_read_message_id"] or 0), max_id)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE chat_members SET last_read_message_id=? WHERE chat_id=? AND user_id=?",
            (new_last_read, chat_id, user_id),
        )
        cur = conn.execute(
            """UPDATE messages SET status='read'
               WHERE chat_id=? AND sender_id != ? AND id <= ? AND status != 'read'""",
            (chat_id, user_id, new_last_read),
        )
        changed = cur.rowcount
    members = chat_member_ids(chat_id)
    await manager.broadcast(
        members,
        {
            "type": "messages_read",
            "chat_id": chat_id,
            "user_id": user_id,
            "up_to_id": new_last_read,
        },
    )
    if changed:
        await manager.broadcast(
            members,
            {"type": "chat_updated", "chat_id": chat_id},
        )
    return {"chat_id": chat_id, "last_read_message_id": new_last_read, "marked": changed}


# --------------------------------------------------------------------------- #
# REST: health & auth
# --------------------------------------------------------------------------- #
@app.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "service": "volna", "time": db.now_ms()}


@app.get("/")
async def root() -> dict[str, Any]:
    return {"name": "Волна API", "version": "2.0.0", "docs": "/docs", "health": "/health"}


@app.post("/api/auth/register")
async def register(payload: RegisterIn) -> dict[str, Any]:
    username = payload.username.strip().lower()
    if not USERNAME_RE.match(username):
        raise HTTPException(
            status_code=422,
            detail="Логин: 5–32 символа, только латиница, цифры и «_»",
        )
    if username in RESERVED_USERNAMES:
        raise HTTPException(status_code=409, detail="Этот юзернейм занят")
    display_name = payload.display_name.strip()[:MAX_NAME_LEN]
    if not display_name:
        raise HTTPException(status_code=422, detail="Укажите отображаемое имя")
    exists = db.query_one("SELECT id FROM users WHERE username=?", (username,))
    if exists:
        raise HTTPException(status_code=409, detail="Этот юзернейм занят")
    email = (payload.email or "").strip().lower() or None
    if email:
        if not EMAIL_RE.match(email):
            raise HTTPException(status_code=422, detail="Некорректный email")
        if db.query_one("SELECT id FROM users WHERE lower(email)=?", (email,)):
            raise HTTPException(status_code=409, detail="Эта почта уже используется")
    now = db.now_ms()
    password_hash = hash_password(payload.password)
    color = pick_avatar_color(username)
    with db.transaction() as conn:
        cur = conn.execute(
            """INSERT INTO users(username, password_hash, display_name, avatar_color, balance, created_at,
                                  email, email_verified)
               VALUES (?,?,?,?,?,?,?,?)""",
            (username, password_hash, display_name, color, START_BALANCE, now, email, 0),
        )
        user_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO wallet_transactions(user_id, amount, kind, note, created_at) VALUES (?,?,?,?,?)",
            (user_id, START_BALANCE, "welcome", "Приветственный бонус", now),
        )
    from . import extras as _extras
    await _extras.on_user_registered(user_id)
    token = new_token()
    db.execute(
        "INSERT INTO tokens(token, user_id, created_at) VALUES (?,?,?)",
        (token, user_id, now),
    )
    user = get_user(user_id)
    assert user is not None
    return {"token": token, "user": public_user(user), "wallet": wallet_payload(user_id)}


@app.post("/api/auth/login")
async def login(payload: LoginIn) -> dict[str, Any]:
    username = payload.username.strip().lower()
    user = db.query_one("SELECT * FROM users WHERE username=?", (username,))
    if not user or not verify_password(payload.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")
    token = new_token()
    db.execute(
        "INSERT INTO tokens(token, user_id, created_at) VALUES (?,?,?)",
        (token, user["id"], db.now_ms()),
    )
    return {"token": token, "user": public_user(user), "wallet": wallet_payload(user["id"])}


@app.post("/api/auth/logout")
async def logout(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    token = bearer_token(authorization)
    db.execute("DELETE FROM tokens WHERE token=?", (token,))
    return {"ok": True}


# --------------------------------------------------------------------------- #
# REST: profile & users
# --------------------------------------------------------------------------- #
@app.get("/api/me")
async def get_me(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return {
        "user": public_user(user),
        "wallet": wallet_payload(user["id"]),
        "stats": {
            "chats": db.query_one(
                "SELECT COUNT(*) AS c FROM chat_members WHERE user_id=?", (user["id"],)
            )["c"],
            "gifts_received": db.query_one(
                """SELECT COUNT(*) AS c FROM messages m JOIN chat_members cm ON cm.chat_id=m.chat_id
                   WHERE cm.user_id=? AND m.type='gift' AND m.sender_id != ?""",
                (user["id"], user["id"]),
            )["c"],
        },
    }


@app.patch("/api/me")
async def update_me(
    payload: ProfileUpdateIn, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    fields: list[str] = []
    values: list[Any] = []
    if payload.display_name is not None:
        name = payload.display_name.strip()
        if not name:
            raise HTTPException(status_code=422, detail="Имя не может быть пустым")
        if len(name) > MAX_NAME_LEN:
            raise HTTPException(status_code=422, detail=f"Имя не длиннее {MAX_NAME_LEN} символов")
        fields.append("display_name=?")
        values.append(name)
    if payload.username is not None:
        username = payload.username.strip().lower()
        if not USERNAME_RE.match(username):
            raise HTTPException(status_code=422, detail="Юзернейм: 5–32 символа, латиница, цифры и «_»")
        if username in RESERVED_USERNAMES and username != user.get("username"):
            raise HTTPException(status_code=409, detail="Этот юзернейм занят")
        taken = db.query_one("SELECT id FROM users WHERE lower(username)=? AND id != ?", (username, user["id"]))
        if taken:
            raise HTTPException(status_code=409, detail="Этот юзернейм занят")
        fields.append("username=?")
        values.append(username)
    if payload.phone is not None:
        raw_phone = payload.phone.strip()
        if raw_phone:
            parsed_phone = normalize_phone(raw_phone)
            if not parsed_phone:
                raise HTTPException(status_code=422, detail="Некорректный номер телефона")
            phone_display, phone_norm = parsed_phone
            fields.extend(["phone=?", "phone_norm=?", "phone_verified=?"])
            values.extend([phone_display, phone_norm, 1])
        else:
            fields.extend(["phone=?", "phone_norm=?", "phone_verified=?"])
            values.extend(["", "", 0])
    if payload.bio is not None:
        bio = payload.bio.strip()
        if len(bio) > MAX_BIO_LEN:
            raise HTTPException(status_code=422, detail=f"О себе — до {MAX_BIO_LEN} символов")
        fields.append("bio=?")
        values.append(bio)
    if payload.emoji_status is not None:
        status = payload.emoji_status.strip()
        now = db.now_ms()
        premium = int(user.get("premium_until") or 0) > now and (user.get("premium_plan") or "") in ("premium", "premium_plus")
        if status and not premium:
            raise HTTPException(status_code=402, detail="Нужна подписка «Волна Premium»")
        fields.append("emoji_status=?")
        values.append(status[:16])
    if not fields:
        raise HTTPException(status_code=422, detail="Нет изменений")
    values.append(user["id"])
    db.execute(f"UPDATE users SET {', '.join(fields)} WHERE id=?", values)
    updated = get_user(user["id"])
    assert updated is not None
    result = public_user(updated)
    await manager.broadcast_all({"type": "user_updated", "user": result})
    return {"user": result}


@app.post("/api/me/avatar")
async def upload_avatar(
    file: UploadFile = File(...), user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    """Загрузка фото-аватарки (JPEG/PNG/WebP, до 4 МБ)."""
    data = await file.read(MAX_AVATAR_BYTES + 1)
    if len(data) > MAX_AVATAR_BYTES:
        raise HTTPException(status_code=413, detail="Файл больше 4 МБ")
    ext = detect_image_ext(data)
    if ext is None:
        raise HTTPException(status_code=400, detail="Поддерживаются только JPEG, PNG и WebP")
    old_url = user.get("avatar_url")
    name = f"u{user['id']}_{int(time.time() * 1000)}.{ext}"
    path = os.path.join(avatar_dir(), name)
    with open(path, "wb") as fh:
        fh.write(data)
    new_url = f"/avatars/{name}"
    db.execute("UPDATE users SET avatar_url=? WHERE id=?", (new_url, user["id"]))
    remove_avatar_file(old_url)
    updated = get_user(user["id"])
    assert updated is not None
    result = public_user(updated)
    await manager.broadcast_all({"type": "user_updated", "user": result})
    return {"user": result}


@app.delete("/api/me/avatar")
async def delete_avatar(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    old_url = user.get("avatar_url")
    db.execute("UPDATE users SET avatar_url=NULL WHERE id=?", (user["id"],))
    remove_avatar_file(old_url)
    updated = get_user(user["id"])
    assert updated is not None
    result = public_user(updated)
    await manager.broadcast_all({"type": "user_updated", "user": result})
    return {"user": result}


@app.get("/avatars/{filename}")
async def get_avatar(filename: str) -> FileResponse:
    if not AVATAR_FILENAME_RE.match(filename) or ".." in filename:
        raise HTTPException(status_code=404, detail="Файл не найден")
    path = os.path.join(avatar_dir(), filename)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="Файл не найден")
    ext = filename.rsplit(".", 1)[-1].lower()
    media = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(ext, "application/octet-stream")
    return FileResponse(path, media_type=media, headers={"Cache-Control": "public, max-age=86400"})


@app.post("/api/admin/cleanup")
async def admin_cleanup(
    x_admin_secret: str | None = Header(default=None, alias="X-Admin-Secret"),
) -> dict[str, Any]:
    """Безопасная очистка тестовых аккаунтов и данных (нужен заголовок X-Admin-Secret)."""
    secret = os.environ.get("ADMIN_SECRET", "")
    if not secret:
        raise HTTPException(status_code=503, detail="Очистка не настроена: задайте ADMIN_SECRET")
    if not x_admin_secret or not hmac.compare_digest(x_admin_secret, secret):
        raise HTTPException(status_code=403, detail="Неверный секрет администратора")
    return cleanup_test_data()


@app.on_event("startup")
async def _startup_cleanup() -> None:
    """При старте безопасно подчищаем тестовые аккаунты (можно отключить CLEANUP_TEST_USERS=0)."""
    if os.environ.get("CLEANUP_TEST_USERS", "1") != "0":
        try:
            result = cleanup_test_data()
            if result["deleted_users"] or result["deleted_chats"] or result["deleted_codes"]:
                print(f"[cleanup] startup: {result}")
        except Exception as exc:  # не мешаем запуску сервера
            print(f"[cleanup] startup skipped: {exc}")


@app.get("/api/users/search")
async def search_users(
    q: str = Query(default="", max_length=64),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    term = q.strip().lower()
    if not term:
        return {"users": [], "query": q}
    uname = term.lstrip("@")
    rows: list[dict[str, Any]] = []
    seen: set[int] = set()
    if uname:
        for row in db.query(
            "SELECT * FROM users WHERE id != ? AND lower(username)=? LIMIT 5",
            (user["id"], uname),
        ):
            if int(row["id"]) not in seen:
                seen.add(int(row["id"]))
                rows.append(row)
    parsed_phone = normalize_phone(term)
    if parsed_phone:
        _, phone_norm = parsed_phone
        for row in db.query(
            """SELECT * FROM users WHERE id != ? AND phone_norm=? AND phone_verified=1 LIMIT 10""",
            (user["id"], phone_norm),
        ):
            if int(row["id"]) not in seen:
                seen.add(int(row["id"]))
                rows.append(row)
    return {"users": [public_user(r) for r in rows], "query": q}


# --------------------------------------------------------------------------- #
# REST: chats & messages
# --------------------------------------------------------------------------- #
@app.get("/api/chats")
async def list_chats(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    from . import extras as _extras
    _extras.ensure_system_chats(user["id"])
    rows = db.query(
        "SELECT chat_id FROM chat_members WHERE user_id=?", (user["id"],)
    )
    chats = [serialize_chat(r["chat_id"], user["id"]) for r in rows]
    chats.sort(key=lambda c: (1 if c.get("pinned") else 0, c["updated_at"]), reverse=True)
    return {"chats": chats}


@app.post("/api/chats")
async def create_chat(
    payload: ChatCreateIn, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    peer_id = payload.user_id
    if peer_id is None:
        username = (payload.username or "").strip().lower()
        if not username:
            raise HTTPException(status_code=422, detail="Укажите логин собеседника")
        peer = db.query_one("SELECT id FROM users WHERE username=?", (username,))
        if not peer:
            raise HTTPException(status_code=404, detail="Пользователь не найден")
        peer_id = peer["id"]
    chat_id = get_or_create_chat(user["id"], int(peer_id))
    me = get_user(user["id"])
    chat = serialize_chat(chat_id, user["id"])
    # Notify the peer's other devices that a chat appeared.
    await manager.send_to_user(int(peer_id), {"type": "chat_updated", "chat_id": chat_id})
    return {"chat": chat}


@app.get("/api/chats/{chat_id}/messages")
async def chat_history(
    chat_id: int,
    limit: int = Query(default=50, ge=1, le=200),
    before_id: int | None = Query(default=None),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    require_member(chat_id, user["id"])
    if before_id is not None:
        rows = db.query(
            """SELECT * FROM messages WHERE chat_id=? AND id < ?
               AND id NOT IN (SELECT message_id FROM message_hidden WHERE user_id=?)
               ORDER BY id DESC LIMIT ?""",
            (chat_id, before_id, user["id"], limit),
        )
    else:
        rows = db.query(
            """SELECT * FROM messages WHERE chat_id=?
               AND id NOT IN (SELECT message_id FROM message_hidden WHERE user_id=?)
               ORDER BY id DESC LIMIT ?""",
            (chat_id, user["id"], limit),
        )
    rows.reverse()
    return {
        "chat_id": chat_id,
        "messages": [serialize_message(r) for r in rows],
        "has_more": len(rows) == limit,
    }


@app.post("/api/chats/{chat_id}/messages")
async def send_message(
    chat_id: int, payload: MessageIn, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    require_member(chat_id, user["id"])
    chat = db.query_one("SELECT * FROM chats WHERE id=?", (chat_id,))
    if not chat:
        raise HTTPException(status_code=404, detail="Чат не найден")
    kind = chat.get("kind") or "dm"
    if kind == "channel":
        member = require_member(chat_id, user["id"])
        is_admin = chat.get("owner_id") == user["id"] or member.get("role") in ("admin", "owner")
        if chat.get("username") == "volna_news":
            is_admin = user["username"] == "owner" or bool(user.get("is_bot"))
        if not is_admin:
            raise HTTPException(status_code=403, detail="Публиковать могут только администраторы канала")
    text = payload.text.strip()
    mtype = payload.type or "text"
    if mtype not in ("text", "gift", "media", "voice", "sticker", "call", "service"):
        mtype = "text"
    if payload.media_url and mtype == "text":
        mtype = "media"
    if payload.sticker_id is not None and mtype == "text":
        mtype = "sticker"
    has_payload = bool(payload.media_url or payload.sticker_id is not None or mtype in ("gift", "call", "service"))
    if not text and not has_payload:
        raise HTTPException(status_code=422, detail="Пустое сообщение")
    limit_text = MAX_CAPTION_LEN if mtype in ("media", "voice", "sticker") else MAX_TEXT_LEN
    if len(text) > limit_text:
        raise HTTPException(
            status_code=422,
            detail=f"Текст не длиннее {limit_text} символов" if mtype in ("media", "voice", "sticker") else "Сообщение слишком длинное",
        )
    reply_to_id = payload.reply_to_id
    if reply_to_id is not None:
        r = db.query_one("SELECT id FROM messages WHERE id=? AND chat_id=?", (reply_to_id, chat_id))
        if not r:
            raise HTTPException(status_code=422, detail="Сообщение для ответа не найдено")
    sticker_url = ""
    if payload.sticker_id is not None:
        st = db.query_one("SELECT * FROM stickers WHERE id=?", (payload.sticker_id,))
        if not st:
            raise HTTPException(status_code=404, detail="Стикер не найден")
        sticker_url = st["url"]
    row = create_message(
        chat_id, user["id"], mtype=mtype, text=text, client_id=payload.client_id,
        reply_to_id=reply_to_id, media_url=payload.media_url or sticker_url,
        media_type=payload.media_type, media_name=payload.media_name,
        media_size=payload.media_size, duration_ms=payload.duration_ms,
        sticker_id=payload.sticker_id,
    )
    await push_message(row)
    fresh = db.query_one("SELECT * FROM messages WHERE id=?", (row["id"],))
    return {"message": serialize_message(fresh or row), "wallet": wallet_payload(user["id"])}


@app.post("/api/chats/{chat_id}/read")
async def read_chat(
    chat_id: int,
    payload: ReadIn | None = None,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    message_id = payload.message_id if payload else None
    result = await mark_read(chat_id, user["id"], message_id)
    return {"ok": True, **result}


@app.post("/api/chats/{chat_id}/typing")
async def typing_rest(
    chat_id: int, payload: TypingIn, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    require_member(chat_id, user["id"])
    await manager.broadcast(
        chat_member_ids(chat_id),
        {
            "type": "typing",
            "chat_id": chat_id,
            "user_id": user["id"],
            "display_name": user["display_name"],
            "typing": payload.typing,
        },
        skip=user["id"],
    )
    return {"ok": True}


# --------------------------------------------------------------------------- #
# REST: wallet
# --------------------------------------------------------------------------- #
@app.get("/api/wallet")
async def get_wallet(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return {"wallet": wallet_payload(user["id"])}


@app.post("/api/wallet/bonus")
async def claim_bonus(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    now = db.now_ms()
    with db.transaction() as conn:
        cur = conn.execute(
            """UPDATE users SET balance = balance + ?, last_bonus_date = ?
               WHERE id = ? AND (last_bonus_date IS NULL OR last_bonus_date != ?)""",
            (DAILY_BONUS, today, user["id"], today),
        )
        claimed = cur.rowcount > 0
        if claimed:
            conn.execute(
                "INSERT INTO wallet_transactions(user_id, amount, kind, note, created_at) VALUES (?,?,?,?,?)",
                (user["id"], DAILY_BONUS, "daily_bonus", "Ежедневный бонус", now),
            )
    wallet = wallet_payload(user["id"])
    if claimed:
        await manager.send_to_user(user["id"], {"type": "wallet", "wallet": wallet})
    return {
        "claimed": claimed,
        "amount": DAILY_BONUS if claimed else 0,
        "message": f"Начислено {DAILY_BONUS} рубликов!" if claimed else "Бонус уже получен сегодня. Возвращайтесь завтра!",
        "wallet": wallet,
    }


@app.post("/api/wallet/topup")
async def topup(
    payload: TopUpIn, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    """Демо-пополнение отключено: пополнение только через заявку владельцу."""
    raise HTTPException(status_code=410, detail="Демо-пополнение отключено. Создайте заявку на пополнение в разделе «Пополнить → Карта».")
    now = db.now_ms()
    with db.transaction() as conn:
        conn.execute("UPDATE users SET balance = balance + ? WHERE id=?", (amount, user["id"]))
        conn.execute(
            "INSERT INTO wallet_transactions(user_id, amount, kind, note, created_at) VALUES (?,?,?,?,?)",
            (user["id"], amount, "demo", "Демо-пополнение", now),
        )
    wallet = wallet_payload(user["id"])
    await manager.send_to_user(
        user["id"], {"type": "wallet", "wallet": wallet, "credited": amount, "reason": "demo"}
    )
    return {
        "status": "demo",
        "credited": amount,
        "message": f"Демо-пополнение: +{amount} рубликов",
        "requested_amount": amount,
        "wallet": wallet,
    }


@app.post("/api/wallet/redeem")
async def redeem_code(
    payload: RedeemIn, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    """Атомарная активация кода пополнения (код пополнения): код уникален и одноразовый."""
    code = normalize_code(payload.code)
    if not code:
        raise HTTPException(status_code=422, detail="Введите код")
    now = db.now_ms()
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT code, coins, used_by FROM redeem_codes WHERE code=?", (code,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Код не найден")
        coins = int(row["coins"])
        # Атомарность: обновление сработает только если код ещё не использован.
        cur = conn.execute(
            "UPDATE redeem_codes SET used_by=?, used_at=? WHERE code=? AND used_by IS NULL",
            (user["id"], now, code),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=409, detail="Код уже использован")
        conn.execute("UPDATE users SET balance = balance + ? WHERE id=?", (coins, user["id"]))
        conn.execute(
            "INSERT INTO wallet_transactions(user_id, amount, kind, note, created_at) VALUES (?,?,?,?,?)",
            (user["id"], coins, "code", f"Активация кода {code}", now),
        )
    wallet = wallet_payload(user["id"])
    await manager.send_to_user(
        user["id"], {"type": "wallet", "wallet": wallet, "credited": coins, "reason": "code"}
    )
    return {
        "ok": True,
        "code": code,
        "coins": coins,
        "message": f"Начислено {coins} рубликов!",
        "wallet": wallet,
    }


@app.get("/api/wallet/transactions")
async def wallet_transactions(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    rows = db.query(
        "SELECT * FROM wallet_transactions WHERE user_id=? ORDER BY id DESC LIMIT 50",
        (user["id"],),
    )
    return {"transactions": rows}


# --------------------------------------------------------------------------- #
# REST: gifts
# --------------------------------------------------------------------------- #
def inventory_payload(user_id: int) -> list[dict[str, Any]]:
    rows = db.query(
        """SELECT gift_id, COUNT(*) AS count FROM inventory
           WHERE user_id=? AND used_at IS NULL GROUP BY gift_id""",
        (user_id,),
    )
    counts = {r["gift_id"]: int(r["count"]) for r in rows}
    return [{"gift_id": g["id"], "count": counts.get(g["id"], 0)} for g in GIFTS]


def buy_gift_for(user_id: int, gift_id: str) -> int:
    gift = GIFT_BY_ID.get(gift_id)
    if not gift:
        raise HTTPException(status_code=404, detail="Подарок не найден")
    now = db.now_ms()
    with db.transaction() as conn:
        cur = conn.execute(
            "UPDATE users SET balance = balance - ? WHERE id = ? AND balance >= ?",
            (gift["price"], user_id, gift["price"]),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=400, detail="Недостаточно рубликов")
        conn.execute(
            "INSERT INTO inventory(user_id, gift_id, purchased_at) VALUES (?,?,?)",
            (user_id, gift_id, now),
        )
        conn.execute(
            "INSERT INTO wallet_transactions(user_id, amount, kind, note, created_at) VALUES (?,?,?,?,?)",
            (user_id, -gift["price"], "gift_buy", f"Покупка подарка «{gift['name']}»", now),
        )
    row = db.query_one("SELECT balance FROM users WHERE id=?", (user_id,))
    return int(row["balance"]) if row else 0


async def send_gift_to_chat(
    user_id: int, chat_id: int, gift_id: str, text: str | None = None, client_id: str | None = None
) -> dict[str, Any]:
    gift = GIFT_BY_ID.get(gift_id)
    if not gift:
        raise HTTPException(status_code=404, detail="Подарок не найден")
    require_member(chat_id, user_id)
    owned = db.query_one(
        """SELECT id FROM inventory WHERE user_id=? AND gift_id=? AND used_at IS NULL
           ORDER BY id LIMIT 1""",
        (user_id, gift_id),
    )
    if not owned:
        raise HTTPException(status_code=400, detail="Сначала купите подарок")
    now = db.now_ms()
    with db.transaction() as conn:
        cur = conn.execute(
            "UPDATE inventory SET used_at=? WHERE id=? AND used_at IS NULL", (now, owned["id"])
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=409, detail="Подарок уже отправлен")
    note = (text or "").strip()[:400]
    row = create_message(
        chat_id, user_id, mtype="gift", text=note, gift_id=gift_id, client_id=client_id
    )
    await push_message(row)
    fresh = db.query_one("SELECT * FROM messages WHERE id=?", (row["id"],))
    return {
        "message": serialize_message(fresh or row),
        "balance": wallet_payload(user_id)["balance"],
        "inventory": inventory_payload(user_id),
        "wallet": wallet_payload(user_id),
    }


@app.get("/api/gifts/catalog")
async def gift_catalog() -> dict[str, Any]:
    return {"gifts": GIFTS, "currency": "рублики"}


@app.get("/api/gifts/inventory")
async def gift_inventory(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return {"inventory": inventory_payload(user["id"]), "wallet": wallet_payload(user["id"])}


@app.post("/api/gifts/buy")
async def buy_gift(
    payload: BuyGiftIn, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    balance = buy_gift_for(user["id"], payload.gift_id)
    wallet = wallet_payload(user["id"])
    await manager.send_to_user(user["id"], {"type": "wallet", "wallet": wallet})
    return {
        "gift": GIFT_BY_ID[payload.gift_id],
        "balance": balance,
        "wallet": wallet,
        "inventory": inventory_payload(user["id"]),
    }


@app.post("/api/gifts/send")
async def send_gift(
    payload: SendGiftIn, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    return await send_gift_to_chat(
        user["id"], payload.chat_id, payload.gift_id, payload.text, payload.client_id
    )


@app.post("/api/gifts/buy-and-send")
async def buy_and_send_gift(
    payload: SendGiftIn, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    require_member(payload.chat_id, user["id"])
    if payload.gift_id not in GIFT_BY_ID:
        raise HTTPException(status_code=404, detail="Подарок не найден")
    buy_gift_for(user["id"], payload.gift_id)
    wallet = wallet_payload(user["id"])
    await manager.send_to_user(user["id"], {"type": "wallet", "wallet": wallet})
    return await send_gift_to_chat(
        user["id"], payload.chat_id, payload.gift_id, payload.text, payload.client_id
    )


# --------------------------------------------------------------------------- #
# WebSocket
# --------------------------------------------------------------------------- #
@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket, token: str | None = Query(default=None)) -> None:
    user = get_user_by_token(token or "")
    if not user:
        await ws.close(code=4401)
        return
    await ws.accept()
    user_id = user["id"]
    became_online = await manager.connect(user_id, ws)
    await ws.send_json(
        {
            "type": "hello",
            "user": public_user(user),
            "online_user_ids": manager.online_ids(),
            "wallet": wallet_payload(user_id),
            "server_time": db.now_ms(),
        }
    )
    if became_online:
        peer_ids: set[int] = set()
        for row in db.query("SELECT chat_id FROM chat_members WHERE user_id=?", (user_id,)):
            peer_ids.update(chat_member_ids(row["chat_id"]))
        peer_ids.discard(user_id)
        await manager.broadcast(
            list(peer_ids), {"type": "presence", "user_id": user_id, "online": True}, skip=user_id
        )
    try:
        while True:
            try:
                data = await ws.receive_json()
            except (WebSocketDisconnect, RuntimeError):
                break
            except Exception:
                await ws.send_json({"type": "error", "message": "Некорректный JSON"})
                continue
            mtype = data.get("type")
            if mtype == "ping":
                await ws.send_json({"type": "pong", "server_time": db.now_ms()})
            elif mtype == "typing":
                chat_id = data.get("chat_id")
                if isinstance(chat_id, int):
                    try:
                        require_member(chat_id, user_id)
                    except HTTPException:
                        continue
                    await manager.broadcast(
                        chat_member_ids(chat_id),
                        {
                            "type": "typing",
                            "chat_id": chat_id,
                            "user_id": user_id,
                            "display_name": user["display_name"],
                            "typing": bool(data.get("typing", True)),
                        },
                        skip=user_id,
                    )
            elif mtype == "message":
                chat_id = data.get("chat_id")
                text = (data.get("text") or "").strip()
                client_id = data.get("client_id")
                if not isinstance(chat_id, int) or not text:
                    await ws.send_json(
                        {"type": "error", "message": "Нужны chat_id и текст", "client_id": client_id}
                    )
                    continue
                if len(text) > MAX_TEXT_LEN:
                    text = text[:MAX_TEXT_LEN]
                try:
                    require_member(chat_id, user_id)
                except HTTPException:
                    await ws.send_json(
                        {"type": "error", "message": "Чат не найден", "client_id": client_id}
                    )
                    continue
                row = create_message(chat_id, user_id, text=text, client_id=client_id)
                await push_message(row)
            elif mtype == "read":
                chat_id = data.get("chat_id")
                message_id = data.get("message_id")
                if isinstance(chat_id, int):
                    try:
                        await mark_read(
                            chat_id, user_id, message_id if isinstance(message_id, int) else None
                        )
                    except HTTPException:
                        continue
            elif mtype == "gift":
                chat_id = data.get("chat_id")
                gift_id = data.get("gift_id")
                if isinstance(chat_id, int) and isinstance(gift_id, str):
                    try:
                        await send_gift_to_chat(
                            user_id,
                            chat_id,
                            gift_id,
                            data.get("text"),
                            data.get("client_id"),
                        )
                    except HTTPException as exc:
                        await ws.send_json(
                            {"type": "error", "message": exc.detail, "client_id": data.get("client_id")}
                        )
            else:
                from . import extras as _extras
                handled = await _extras.handle_ws(ws, user_id, data)
                if not handled:
                    await ws.send_json({"type": "error", "message": f"Неизвестный тип: {mtype}"})
    finally:
        went_offline = await manager.disconnect(user_id, ws)
        if went_offline:
            peer_ids = set()
            for row in db.query("SELECT chat_id FROM chat_members WHERE user_id=?", (user_id,)):
                peer_ids.update(chat_member_ids(row["chat_id"]))
            peer_ids.discard(user_id)
            await manager.broadcast(
                list(peer_ids), {"type": "presence", "user_id": user_id, "online": False}
            )


from . import extras as _extras_module  # noqa: E402
_extras_module.install(app)


@app.exception_handler(HTTPException)
async def http_exception_handler(request, exc: HTTPException):  # type: ignore[no-untyped-def]
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
