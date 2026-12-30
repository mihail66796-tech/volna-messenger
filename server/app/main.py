"""Волна (Volna) messenger — FastAPI + SQLite + WebSocket backend.

REST + realtime API for a private-chat messenger with a playful "рублики"
wallet and animated gift messages. No secrets required: everything is
configured through optional environment variables (see README / render.yaml).
"""
from __future__ import annotations

import asyncio
import os
import re
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import db
from .codes import normalize_code
from .gifts import DAILY_BONUS, GIFT_BY_ID, GIFTS, START_BALANCE
from .security import hash_password, new_token, pick_avatar_color, verify_password

USERNAME_RE = re.compile(r"^[a-zA-Z0-9_]{3,32}$")
MAX_TEXT_LEN = 4000

app = FastAPI(title="Волна API", version="1.0.0", docs_url="/docs", redoc_url=None)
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
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=4, max_length=128)
    display_name: str = Field(min_length=1, max_length=40)


class LoginIn(BaseModel):
    username: str
    password: str


class ProfileUpdateIn(BaseModel):
    display_name: str = Field(min_length=1, max_length=40)


class ChatCreateIn(BaseModel):
    username: str | None = None
    user_id: int | None = None


class MessageIn(BaseModel):
    text: str
    client_id: str | None = None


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


manager = ConnectionManager()


# --------------------------------------------------------------------------- #
# Data helpers
# --------------------------------------------------------------------------- #
def public_user(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"],
        "avatar_color": row["avatar_color"],
        "online": manager.is_online(row["id"]),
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
    return {
        "id": row["id"],
        "chat_id": row["chat_id"],
        "sender_id": row["sender_id"],
        "type": row["type"],
        "text": row["text"] or "",
        "gift_id": row["gift_id"],
        "gift": GIFT_BY_ID.get(row["gift_id"]) if row["gift_id"] else None,
        "status": row["status"],
        "client_id": row["client_id"],
        "created_at": row["created_at"],
    }


def get_user(user_id: int) -> dict[str, Any] | None:
    return db.query_one("SELECT * FROM users WHERE id=?", (user_id,))


def get_user_by_token(token: str) -> dict[str, Any] | None:
    row = db.query_one(
        "SELECT u.* FROM tokens t JOIN users u ON u.id = t.user_id WHERE t.token=?",
        (token,),
    )
    return row


def bearer_token(authorization: str | None) -> str:
    if not authorization:
        raise HTTPException(status_code=401, detail="Требуется авторизация")
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise HTTPException(status_code=401, detail="Некорректный заголовок авторизации")
    return parts[1].strip()


async def current_user(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    user = get_user_by_token(bearer_token(authorization))
    if not user:
        raise HTTPException(status_code=401, detail="Сессия недействительна, войдите заново")
    return user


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
    chat = db.query_one("SELECT * FROM chats WHERE id=?", (chat_id,))
    member = require_member(chat_id, viewer_id)
    peer = chat_peer(chat_id, viewer_id)
    last_row = db.query_one(
        "SELECT * FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT 1", (chat_id,)
    )
    unread = db.query_one(
        """SELECT COUNT(*) AS c FROM messages
           WHERE chat_id=? AND id > ? AND sender_id != ?""",
        (chat_id, member["last_read_message_id"], viewer_id),
    )
    last_message = serialize_message(last_row) if last_row else None
    updated_at = last_row["created_at"] if last_row else chat["created_at"]
    return {
        "id": chat_id,
        "peer": public_user(peer) if peer else None,
        "last_message": last_message,
        "unread_count": int(unread["c"]) if unread else 0,
        "updated_at": updated_at,
        "created_at": chat["created_at"],
    }


def get_or_create_chat(user_id: int, peer_id: int) -> int:
    if peer_id == user_id:
        raise HTTPException(status_code=400, detail="Нельзя создать чат с самим собой")
    if not get_user(peer_id):
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    existing = db.query_one(
        """SELECT cm1.chat_id FROM chat_members cm1
           JOIN chat_members cm2 ON cm1.chat_id = cm2.chat_id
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
) -> dict[str, Any]:
    msg_id = db.execute(
        """INSERT INTO messages(chat_id, sender_id, type, text, gift_id, client_id, status, created_at)
           VALUES (?,?,?,?,?,?, 'sent', ?)""",
        (chat_id, sender_id, mtype, text, gift_id, client_id, db.now_ms()),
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
    return {"name": "Волна API", "version": "1.0.0", "docs": "/docs", "health": "/health"}


@app.post("/api/auth/register")
async def register(payload: RegisterIn) -> dict[str, Any]:
    username = payload.username.strip().lower()
    if not USERNAME_RE.match(username):
        raise HTTPException(
            status_code=422,
            detail="Логин: 3–32 символа, только латиница, цифры и «_»",
        )
    display_name = payload.display_name.strip()
    if not display_name:
        raise HTTPException(status_code=422, detail="Укажите отображаемое имя")
    exists = db.query_one("SELECT id FROM users WHERE username=?", (username,))
    if exists:
        raise HTTPException(status_code=409, detail="Такой логин уже занят")
    now = db.now_ms()
    password_hash = hash_password(payload.password)
    color = pick_avatar_color(username)
    with db.transaction() as conn:
        cur = conn.execute(
            """INSERT INTO users(username, password_hash, display_name, avatar_color, balance, created_at)
               VALUES (?,?,?,?,?,?)""",
            (username, password_hash, display_name, color, START_BALANCE, now),
        )
        user_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO wallet_transactions(user_id, amount, kind, note, created_at) VALUES (?,?,?,?,?)",
            (user_id, START_BALANCE, "welcome", "Приветственный бонус", now),
        )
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
    name = payload.display_name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Имя не может быть пустым")
    db.execute("UPDATE users SET display_name=? WHERE id=?", (name, user["id"]))
    updated = get_user(user["id"])
    assert updated is not None
    return {"user": public_user(updated)}


@app.get("/api/users/search")
async def search_users(
    q: str = Query(default="", max_length=64),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    term = q.strip().lower()
    if term:
        rows = db.query(
            """SELECT * FROM users
               WHERE id != ? AND (username LIKE ? OR lower(display_name) LIKE ?)
               ORDER BY username LIMIT 20""",
            (user["id"], f"%{term}%", f"%{term}%"),
        )
    else:
        rows = db.query(
            "SELECT * FROM users WHERE id != ? ORDER BY created_at DESC LIMIT 20",
            (user["id"],),
        )
    return {"users": [public_user(r) for r in rows]}


# --------------------------------------------------------------------------- #
# REST: chats & messages
# --------------------------------------------------------------------------- #
@app.get("/api/chats")
async def list_chats(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    rows = db.query(
        "SELECT chat_id FROM chat_members WHERE user_id=?", (user["id"],)
    )
    chats = [serialize_chat(r["chat_id"], user["id"]) for r in rows]
    chats.sort(key=lambda c: c["updated_at"], reverse=True)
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
               ORDER BY id DESC LIMIT ?""",
            (chat_id, before_id, limit),
        )
    else:
        rows = db.query(
            "SELECT * FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT ?",
            (chat_id, limit),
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
    text = payload.text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="Пустое сообщение")
    if len(text) > MAX_TEXT_LEN:
        raise HTTPException(status_code=422, detail="Сообщение слишком длинное")
    row = create_message(chat_id, user["id"], text=text, client_id=payload.client_id)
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
    """Бесплатное демо-пополнение для тестирования (реальные платежи не подключены)."""
    amount = payload.amount
    now = db.now_ms()
    with db.transaction() as conn:
        conn.execute("UPDATE users SET balance = balance + ? WHERE id=?", (amount, user["id"]))
        conn.execute(
            "INSERT INTO wallet_transactions(user_id, amount, kind, note, created_at) VALUES (?,?,?,?,?)",
            (user["id"], amount, "demo", "Демо-пополнение (тестовые рублики)", now),
        )
    wallet = wallet_payload(user["id"])
    await manager.send_to_user(
        user["id"], {"type": "wallet", "wallet": wallet, "credited": amount, "reason": "demo"}
    )
    return {
        "status": "demo",
        "credited": amount,
        "message": f"Демо-пополнение: +{amount} рубликов (тестовые, не настоящие деньги)",
        "requested_amount": amount,
        "wallet": wallet,
    }


@app.post("/api/wallet/redeem")
async def redeem_code(
    payload: RedeemIn, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    """Атомарная активация кода пополнения (код с FunPay): код уникален и одноразовый."""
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


@app.exception_handler(HTTPException)
async def http_exception_handler(request, exc: HTTPException):  # type: ignore[no-untyped-def]
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
