"""Волна 2.0: email-коды, платежи и подписки, каналы, стикеры, реакции,
медиа, звонки, уровни подарков и ломбард.

Модуль подключается в конце app.main через install(app), чтобы использовать
общие зависимости (db, manager, current_user, serialize_*).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import imaplib
import json
import os
import random
import re
import secrets
import smtplib
import time
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from typing import Any

from fastapi import Depends, File, HTTPException, Query, UploadFile, WebSocket
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import codes, db

BOT_USERNAME = "volna"
OWNER_USERNAME = "owner"
ANNOUNCEMENTS_USERNAME = "volna_news"

EMAIL_CODE_TTL_MS = 10 * 60 * 1000
EMAIL_RESEND_COOLDOWN_MS = 60 * 1000
EMAIL_MAX_ATTEMPTS = 5
REACTIONS_FREE = 1
REACTIONS_PREMIUM = 3
ALLOWED_REACTIONS = ["👍", "❤️", "😂", "🔥", "😭", "😍", "👌"]
PREMIUM_PRICES = {"premium": 199, "premium_plus": 399}
PREMIUM_FEATURES = {
    "premium": [
        "3 реакции на сообщение",
        "Максимум 50 каналов",
        "Загрузка файлов до 100 МБ (в 2 раза больше)",
        "Бейдж Premium в профиле",
        "Кастомные темы и иконки приложения",
        "Эмодзи-статус",
    ],
    "premium_plus": [
        "Всё из «Волна Premium»",
        "Максимум 200 каналов",
        "Загрузка файлов до 200 МБ (в 4 раза больше)",
        "Приоритетная бейдж-рамка «Premium+»",
        "Ранний доступ к новым функциям",
        "Эмодзи-статус и все темы",
    ],
}
ICONS = ["default", "blue", "dark", "mono", "purple", "green"]
THEMES = ["default", "ocean", "sunset", "forest", "midnight", "candy"]
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
USERNAME_RE = re.compile(r"^[a-zA-Z0-9_]{5,32}$")
FILE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")


def _core():
    from . import main as core  # imported lazily to avoid circular import

    return core


def _upload_root() -> str:
    default = os.path.join(os.path.dirname(os.path.abspath(db.DB_PATH)), "uploads")
    root = os.environ.get("UPLOAD_DIR", default)
    os.makedirs(root, exist_ok=True)
    return root


def _sticker_root() -> str:
    default = os.path.join(os.path.dirname(os.path.abspath(db.DB_PATH)), "stickers")
    root = os.environ.get("STICKER_DIR", default)
    os.makedirs(root, exist_ok=True)
    return root


def _safe_ext(name: str, content_type: str) -> str:
    base = os.path.basename(name or "file")
    ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
    if not re.match(r"^[a-z0-9]{1,8}$", ext):
        ext = ""
    if not ext:
        ct = (content_type or "").lower()
        ext = {
            "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif",
            "video/mp4": "mp4", "video/webm": "webm", "video/quicktime": "mov",
            "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/ogg": "ogg", "audio/webm": "webm",
            "audio/aac": "aac", "application/pdf": "pdf", "text/plain": "txt",
            "application/zip": "zip", "application/msword": "doc",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
        }.get(ct, "bin")
    return ext


# --------------------------------------------------------------------------- #
# Системные аккаунты, бот и каналы
# --------------------------------------------------------------------------- #
def _ensure_user(username: str, display_name: str, *, is_bot: bool = False, verified: bool = False, password: str = "") -> int:
    row = db.query_one("SELECT id FROM users WHERE username=?", (username,))
    if row:
        db.execute(
            "UPDATE users SET verified=?, is_bot=? WHERE id=?",
            (1 if verified else 0, 1 if is_bot else 0, row["id"]),
        )
        return int(row["id"])
    core = _core()
    pwd = password or secrets.token_urlsafe(24)
    color = core.pick_avatar_color(username)
    now = db.now_ms()
    uid = db.execute(
        """INSERT INTO users(username, password_hash, display_name, avatar_color, balance, created_at,
                              verified, is_bot, email_verified)
           VALUES (?,?,?,?,?,?,?,?,1)""",
        (username, core.hash_password(pwd), display_name, color, 0, now, 1 if verified else 0, 1 if is_bot else 0),
    )
    return int(uid)


def ensure_system_accounts() -> dict[str, int]:
    bot_id = _ensure_user(BOT_USERNAME, "Волна", is_bot=True, verified=True)
    owner_pwd = os.environ.get("OWNER_PASSWORD", "1Qaz0plmn")
    owner_id = _ensure_user(OWNER_USERNAME, "Владелец «Волны»", verified=True, password=owner_pwd)
    # Канал анонсов
    ann = db.query_one("SELECT id FROM chats WHERE kind='channel' AND username=?", (ANNOUNCEMENTS_USERNAME,))
    if not ann:
        now = db.now_ms()
        cid = db.execute(
            """INSERT INTO chats(kind, title, username, description, owner_id, pinned, created_at, updated_at)
               VALUES ('channel', ?, ?, ?, ?, 1, ?, ?)""",
            (
                "Волна • анонсы",
                ANNOUNCEMENTS_USERNAME,
                "Официальный канал мессенджера «Волна»: новости, обновления и оплата.",
                owner_id,
                now,
                now,
            ),
        )
        db.execute(
            "INSERT OR IGNORE INTO chat_members(chat_id, user_id, role, joined_at) VALUES (?,?, 'owner', ?)",
            (cid, owner_id, db.now_ms()),
        )
        try:
            _core().create_message(
                int(cid), bot_id, mtype="service",
                text="Добро пожаловать в официальный канал «Волны»! Здесь публикуются новости, обновления и инструкции по оплате.",
                service="announcement",
            )
        except Exception as exc:
            print(f"[extras] announcement seed: {exc}")
    else:
        cid = int(ann["id"])
        db.execute(
            "INSERT OR IGNORE INTO chat_members(chat_id, user_id, role, joined_at) VALUES (?,?, 'owner', ?)",
            (cid, owner_id, db.now_ms()),
        )
    # Бот как администратор канала (для публикаций)
    db.execute(
        "INSERT OR IGNORE INTO chat_members(chat_id, user_id, role, joined_at) VALUES (?,?, 'admin', ?)",
        (cid, bot_id, db.now_ms()),
    )
    for urow in db.query("SELECT id FROM users"):
        db.execute(
            "INSERT OR IGNORE INTO chat_members(chat_id, user_id, role, joined_at) VALUES (?,?, 'member', ?)",
            (cid, urow["id"], db.now_ms()),
        )
    return {"bot_id": bot_id, "owner_id": owner_id, "announcements_chat_id": cid}


def _saved_chat(user_id: int) -> int:
    row = db.query_one("SELECT id FROM chats WHERE kind='saved' AND owner_id=?", (user_id,))
    if row:
        chat_id = int(row["id"])
    else:
        now = db.now_ms()
        chat_id = int(
            db.execute(
                """INSERT INTO chats(kind, title, owner_id, pinned, created_at, updated_at)
                   VALUES ('saved', 'Избранные', ?, 1, ?, ?)""",
                (user_id, now, now),
            )
        )
    db.execute("INSERT OR IGNORE INTO chat_members(chat_id, user_id, role, joined_at) VALUES (?,?, 'owner', ?)", (chat_id, user_id, db.now_ms()))
    db.execute("UPDATE chat_members SET role='owner' WHERE chat_id=? AND user_id=?", (chat_id, user_id))
    return chat_id


def _bot_chat(user_id: int, bot_id: int) -> int:
    row = db.query_one(
        """SELECT c.id FROM chats c JOIN chat_members a ON a.chat_id=c.id AND a.user_id=?
           JOIN chat_members b ON b.chat_id=c.id AND b.user_id=?
           WHERE c.kind='bot' LIMIT 1""",
        (user_id, bot_id),
    )
    if row:
        return int(row["id"])
    now = db.now_ms()
    cid = db.execute(
        "INSERT INTO chats(kind, title, owner_id, created_at, updated_at) VALUES ('bot', 'Волна', ?, ?, ?)",
        (bot_id, now, now),
    )
    for uid, role in ((user_id, "member"), (bot_id, "admin")):
        db.execute("INSERT OR IGNORE INTO chat_members(chat_id, user_id, role, joined_at) VALUES (?,?,?,?)", (cid, uid, role, now))
    return int(cid)


def ensure_system_chats(user_id: int) -> None:
    ids = ensure_system_accounts()
    _saved_chat(user_id)
    _bot_chat(user_id, ids["bot_id"])
    db.execute(
        "INSERT OR IGNORE INTO chat_members(chat_id, user_id, role, joined_at) VALUES (?,?, 'member', ?)",
        (ids["announcements_chat_id"], user_id, db.now_ms()),
    )


def _bot_message_no_push(user_id: int, sender_id: int, text: str, service: str = "") -> dict[str, Any]:
    core = _core()
    bot_id = ensure_system_accounts()["bot_id"]
    chat_id = _bot_chat(user_id, bot_id)
    row = core.create_message(chat_id, sender_id or bot_id, mtype="service", text=text, service=service)
    return row


async def send_bot_message(user_id: int, text: str, service: str = "") -> dict[str, Any]:
    core = _core()
    bot_id = ensure_system_accounts()["bot_id"]
    chat_id = _bot_chat(user_id, bot_id)
    row = core.create_message(chat_id, bot_id, mtype="service", text=text, service=service)
    await core.push_message(row)
    return row


async def post_announcement(text: str, service: str = "", sender_id: int | None = None) -> dict[str, Any]:
    core = _core()
    ids = ensure_system_accounts()
    cid = ids["announcements_chat_id"]
    sid = sender_id or ids["owner_id"]
    row = core.create_message(cid, sid, mtype="service", text=text, service=service or "announcement")
    await core.push_message(row)
    return row


async def on_user_registered(user_id: int) -> None:
    try:
        ensure_system_chats(user_id)
        await send_bot_message(
            user_id,
            "Добро пожаловать в «Волну»! Общайтесь, отправляйте фото, голосовые и подарки. "
            "Пополнение баланса — по карте в разделе «Кошелёк»: создайте заявку и дождитесь подтверждения.",
            service="bot_welcome",
        )
    except Exception as exc:  # не ломаем регистрацию
        print(f"[extras] on_user_registered: {exc}")


# --------------------------------------------------------------------------- #
# Настройки приложения (БД) и почта
# --------------------------------------------------------------------------- #
SETTING_EMAIL = "email_settings"
SETTING_DOWNLOAD = "download_url"
DEFAULT_DOWNLOAD_URL = "https://gofile.io/d/LwlZn7tb"
CONTACTS_SALT = "volna-contacts-v1"
APP_VERSION = "2.1.0"
APP_VERSION_CODE = 8
MAX_CONTACT_HASHES = 5000
EMAIL_NOT_CONFIGURED = "Почта не настроена: владелец должен указать SMTP или Resend в настройках"


def get_setting(key: str, default: str = "") -> str:
    row = db.query_one("SELECT value FROM app_settings WHERE key=?", (key,))
    return str(row["value"]) if row and row.get("value") is not None else default


def set_setting(key: str, value: str) -> None:
    db.execute(
        """INSERT INTO app_settings(key, value, updated_at) VALUES (?,?,?)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
        (key, value, db.now_ms()),
    )


def _db_email_raw() -> dict[str, Any]:
    try:
        raw = get_setting(SETTING_EMAIL, "")
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


def resolve_email_config() -> dict[str, Any]:
    """Приоритет: настройки из БД → переменные окружения."""
    raw = _db_email_raw()
    def pick(db_key: str, env_key: str, default: str = "") -> str:
        val = raw.get(db_key)
        if val is not None and str(val).strip():
            return str(val).strip()
        return (os.environ.get(env_key) or default).strip()

    smtp_host = pick("smtp_host", "SMTP_HOST")
    smtp_port = pick("smtp_port", "SMTP_PORT", "465")
    smtp_user = pick("smtp_user", "SMTP_USER")
    smtp_password = pick("smtp_password", "SMTP_PASS") or (os.environ.get("SMTP_PASSWORD") or "").strip()
    smtp_tls = raw.get("smtp_tls")
    if smtp_tls is None:
        smtp_tls = os.environ.get("SMTP_TLS", "1") != "0"
    smtp_from = pick("smtp_from", "SMTP_FROM") or pick("mail_from", "MAIL_FROM") or smtp_user or (f"noreply@{smtp_host}" if smtp_host else "")
    resend_key = pick("resend_api_key", "RESEND_API_KEY")
    resend_from = pick("resend_from", "MAIL_FROM", "Волна <onboarding@resend.dev>")
    if not smtp_from:
        smtp_from = resend_from
    configured = bool(smtp_host or resend_key)
    source = "db" if (raw.get("smtp_host") or raw.get("resend_api_key")) else ("env" if configured else "")
    return {
        "smtp_host": smtp_host,
        "smtp_port": int(smtp_port or 465) if str(smtp_port).isdigit() else 465,
        "smtp_user": smtp_user,
        "smtp_password": smtp_password,
        "smtp_from": smtp_from,
        "smtp_tls": bool(smtp_tls),
        "resend_api_key": resend_key,
        "resend_from": resend_from,
        "mail_from": pick("mail_from", "MAIL_FROM", smtp_from),
        "configured": configured,
        "source": source,
    }


def public_email_settings() -> dict[str, Any]:
    cfg = resolve_email_config()
    raw = _db_email_raw()
    return {
        "configured": cfg["configured"],
        "source": cfg["source"],
        "smtp_host": raw.get("smtp_host") or "",
        "smtp_port": int(raw.get("smtp_port") or 465) if str(raw.get("smtp_port") or "465").isdigit() else 465,
        "smtp_user": raw.get("smtp_user") or "",
        "smtp_from": raw.get("smtp_from") or "",
        "smtp_tls": bool(raw.get("smtp_tls", True)),
        "resend_from": raw.get("resend_from") or "",
        "mail_from": raw.get("mail_from") or "",
        "password_set": bool(cfg["smtp_password"]),
        "resend_key_set": bool(cfg["resend_api_key"]),
        "effective_smtp_host": cfg["smtp_host"],
        "effective_from": cfg["mail_from"] or cfg["smtp_from"],
        "download_url": get_setting(SETTING_DOWNLOAD, DEFAULT_DOWNLOAD_URL) or DEFAULT_DOWNLOAD_URL,
    }


def _email_provider_configured() -> bool:
    return bool(resolve_email_config()["configured"])


def _require_email_configured() -> dict[str, Any]:
    cfg = resolve_email_config()
    if not cfg["configured"]:
        raise HTTPException(status_code=503, detail=EMAIL_NOT_CONFIGURED)
    return cfg


def _message_html(code: str, purpose: str) -> str:
    title = "Подтверждение регистрации" if purpose == "register" else "Вход в аккаунт"
    return (
        "<div style=\"font-family:Arial,sans-serif;max-width:520px;margin:0 auto;padding:24px;"
        "background:#f4f8ff;border-radius:16px;color:#10233f\">"
        "<h2 style=\"margin:0 0 8px;color:#2b8cff\">Волна</h2>"
        f"<p style=\"margin:0 0 16px;font-size:15px\">{title}</p>"
        f"<div style=\"font-size:38px;font-weight:bold;letter-spacing:8px;text-align:center;"
        f"background:#ffffff;border-radius:12px;padding:18px 8px;margin:12px 0\">{code}</div>"
        "<p style=\"font-size:14px\">Код действует <b>10 минут</b>. Никому не сообщайте его.</p>"
        "<p style=\"font-size:13px;color:#60738f\">Если вы не запрашивали код — просто проигнорируйте это письмо.</p>"
        "</div>"
    )


def send_email(to_email: str, subject: str, text: str, html: str | None = None) -> str:
    """Отправляет письмо через SMTP (БД→env) или Resend. 503 — не настроено, 502 — ошибка отправки."""
    cfg = _require_email_configured()
    from email.message import EmailMessage

    def build_message(sender: str) -> EmailMessage:
        m = EmailMessage()
        m["From"] = sender
        m["To"] = to_email
        m["Subject"] = subject
        m.set_content(text)
        if html:
            m.add_alternative(html, subtype="html")
        return m

    if cfg["smtp_host"]:
        host = cfg["smtp_host"]
        port = int(cfg["smtp_port"])
        user = cfg["smtp_user"]
        password = cfg["smtp_password"]
        sender = cfg["smtp_from"] or cfg["mail_from"] or user or f"noreply@{host}"
        try:
            if port == 465:
                server = smtplib.SMTP_SSL(host, port, timeout=15)
            else:
                server = smtplib.SMTP(host, port, timeout=15)
                server.ehlo()
                if cfg["smtp_tls"] and port != 25:
                    server.starttls()
                    server.ehlo()
            if user:
                server.login(user, password)
            server.send_message(build_message(sender), from_addr=sender, to_addrs=[to_email])
            server.quit()
            return "smtp"
        except HTTPException:
            raise
        except Exception as exc:
            print(f"[email] SMTP error: {exc}")
            raise HTTPException(status_code=502, detail=f"Не удалось отправить письмо: {exc}")
    if cfg["resend_api_key"]:
        sender = cfg["resend_from"] or cfg["mail_from"] or "Волна <onboarding@resend.dev>"
        payload: dict[str, Any] = {"from": sender, "to": [to_email], "subject": subject, "text": text}
        if html:
            payload["html"] = html
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            "https://api.resend.com/emails",
            data=body,
            headers={"Authorization": f"Bearer {cfg['resend_api_key']}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                if not (200 <= resp.status < 300):
                    raise HTTPException(status_code=502, detail=f"Resend вернул статус {resp.status}")
            return "resend"
        except HTTPException:
            raise
        except Exception as exc:
            print(f"[email] Resend error: {exc}")
            raise HTTPException(status_code=502, detail=f"Не удалось отправить письмо: {exc}")
    raise HTTPException(status_code=503, detail=EMAIL_NOT_CONFIGURED)


def send_email_code(to_email: str, code: str, purpose: str) -> str:
    """Письмо с 6-значным кодом на русском. Возвращает провайдера."""
    subject = "Волна — код подтверждения"
    text = (
        f"Ваш код подтверждения: {code}\n\n"
        f"Код действует 10 минут. Никому не сообщайте его.\n"
        f"Если вы не запрашивали код — просто проигнорируйте это письмо.\n\n"
        f"— Мессенджер «Волна»"
    )
    return send_email(to_email, subject, text, _message_html(code, purpose))


def _store_email_code(email: str, purpose: str, payload: dict[str, Any]) -> str:
    """Проверяет лимиты, отправляет письмо и только после успешной отправки сохраняет код."""
    now = db.now_ms()
    existing = db.query_one("SELECT * FROM email_codes WHERE email=? AND purpose=?", (email, purpose))
    if existing and now - int(existing["created_at"]) < EMAIL_RESEND_COOLDOWN_MS:
        wait = max(1, (EMAIL_RESEND_COOLDOWN_MS - (now - int(existing["created_at"]))) // 1000)
        raise HTTPException(status_code=429, detail=f"Подождите {wait} с перед повторной отправкой кода")
    _require_email_configured()
    code = f"{secrets.randbelow(1000000):06d}"
    send_email_code(email, code, purpose)
    db.execute(
        """INSERT INTO email_codes(email, purpose, code, payload, expires_at, created_at, attempts)
           VALUES (?,?,?,?,?,?,0)
           ON CONFLICT(email, purpose) DO UPDATE SET
             code=excluded.code, payload=excluded.payload, expires_at=excluded.expires_at,
             created_at=excluded.created_at, attempts=0""",
        (email, purpose, code, json.dumps(payload, ensure_ascii=False), now + EMAIL_CODE_TTL_MS, now),
    )
    return code


class EmailRequestIn(BaseModel):
    email: str = Field(max_length=254)
    username: str | None = Field(default=None, max_length=32)
    display_name: str | None = Field(default=None, max_length=64)
    password: str | None = Field(default=None, max_length=128)


class EmailVerifyIn(BaseModel):
    email: str = Field(max_length=254)
    code: str = Field(min_length=4, max_length=12)
    purpose: str = Field(default="register", max_length=16)


class EmailLoginRequestIn(BaseModel):
    email: str = Field(max_length=254)


async def _email_request_register(payload: EmailRequestIn) -> dict[str, Any]:
    core = _core()
    email = payload.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(status_code=422, detail="Некорректный email")
    username = (payload.username or "").strip().lower()
    if not USERNAME_RE.match(username):
        raise HTTPException(status_code=422, detail="Юзернейм: 5–32 символа, латиница, цифры и «_»")
    if username in core.RESERVED_USERNAMES:
        raise HTTPException(status_code=409, detail="Этот юзернейм занят")
    display_name = (payload.display_name or "").strip()[:64]
    if not display_name:
        raise HTTPException(status_code=422, detail="Укажите отображаемое имя")
    password = payload.password or ""
    if len(password) < 4:
        raise HTTPException(status_code=422, detail="Пароль — минимум 4 символа")
    if db.query_one("SELECT id FROM users WHERE lower(username)=?", (username,)):
        raise HTTPException(status_code=409, detail="Этот юзернейм занят")
    if db.query_one("SELECT id FROM users WHERE lower(email)=?", (email,)):
        raise HTTPException(status_code=409, detail="Эта почта уже используется")
    _store_email_code(
        email,
        "register",
        {
            "username": username,
            "display_name": display_name,
            "password_hash": core.hash_password(password),
        },
    )
    return {"ok": True, "email": email, "expires_in": 600, "cooldown": 60, "delivered": True}


async def _email_verify(payload: EmailVerifyIn) -> dict[str, Any]:
    core = _core()
    email = payload.email.strip().lower()
    purpose = payload.purpose if payload.purpose in ("register", "login") else "register"
    now = db.now_ms()
    row = db.query_one("SELECT * FROM email_codes WHERE email=? AND purpose=?", (email, purpose))
    if not row:
        raise HTTPException(status_code=400, detail="Код не запрошен или уже использован")
    if int(row["expires_at"]) < now:
        db.execute("DELETE FROM email_codes WHERE email=? AND purpose=?", (email, purpose))
        raise HTTPException(status_code=410, detail="Код истёк — запросите новый")
    if int(row["attempts"]) >= EMAIL_MAX_ATTEMPTS:
        raise HTTPException(status_code=429, detail="Слишком много попыток — запросите новый код")
    if not hmac.compare_digest(str(row["code"]), payload.code.strip()):
        db.execute("UPDATE email_codes SET attempts=attempts+1 WHERE email=? AND purpose=?", (email, purpose))
        raise HTTPException(status_code=400, detail="Неверный код")
    data = json.loads(row["payload"] or "{}")
    if purpose == "register":
        username = data["username"]
        if db.query_one("SELECT id FROM users WHERE lower(username)=?", (username,)):
            raise HTTPException(status_code=409, detail="Этот юзернейм занят")
        if db.query_one("SELECT id FROM users WHERE lower(email)=?", (email,)):
            raise HTTPException(status_code=409, detail="Эта почта уже используется")
        color = core.pick_avatar_color(username)
        with db.transaction() as conn:
            cur = conn.execute(
                """INSERT INTO users(username, password_hash, display_name, avatar_color, balance, created_at,
                                      email, email_verified)
                   VALUES (?,?,?,?,?,?,?,1)""",
                (username, data["password_hash"], data["display_name"], color, core.START_BALANCE, now, email),
            )
            user_id = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO wallet_transactions(user_id, amount, kind, note, created_at) VALUES (?,?,?,?,?)",
                (user_id, core.START_BALANCE, "welcome", "Приветственный бонус", now),
            )
        db.execute("DELETE FROM email_codes WHERE email=? AND purpose=?", (email, purpose))
        await on_user_registered(user_id)
    else:
        user_id = int(data.get("user_id") or 0)
        urow = db.query_one("SELECT id FROM users WHERE id=?", (user_id,))
        if not urow:
            raise HTTPException(status_code=404, detail="Пользователь не найден")
        db.execute("UPDATE users SET email_verified=1, email=? WHERE id=?", (email, user_id))
        db.execute("DELETE FROM email_codes WHERE email=? AND purpose=?", (email, purpose))
    token = core.new_token()
    db.execute("INSERT INTO tokens(token, user_id, created_at) VALUES (?,?,?)", (token, user_id, now))
    user = core.get_user(user_id)
    assert user is not None
    return {"token": token, "user": core.public_user(user), "wallet": core.wallet_payload(user_id)}


async def _email_request_login(payload: EmailLoginRequestIn) -> dict[str, Any]:
    ident = payload.email.strip().lower()
    user = db.query_one("SELECT * FROM users WHERE lower(email)=? OR lower(username)=?", (ident, ident))
    if not user:
        raise HTTPException(status_code=404, detail="Аккаунт с такой почтой не найден")
    email = (user.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=422, detail="У аккаунта не указана почта — войдите по паролю")
    _store_email_code(email, "login", {"user_id": user["id"]})
    return {"ok": True, "email": email, "expires_in": 600, "cooldown": 60, "delivered": True}


# --------------------------------------------------------------------------- #
# Платежи, подписки, owner
# --------------------------------------------------------------------------- #
def is_owner(user: dict[str, Any]) -> bool:
    return (user.get("username") or "") == OWNER_USERNAME


def require_owner(user: dict[str, Any]) -> None:
    if not is_owner(user):
        raise HTTPException(status_code=403, detail="Доступно только владельцу")


def is_premium_active(user: dict[str, Any]) -> bool:
    return int(user.get("premium_until") or 0) > db.now_ms() and (user.get("premium_plan") or "") in ("premium", "premium_plus")


def payment_info_payload() -> dict[str, Any]:
    return {
        "card_number": os.environ.get("PAYMENT_CARD", "2200701235407175"),
        "card_holder": os.environ.get("PAYMENT_CARD_HOLDER", "Владелец «Волны»"),
        "bank": os.environ.get("PAYMENT_BANK", ""),
        "currency": "RUB",
        "amounts": [25, 50, 100, 200, 300, 500, 1000],
        "min_amount": 25,
        "max_amount": 50000,
        "instructions": [
            "Переведите точную сумму на карту, указанную выше.",
            "Вернитесь в приложение и нажмите «Я перевёл» — создастся заявка.",
            "Владелец проверит поступление и подтвердит заявку (или банк подтвердит автоматически).",
            "Код пополнения или активированная подписка появятся в чате с ботом «Волна».",
        ],
    }


class PaymentRequestIn(BaseModel):
    kind: str = Field(default="topup", max_length=20)
    plan: str = Field(default="", max_length=20)
    amount: int = Field(default=0, ge=0, le=200000)
    comment: str = Field(default="", max_length=500)
    receipt_url: str = Field(default="", max_length=512)


class PaymentReviewIn(BaseModel):
    reason: str = Field(default="", max_length=300)


def _payment_row_payload(row: dict[str, Any], with_user: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": row["id"],
        "user_id": row["user_id"],
        "kind": row["kind"],
        "plan": row["plan"],
        "amount": int(row["amount"]),
        "comment": row["comment"],
        "receipt_url": row["receipt_url"],
        "status": row["status"],
        "code": row["code"] if row["status"] == "approved" else "",
        "created_at": row["created_at"],
        "reviewed_at": row["reviewed_at"],
        "auto": bool(row["auto"]),
    }
    if with_user:
        u = _core().get_user(int(row["user_id"]))
        if u:
            out["user"] = _core().public_user(u)
    return out


async def approve_payment_request(req_id: int, reviewer_id: int, *, auto: bool = False) -> dict[str, Any]:
    core = _core()
    row = db.query_one("SELECT * FROM payment_requests WHERE id=?", (req_id,))
    if not row:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    if row["status"] != "pending":
        raise HTTPException(status_code=409, detail="Заявка уже обработана")
    now = db.now_ms()
    user = core.get_user(int(row["user_id"]))
    if not user:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    kind = row["kind"]
    code_value = ""
    if kind in ("topup", "gift"):
        amount = int(row["amount"])
        if amount <= 0:
            raise HTTPException(status_code=422, detail="Нулевая сумма заявки")
        code_value = codes.generate_code()
        for _ in range(5):
            if not db.query_one("SELECT code FROM redeem_codes WHERE code=?", (code_value,)):
                break
            code_value = codes.generate_code()
        db.execute(
            "INSERT INTO redeem_codes(code, coins, batch, created_at) VALUES (?,?,?,?)",
            (code_value, amount, f"request-{req_id}", now),
        )
        db.execute("UPDATE payment_requests SET status='approved', code=?, reviewed_at=?, reviewed_by=?, auto=? WHERE id=?",
                   (code_value, now, reviewer_id, 1 if auto else 0, req_id))
        await send_bot_message(
            int(user["id"]),
            f"Оплата подтверждена! Ваш код пополнения на {amount} рубликов:\n{code_value}\n"
            f"Нажмите «Скопировать код», затем активируйте его в «Кошелёк → Пополнить». "
            f"Никому не передавайте код — он одноразовый.",
            service="payment_code",
        )
    elif kind in ("premium", "premium_plus"):
        plan = "premium_plus" if kind == "premium_plus" or row["plan"] == "premium_plus" else "premium"
        days = 30
        base = max(now, int(user.get("premium_until") or 0))
        until = base + days * 24 * 60 * 60 * 1000
        db.execute("UPDATE users SET premium_plan=?, premium_until=? WHERE id=?", (plan, until, user["id"]))
        db.execute("UPDATE payment_requests SET status='approved', reviewed_at=?, reviewed_by=?, auto=? WHERE id=?",
                   (now, reviewer_id, 1 if auto else 0, req_id))
        label = "Волна Premium+" if plan == "premium_plus" else "Волна Premium"
        until_str = datetime.fromtimestamp(until / 1000, tz=timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
        await send_bot_message(
            int(user["id"]),
            f"Подписка «{label}» активирована на 30 дней (до {until_str})! "
            f"Доступны 3 реакции, расширенные лимиты загрузки, каналы, темы, иконки и эмодзи-статус.",
            service="premium_activated",
        )
        updated = core.get_user(int(user["id"]))
        if updated:
            await core.manager.broadcast_all({"type": "user_updated", "user": core.public_user(updated)})
    else:
        raise HTTPException(status_code=422, detail="Неизвестный тип заявки")
    updated_row = db.query_one("SELECT * FROM payment_requests WHERE id=?", (req_id,))
    assert updated_row is not None
    result = _payment_row_payload(updated_row)
    return {"ok": True, "request": result, "code": code_value}


class ChannelCreateIn(BaseModel):
    title: str = Field(min_length=1, max_length=128)
    description: str = Field(default="", max_length=255)
    username: str | None = Field(default=None, max_length=32)


class PostIn(BaseModel):
    text: str = Field(default="", max_length=6000)
    media_url: str = Field(default="", max_length=512)
    media_type: str = Field(default="", max_length=32)
    media_name: str = Field(default="", max_length=255)


class PackIn(BaseModel):
    name: str = Field(min_length=1, max_length=30)
    description: str = Field(default="", max_length=120)


class ReactionIn(BaseModel):
    emoji: str = Field(min_length=1, max_length=8)


class EditMessageIn(BaseModel):
    text: str = Field(default="", max_length=6000)


class ForwardIn(BaseModel):
    chat_id: int  # noqa: E501


class SellGiftIn(BaseModel):
    gift_id: str


class PrefsIn(BaseModel):
    app_icon: str | None = Field(default=None, max_length=20)
    theme: str | None = Field(default=None, max_length=20)


# --------------------------------------------------------------------------- #
# Уровни подарков и ломбард
# --------------------------------------------------------------------------- #
def _gift_level(xp: int) -> int:
    return max(1, min(5, 1 + xp // 50))


def add_gift_xp(user_id: int, gift_id: str, sent: bool = False, received: bool = False) -> dict[str, Any]:
    if gift_id not in _core().GIFT_BY_ID:
        return {"xp": 0, "level": 1}
    now = db.now_ms()
    cur = db.query_one("SELECT * FROM gift_progress WHERE user_id=? AND gift_id=?", (user_id, gift_id))
    xp = int((cur or {}).get("xp") or 0) + (10 if sent else 0) + (15 if received else 0)
    db.execute(
        """INSERT INTO gift_progress(user_id, gift_id, xp, sent, received) VALUES (?,?,?,?,?)
           ON CONFLICT(user_id, gift_id) DO UPDATE SET xp=excluded.xp, sent=excluded.sent, received=excluded.received""",
        (user_id, gift_id, xp, int((cur or {}).get("sent") or 0) + (1 if sent else 0),
         int((cur or {}).get("received") or 0) + (1 if received else 0)),
    )
    return {"xp": xp, "level": _gift_level(xp)}


async def _install_monkeypatches() -> None:
    core = _core()
    if getattr(core, "_extras_patched", False):
        return
    orig_buy = core.buy_gift_for
    orig_send = core.send_gift_to_chat

    def buy_wrapped(user_id: int, gift_id: str) -> int:
        inv_id = orig_buy(user_id, gift_id)
        add_gift_xp(user_id, gift_id, sent=True)
        return inv_id

    async def send_wrapped(sender_id: int, chat_id: int, gift_id: str, text: str | None = None, client_id: str | None = None):
        result = await orig_send(sender_id, chat_id, gift_id, text, client_id)
        add_gift_xp(sender_id, gift_id, sent=True)
        # получатель(и) чата
        try:
            for row in core.chat_member_ids(chat_id):
                if row != sender_id:
                    add_gift_xp(row, gift_id, received=True)
        except Exception:
            pass
        return result

    core.buy_gift_for = buy_wrapped
    core.send_gift_to_chat = send_wrapped
    core._extras_patched = True


# --------------------------------------------------------------------------- #
# IMAP-автоподтверждение оплаты
# --------------------------------------------------------------------------- #
def imap_configured() -> bool:
    return bool(os.environ.get("BANK_IMAP_HOST") and os.environ.get("BANK_IMAP_USER"))


def _extract_amount(text: str) -> int | None:
    matches = re.findall(r"(\d[\d\s]{1,8})\s*(?:₽|руб(?:\.|лей)?|RUB)", text, re.IGNORECASE)
    for raw in matches:
        try:
            val = int(re.sub(r"\s+", "", raw))
            if 25 <= val <= 100000:
                return val
        except ValueError:
            continue
    return None


async def poll_imap_once() -> int:
    if not imap_configured():
        return 0
    host = os.environ["BANK_IMAP_HOST"]
    port = int(os.environ.get("BANK_IMAP_PORT", "993"))
    user = os.environ["BANK_IMAP_USER"]
    password = os.environ.get("BANK_IMAP_PASSWORD", "")
    processed = 0
    try:
        mail = imaplib.IMAP4_SSL(host, port, timeout=20)
        mail.login(user, password)
        mailbox = os.environ.get("BANK_IMAP_MAILBOX", "INBOX")
        mail.select(mailbox)
        typ, data = mail.search(None, "UNSEEN")
        if typ != "OK":
            mail.logout()
            return 0
        ids = (data[0] or b"").split()
        owner = db.query_one("SELECT id FROM users WHERE username=?", (OWNER_USERNAME,))
        owner_id = int(owner["id"]) if owner else 0
        for msg_id in ids[-20:]:
            typ, msg_data = mail.fetch(msg_id, "(RFC822)")
            if typ != "OK":
                continue
            raw = b"".join(part[1] for part in msg_data if isinstance(part, tuple))
            body = raw.decode("utf-8", errors="ignore")
            amount = _extract_amount(body)
            if amount:
                pending = db.query(
                    "SELECT * FROM payment_requests WHERE status='pending' AND kind IN ('topup','gift') AND amount<=? ORDER BY created_at LIMIT 5",
                    (amount,),
                )
                target = next((p for p in pending if int(p["amount"]) == amount), None)
                if target:
                    try:
                        await approve_payment_request(int(target["id"]), owner_id, auto=True)
                        processed += 1
                    except Exception as exc:
                        print(f"[imap] approve error: {exc}")
            mail.store(msg_id, "+FLAGS", "\\Seen")
        mail.logout()
    except Exception as exc:
        print(f"[imap] poll error: {exc}")
    return processed


def is_imap_configured() -> bool:
    return imap_configured()


async def _imap_loop() -> None:
    while True:
        try:
            await poll_imap_once()
        except Exception as exc:
            print(f"[imap] loop error: {exc}")
        await asyncio.sleep(30)


class EmailSettingsIn(BaseModel):
    smtp_host: str | None = Field(default=None, max_length=255)
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_user: str | None = Field(default=None, max_length=255)
    smtp_password: str | None = Field(default=None, max_length=512)
    smtp_from: str | None = Field(default=None, max_length=255)
    smtp_tls: bool | None = None
    resend_api_key: str | None = Field(default=None, max_length=512)
    resend_from: str | None = Field(default=None, max_length=255)
    mail_from: str | None = Field(default=None, max_length=255)
    clear_password: bool = False
    clear_resend_key: bool = False
    download_url: str | None = Field(default=None, max_length=512)


class EmailTestIn(BaseModel):
    to: str = Field(max_length=254)


class DownloadSettingsIn(BaseModel):
    download_url: str = Field(max_length=512)


class ContactsMatchIn(BaseModel):
    hashes: list[str] = Field(default_factory=list)


def phone_digits(norm_phone: str) -> str:
    digits = "".join(ch for ch in norm_phone if ch.isdigit())
    if len(digits) == 11 and digits[0] == "8":
        digits = "7" + digits[1:]
    return digits


def phone_hash(phone_digits_value: str) -> str:
    return hashlib.sha256((CONTACTS_SALT + phone_digits_value).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Установка маршрутов
# --------------------------------------------------------------------------- #
def install(app) -> None:
    core = _core()

    # ---------- lifecycle ----------
    @app.on_event("startup")
    async def _extras_startup() -> None:
        try:
            ensure_system_accounts()
            await _install_monkeypatches()
        except Exception as exc:
            print(f"[extras] startup error: {exc}")
        if imap_configured():
            asyncio.create_task(_imap_loop())

    # ---------- email auth ----------
    @app.post("/api/auth/email/request-code")
    async def email_request_code(payload: EmailRequestIn) -> dict[str, Any]:
        return await _email_request_register(payload)

    @app.post("/api/auth/email/login-code/request")
    async def email_login_request(payload: EmailLoginRequestIn) -> dict[str, Any]:
        return await _email_request_login(payload)

    @app.post("/api/auth/email/verify-code")
    async def email_verify_code(payload: EmailVerifyIn) -> dict[str, Any]:
        return await _email_verify(payload)

    # ---------- app info, download, invite ----------
    @app.get("/api/app/info")
    async def app_info() -> dict[str, Any]:
        url = get_setting(SETTING_DOWNLOAD, DEFAULT_DOWNLOAD_URL) or DEFAULT_DOWNLOAD_URL
        return {
            "app_name": "Волна",
            "version": APP_VERSION,
            "version_code": APP_VERSION_CODE,
            "download_url": url,
            "apk_url": url,
            "download_endpoint": "https://volna-server-k6id.onrender.com/download",
            "invite_text": "Я в «Волне» — мессенджер без рекламы. Скачать: https://volna-server-k6id.onrender.com/download",
            "email_configured": _email_provider_configured(),
            "contacts_salt": CONTACTS_SALT,
            "server_time": db.now_ms(),
        }

    @app.get("/download")
    async def download_redirect() -> RedirectResponse:
        url = get_setting(SETTING_DOWNLOAD, DEFAULT_DOWNLOAD_URL) or DEFAULT_DOWNLOAD_URL
        return RedirectResponse(url=url, status_code=302)

    @app.get("/api/invite")
    async def invite_info(user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        url = get_setting(SETTING_DOWNLOAD, DEFAULT_DOWNLOAD_URL) or DEFAULT_DOWNLOAD_URL
        sep = "&" if "?" in url else "?"
        link = f"{url}{sep}invite={user['username']}"
        text = "Я в «Волне» — мессенджер без рекламы. Скачать: https://volna-server-k6id.onrender.com/download"
        return {
            "username": user["username"],
            "user_id": user["id"],
            "download_url": url,
            "link": link,
            "text": text,
            "invite_text": text,
        }

    # ---------- admin: email & download settings ----------
    @app.get("/api/admin/settings/email")
    async def admin_get_email_settings(user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        require_owner(user)
        return public_email_settings()

    @app.put("/api/admin/settings/email")
    async def admin_put_email_settings(
        payload: EmailSettingsIn, user: dict[str, Any] = Depends(core.current_user)
    ) -> dict[str, Any]:
        require_owner(user)
        raw = dict(_db_email_raw())
        for key in ("smtp_host", "smtp_user", "smtp_from", "resend_from", "mail_from"):
            val = getattr(payload, key, None)
            if val is not None:
                raw[key] = val.strip()
        if payload.smtp_port is not None:
            raw["smtp_port"] = int(payload.smtp_port)
        if payload.smtp_tls is not None:
            raw["smtp_tls"] = bool(payload.smtp_tls)
        if payload.smtp_password:
            raw["smtp_password"] = payload.smtp_password.strip()
        if payload.clear_password:
            raw.pop("smtp_password", None)
        if payload.resend_api_key:
            raw["resend_api_key"] = payload.resend_api_key.strip()
        if payload.clear_resend_key:
            raw.pop("resend_api_key", None)
        if payload.smtp_host is not None and not payload.smtp_host.strip():
            raw.pop("smtp_host", None)
        set_setting(SETTING_EMAIL, json.dumps(raw, ensure_ascii=False))
        if payload.download_url is not None and payload.download_url.strip():
            url = payload.download_url.strip()
            if not (url.startswith("http://") or url.startswith("https://")):
                raise HTTPException(status_code=422, detail="Ссылка для скачивания должна начинаться с http(s)://")
            set_setting(SETTING_DOWNLOAD, url)
        return public_email_settings()

    @app.post("/api/admin/settings/email/test")
    async def admin_test_email(
        payload: EmailTestIn, user: dict[str, Any] = Depends(core.current_user)
    ) -> dict[str, Any]:
        require_owner(user)
        to_email = payload.to.strip().lower()
        if not core.EMAIL_RE.match(to_email):
            raise HTTPException(status_code=422, detail="Некорректный email")
        _require_email_configured()
        provider = send_email(
            to_email,
            "Волна — проверка почты",
            "Это тестовое письмо от сервера «Волна». Если вы его получили — отправка писем настроена правильно.\n\n— Мессенджер «Волна»",
            "<div style=\"font-family:Arial,sans-serif;padding:16px\"><h2 style=\"color:#2b8cff\">Волна</h2>"
            "<p>Это тестовое письмо от сервера «Волна». Если вы его получили — отправка писем настроена правильно.</p></div>",
        )
        return {"ok": True, "provider": provider, "message": f"Тестовое письмо отправлено на {to_email} ({provider})", "to": to_email}

    @app.get("/api/admin/settings/download")
    async def admin_get_download(user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        require_owner(user)
        url = get_setting(SETTING_DOWNLOAD, DEFAULT_DOWNLOAD_URL) or DEFAULT_DOWNLOAD_URL
        return {"download_url": url, "default_download_url": DEFAULT_DOWNLOAD_URL}

    @app.put("/api/admin/settings/download")
    async def admin_put_download(
        payload: DownloadSettingsIn, user: dict[str, Any] = Depends(core.current_user)
    ) -> dict[str, Any]:
        require_owner(user)
        url = payload.download_url.strip()
        if not (url.startswith("http://") or url.startswith("https://")):
            raise HTTPException(status_code=422, detail="Ссылка должна начинаться с http(s)://")
        set_setting(SETTING_DOWNLOAD, url)
        return {"ok": True, "download_url": url}

    # ---------- contacts by phone hashes ----------
    @app.post("/api/contacts/match")
    async def match_contacts(
        payload: ContactsMatchIn, user: dict[str, Any] = Depends(core.current_user)
    ) -> dict[str, Any]:
        hashes = []
        for h in payload.hashes[:MAX_CONTACT_HASHES]:
            if isinstance(h, str) and re.match(r"^[0-9a-fA-F]{64}$", h.strip()):
                hashes.append(h.strip().lower())
        if not hashes:
            return {"users": [], "matched": 0}
        wanted = set(hashes)
        rows = db.query(
            "SELECT * FROM users WHERE id != ? AND phone_norm != '' AND phone_verified=1 ORDER BY id LIMIT 5000",
            (user["id"],),
        )
        matched = []
        for row in rows:
            norm = phone_digits(row.get("phone_norm") or row.get("phone") or "")
            if norm and phone_hash(norm) in wanted:
                matched.append(core.public_user(row))
                if len(matched) >= 200:
                    break
        return {"users": matched, "matched": len(matched), "salt": CONTACTS_SALT}


    # ---------- payment info & requests ----------
    @app.get("/api/payment/info")
    async def payment_info() -> dict[str, Any]:
        return payment_info_payload()

    @app.post("/api/payment/requests")
    async def create_payment_request(
        payload: PaymentRequestIn, user: dict[str, Any] = Depends(core.current_user)
    ) -> dict[str, Any]:
        kind = payload.kind.strip().lower()
        plan = payload.plan.strip().lower()
        amount = int(payload.amount)
        if kind in ("premium", "premium_plus"):
            plan = kind if kind == "premium_plus" else (plan if plan == "premium_plus" else "premium")
            kind = plan
            amount = PREMIUM_PRICES[plan]
        elif kind not in ("topup", "gift"):
            raise HTTPException(status_code=422, detail="Неизвестный тип заявки")
        if amount < 25:
            raise HTTPException(status_code=422, detail="Минимальная сумма — 25 ₽")
        if amount > 50000:
            raise HTTPException(status_code=422, detail="Максимальная сумма — 50 000 ₽")
        now = db.now_ms()
        req_id = db.execute(
            """INSERT INTO payment_requests(user_id, kind, plan, amount, comment, receipt_url, status, created_at)
               VALUES (?,?,?,?,?,?, 'pending', ?)""",
            (user["id"], kind, plan, amount, payload.comment.strip(), payload.receipt_url.strip(), now),
        )
        row = db.query_one("SELECT * FROM payment_requests WHERE id=?", (req_id,))
        assert row is not None
        result = _payment_row_payload(row)
        ids = ensure_system_accounts()
        display = user.get("display_name") or user.get("username")
        label = {"topup": "Пополнение", "gift": "Подарок", "premium": "Волна Premium", "premium_plus": "Волна Premium+"}.get(kind, kind)
        admin_text = (
            f"Новая заявка №{req_id} от {display} (@{user['username']}): {label} на {amount} ₽. "
            f"Комментарий: {payload.comment.strip() or '—'}. Откройте «Настройки → Админка» для подтверждения."
        )
        await send_bot_message(ids["owner_id"], admin_text, service="payment_request_admin")
        await core.manager.send_to_user(
            ids["owner_id"],
            {"type": "payment_request", "request": result, "text": admin_text},
        )
        await send_bot_message(
            user["id"],
            f"Заявка №{req_id} на {amount} ₽ создана и ожидает подтверждения. "
            f"Обычно проверка занимает несколько минут; результат придёт в этот чат.",
            service="payment_pending",
        )
        return {"request": result, "payment": payment_info_payload()}

    @app.get("/api/payment/requests")
    async def list_payment_requests(
        status: str | None = Query(default=None),
        user: dict[str, Any] = Depends(core.current_user),
    ) -> dict[str, Any]:
        if is_owner(user):
            if status:
                rows = db.query("SELECT * FROM payment_requests WHERE status=? ORDER BY id DESC LIMIT 200", (status,))
            else:
                rows = db.query("SELECT * FROM payment_requests ORDER BY id DESC LIMIT 200")
            return {"requests": [_payment_row_payload(r, with_user=True) for r in rows], "owner": True}
        rows = db.query("SELECT * FROM payment_requests WHERE user_id=? ORDER BY id DESC LIMIT 100", (user["id"],))
        return {"requests": [_payment_row_payload(r) for r in rows], "owner": False}

    @app.post("/api/payment/requests/{req_id}/approve")
    async def approve_request(req_id: int, user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        require_owner(user)
        return await approve_payment_request(req_id, user["id"])

    @app.post("/api/payment/requests/{req_id}/reject")
    async def reject_request(
        req_id: int, payload: PaymentReviewIn | None = None, user: dict[str, Any] = Depends(core.current_user)
    ) -> dict[str, Any]:
        require_owner(user)
        row = db.query_one("SELECT * FROM payment_requests WHERE id=?", (req_id,))
        if not row:
            raise HTTPException(status_code=404, detail="Заявка не найдена")
        if row["status"] != "pending":
            raise HTTPException(status_code=409, detail="Заявка уже обработана")
        reason = (payload.reason if payload else "").strip()
        now = db.now_ms()
        db.execute(
            "UPDATE payment_requests SET status='rejected', reviewed_at=?, reviewed_by=? WHERE id=?",
            (now, user["id"], req_id),
        )
        await send_bot_message(
            int(row["user_id"]),
            f"Заявка №{req_id} отклонена." + (f" Причина: {reason}" if reason else " Проверьте сумму перевода и создайте новую заявку."),
            service="payment_rejected",
        )
        updated = db.query_one("SELECT * FROM payment_requests WHERE id=?", (req_id,))
        assert updated is not None
        return {"ok": True, "request": _payment_row_payload(updated)}

    # ---------- premium & preferences ----------
    @app.get("/api/premium/plans")
    async def premium_plans() -> dict[str, Any]:
        return {
            "plans": [
                {"id": "premium", "title": "Волна Premium", "price": PREMIUM_PRICES["premium"], "days": 30, "features": PREMIUM_FEATURES["premium"]},
                {"id": "premium_plus", "title": "Волна Premium+", "price": PREMIUM_PRICES["premium_plus"], "days": 30, "features": PREMIUM_FEATURES["premium_plus"]},
            ]
        }

    @app.get("/api/premium/status")
    async def premium_status(user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        return {
            "active": is_premium_active(user),
            "plan": user.get("premium_plan") if is_premium_active(user) else "",
            "until": int(user.get("premium_until") or 0) if is_premium_active(user) else 0,
            "emoji_status": user.get("emoji_status") or "",
            "reactions_limit": REACTIONS_PREMIUM if is_premium_active(user) else REACTIONS_FREE,
        }

    @app.get("/api/me/preferences")
    async def get_preferences(user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        row = db.query_one("SELECT * FROM user_preferences WHERE user_id=?", (user["id"],))
        return {
            "app_icon": (row or {}).get("app_icon") or "default",
            "theme": (row or {}).get("theme") or "default",
            "emoji_status": user.get("emoji_status") or "",
            "premium_active": is_premium_active(user),
            "icons": ICONS,
            "themes": THEMES,
        }

    @app.patch("/api/me/preferences")
    async def set_preferences(
        payload: PrefsIn, user: dict[str, Any] = Depends(core.current_user)
    ) -> dict[str, Any]:
        row = db.query_one("SELECT * FROM user_preferences WHERE user_id=?", (user["id"],))
        cur_icon = (row or {}).get("app_icon") or "default"
        cur_theme = (row or {}).get("theme") or "default"
        icon = cur_icon if payload.app_icon is None else payload.app_icon.strip().lower()
        theme = cur_theme if payload.theme is None else payload.theme.strip().lower()
        if icon not in ICONS:
            raise HTTPException(status_code=422, detail="Неизвестная иконка")
        if theme not in THEMES:
            raise HTTPException(status_code=422, detail="Неизвестная тема")
        premium = is_premium_active(user)
        if (icon != "default" or theme != "default") and not premium:
            raise HTTPException(status_code=402, detail="Нужна подписка «Волна Premium»")
        db.execute(
            """INSERT INTO user_preferences(user_id, app_icon, theme, updated_at) VALUES (?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET app_icon=excluded.app_icon, theme=excluded.theme, updated_at=excluded.updated_at""",
            (user["id"], icon, theme, db.now_ms()),
        )
        return {"app_icon": icon, "theme": theme, "premium_active": premium, "emoji_status": user.get("emoji_status") or ""}

    @app.get("/api/admin/status")
    async def admin_status(user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        require_owner(user)
        pending = db.query_one("SELECT COUNT(*) AS c FROM payment_requests WHERE status='pending'")["c"]
        return {
            "owner": True,
            "users": db.query_one("SELECT COUNT(*) AS c FROM users")["c"],
            "messages": db.query_one("SELECT COUNT(*) AS c FROM messages")["c"],
            "channels": db.query_one("SELECT COUNT(*) AS c FROM chats WHERE kind='channel'")["c"],
            "pending_requests": int(pending or 0),
            "imap_configured": is_imap_configured(),
            "payment": payment_info_payload(),
            "server_time": db.now_ms(),
        }

    # ---------- channels ----------
    @app.get("/api/channels")
    async def list_channels(user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        ensure_system_chats(user["id"])
        rows = db.query("SELECT * FROM chats WHERE kind='channel' ORDER BY CASE WHEN username=? THEN 0 ELSE 1 END, id DESC", (ANNOUNCEMENTS_USERNAME,))
        result = []
        for row in rows:
            member = db.query_one("SELECT 1 AS x FROM chat_members WHERE chat_id=? AND user_id=?", (row["id"], user["id"]))
            subs = db.query_one("SELECT COUNT(*) AS c FROM chat_members WHERE chat_id=?", (row["id"],))
            result.append({
                "id": row["id"],
                "chat_id": row["id"],
                "title": row["title"],
                "username": row.get("username") or "",
                "description": row.get("description") or "",
                "owner_id": row.get("owner_id"),
                "subscribers": int((subs or {}).get("c") or 0),
                "subscribed": bool(member),
                "announcements": row.get("username") == ANNOUNCEMENTS_USERNAME,
            })
        return {"channels": result}

    @app.post("/api/channels")
    async def create_channel(payload: ChannelCreateIn, user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        title = payload.title.strip()
        if not title:
            raise HTTPException(status_code=422, detail="Укажите название канала")
        if len(title) > 128:
            raise HTTPException(status_code=422, detail="Название канала — до 128 символов")
        desc = payload.description.strip()
        if len(desc) > 255:
            raise HTTPException(status_code=422, detail="Описание канала — до 255 символов")
        premium = is_premium_active(user)
        limit = 200 if (premium and user.get("premium_plan") == "premium_plus") else (50 if premium else 2)
        owned = db.query_one("SELECT COUNT(*) AS c FROM chats WHERE kind='channel' AND owner_id=?", (user["id"],))["c"]
        if int(owned) >= limit:
            raise HTTPException(status_code=403, detail=f"Лимит каналов на вашем тарифе — {limit}. Оформите Premium для увеличения лимита.")
        username = (payload.username or "").strip().lower()
        if username:
            if not USERNAME_RE.match(username):
                raise HTTPException(status_code=422, detail="Юзернейм канала: 5–32 символа, латиница, цифры и «_»")
            if username in core.RESERVED_USERNAMES or db.query_one("SELECT id FROM chats WHERE username=?", (username,)):
                raise HTTPException(status_code=409, detail="Юзернейм канала уже занят")
        else:
            for _ in range(20):
                username = f"ch_{user['id']}_{secrets.token_hex(3)}"
                if not db.query_one("SELECT id FROM chats WHERE username=?", (username,)):
                    break
        now = db.now_ms()
        chat_id = db.execute(
            """INSERT INTO chats(kind, title, username, description, owner_id, pinned, created_at, updated_at)
               VALUES ('channel', ?, ?, ?, ?, 0, ?, ?)""",
            (title, username, desc, user["id"], now, now),
        )
        db.execute("INSERT OR IGNORE INTO chat_members(chat_id, user_id, role, joined_at) VALUES (?,?, 'owner', ?)", (chat_id, user["id"], now))
        chat = core.serialize_chat(int(chat_id), user["id"])
        await send_bot_message(
            user["id"],
            f"Канал «{title}» создан! Ссылка-юзернейм: @{username}. Публикуйте посты в канале — подписчики увидят их сразу.",
            service="channel_created",
        )
        return {"chat": chat, "channel": chat.get("channel")}

    def _require_channel(chat_id: int) -> dict[str, Any]:
        row = db.query_one("SELECT * FROM chats WHERE id=?", (chat_id,))
        if not row or (row.get("kind") or "") != "channel":
            raise HTTPException(status_code=404, detail="Канал не найден")
        return row

    @app.post("/api/channels/{chat_id}/subscribe")
    async def subscribe_channel(chat_id: int, user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        _require_channel(chat_id)
        db.execute("INSERT OR IGNORE INTO chat_members(chat_id, user_id, role, joined_at) VALUES (?,?, 'member', ?)", (chat_id, user["id"], db.now_ms()))
        await core.manager.send_to_user(user["id"], {"type": "chat_updated", "chat_id": chat_id})
        return {"ok": True, "chat": core.serialize_chat(chat_id, user["id"])}

    @app.post("/api/channels/{chat_id}/unsubscribe")
    async def unsubscribe_channel(chat_id: int, user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        row = _require_channel(chat_id)
        if row.get("username") == ANNOUNCEMENTS_USERNAME:
            raise HTTPException(status_code=400, detail="От канала анонсов нельзя отписаться")
        if row.get("owner_id") == user["id"]:
            raise HTTPException(status_code=400, detail="Владелец не может отписаться от своего канала")
        db.execute("DELETE FROM chat_members WHERE chat_id=? AND user_id=?", (chat_id, user["id"]))
        await core.manager.send_to_user(user["id"], {"type": "chat_updated", "chat_id": chat_id})
        return {"ok": True}

    @app.post("/api/channels/{chat_id}/posts")
    async def create_channel_post(
        chat_id: int, payload: PostIn, user: dict[str, Any] = Depends(core.current_user)
    ) -> dict[str, Any]:
        _require_channel(chat_id)
        msg = core.MessageIn(
            text=payload.text, media_url=payload.media_url, media_type=payload.media_type,
            media_name=payload.media_name, type="media" if payload.media_url else "text",
        )
        return await core.send_message(chat_id, msg, user)

    @app.get("/api/channels/{chat_id}")
    async def channel_info(chat_id: int, user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        _require_channel(chat_id)
        return {"chat": core.serialize_chat(chat_id, user["id"])}

    # ---------- uploads & media ----------
    @app.post("/api/uploads")
    async def upload_media(
        file: UploadFile = File(...), user: dict[str, Any] = Depends(core.current_user)
    ) -> dict[str, Any]:
        base_mb = 50
        if is_premium_active(user):
            base_mb = 200 if user.get("premium_plan") == "premium_plus" else 100
        limit = base_mb * 1024 * 1024
        ext = _safe_ext(file.filename or "file", file.content_type or "")
        name = f"u{user['id']}_{int(time.time() * 1000)}_{secrets.token_hex(3)}.{ext}"
        path = os.path.join(_upload_root(), name)
        size = 0
        try:
            with open(path, "wb") as out:
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > limit:
                        out.close()
                        try:
                            os.remove(path)
                        except OSError:
                            pass
                        raise HTTPException(status_code=413, detail=f"Файл больше {base_mb} МБ — лимит вашего тарифа")
                    out.write(chunk)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Не удалось сохранить файл: {exc}")
        ct = (file.content_type or "").lower()
        if ct.startswith("image/"):
            kind = "image"
        elif ct.startswith("video/"):
            kind = "video"
        elif ct.startswith("audio/"):
            kind = "audio"
        else:
            kind = "file"
        return {
            "url": f"/uploads/{name}",
            "media_type": ct or "application/octet-stream",
            "kind": kind,
            "name": os.path.basename(file.filename or name),
            "size": size,
            "limit_mb": base_mb,
        }

    @app.get("/uploads/{filename}")
    async def serve_upload(filename: str) -> FileResponse:
        if not FILE_RE.match(filename) or ".." in filename:
            raise HTTPException(status_code=404, detail="Файл не найден")
        path = os.path.join(_upload_root(), filename)
        if not os.path.isfile(path):
            raise HTTPException(status_code=404, detail="Файл не найден")
        ext = filename.rsplit(".", 1)[-1].lower()
        media = {
            "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp",
            "gif": "image/gif", "mp4": "video/mp4", "webm": "video/webm", "mov": "video/quicktime",
            "mp3": "audio/mpeg", "m4a": "audio/mp4", "ogg": "audio/ogg", "aac": "audio/aac",
            "pdf": "application/pdf", "txt": "text/plain; charset=utf-8",
            "zip": "application/zip",
        }.get(ext, "application/octet-stream")
        return FileResponse(path, media_type=media, filename=None, headers={"Cache-Control": "public, max-age=86400"})

    # ---------- message edit / delete / reactions / forward ----------
    def _get_visible_message(message_id: int, user_id: int) -> tuple[dict[str, Any], dict[str, Any]]:
        row = db.query_one("SELECT * FROM messages WHERE id=?", (message_id,))
        if not row:
            raise HTTPException(status_code=404, detail="Сообщение не найдено")
        member = core.require_member(int(row["chat_id"]), user_id)
        return row, member

    @app.patch("/api/messages/{message_id}")
    async def edit_message(
        message_id: int, payload: EditMessageIn, user: dict[str, Any] = Depends(core.current_user)
    ) -> dict[str, Any]:
        row, _ = _get_visible_message(message_id, user["id"])
        if int(row["sender_id"]) != int(user["id"]):
            raise HTTPException(status_code=403, detail="Редактировать можно только свои сообщения")
        if row.get("deleted_for_all"):
            raise HTTPException(status_code=400, detail="Сообщение удалено")
        text = payload.text.strip()
        is_media = (row.get("type") or "text") in ("media", "voice", "sticker")
        limit = core.MAX_CAPTION_LEN if is_media else core.MAX_TEXT_LEN
        if not text:
            raise HTTPException(status_code=422, detail="Пустое сообщение")
        if len(text) > limit:
            raise HTTPException(status_code=422, detail=f"Текст не длиннее {limit} символов")
        db.execute("UPDATE messages SET text=?, edited_at=? WHERE id=?", (text, db.now_ms(), message_id))
        fresh = db.query_one("SELECT * FROM messages WHERE id=?", (message_id,))
        assert fresh is not None
        payload_out = core.serialize_message(fresh)
        await core.manager.broadcast(core.chat_member_ids(int(fresh["chat_id"])), {"type": "message_updated", "message": payload_out})
        return {"message": payload_out}

    @app.delete("/api/messages/{message_id}")
    async def delete_message(
        message_id: int,
        for_everyone: bool = Query(default=False),
        user: dict[str, Any] = Depends(core.current_user),
    ) -> dict[str, Any]:
        row, _ = _get_visible_message(message_id, user["id"])
        chat_id = int(row["chat_id"])
        if for_everyone:
            if int(row["sender_id"]) != int(user["id"]):
                raise HTTPException(status_code=403, detail="Удалить у всех можно только свои сообщения")
            db.execute(
                """UPDATE messages SET deleted_for_all=1, text='', gift_id=NULL, media_url='', media_type='',
                   media_name='', media_size=0, duration_ms=0, sticker_id=NULL WHERE id=?""",
                (message_id,),
            )
            db.execute("DELETE FROM message_reactions WHERE message_id=?", (message_id,))
            fresh = db.query_one("SELECT * FROM messages WHERE id=?", (message_id,))
            assert fresh is not None
            await core.manager.broadcast(
                core.chat_member_ids(chat_id),
                {"type": "message_deleted", "message": core.serialize_message(fresh), "chat_id": chat_id, "for_everyone": True},
            )
            return {"ok": True, "for_everyone": True}
        db.execute("INSERT OR IGNORE INTO message_hidden(message_id, user_id) VALUES (?,?)", (message_id, user["id"]))
        await core.manager.send_to_user(
            user["id"],
            {"type": "message_deleted", "chat_id": chat_id, "message_id": message_id, "for_everyone": False},
        )
        return {"ok": True, "for_everyone": False}

    @app.post("/api/messages/{message_id}/reactions")
    async def add_reaction(
        message_id: int, payload: ReactionIn, user: dict[str, Any] = Depends(core.current_user)
    ) -> dict[str, Any]:
        row, _ = _get_visible_message(message_id, user["id"])
        if row.get("deleted_for_all"):
            raise HTTPException(status_code=400, detail="Сообщение удалено")
        emoji = payload.emoji.strip()
        if emoji not in ALLOWED_REACTIONS:
            raise HTTPException(status_code=422, detail="Эта реакция недоступна")
        mine = db.query("SELECT emoji FROM message_reactions WHERE message_id=? AND user_id=?", (message_id, user["id"]))
        mine_emojis = [m["emoji"] for m in mine]
        limit = REACTIONS_PREMIUM if is_premium_active(user) else REACTIONS_FREE
        if emoji not in mine_emojis and len(mine_emojis) >= limit:
            hint = "Оформите «Волна Premium», чтобы ставить до 3 реакций" if limit == REACTIONS_FREE else "Максимум 3 реакции на сообщение"
            raise HTTPException(status_code=403, detail=hint)
        db.execute(
            "INSERT OR IGNORE INTO message_reactions(message_id, user_id, emoji, created_at) VALUES (?,?,?,?)",
            (message_id, user["id"], emoji, db.now_ms()),
        )
        fresh = db.query_one("SELECT * FROM messages WHERE id=?", (message_id,))
        assert fresh is not None
        out = core.serialize_message(fresh)
        await core.manager.broadcast(core.chat_member_ids(int(fresh["chat_id"])), {"type": "reaction_updated", "message": out})
        return {"message": out, "limit": limit}

    @app.delete("/api/messages/{message_id}/reactions")
    async def remove_reaction(
        message_id: int,
        emoji: str = Query(...),
        user: dict[str, Any] = Depends(core.current_user)
    ) -> dict[str, Any]:
        row, _ = _get_visible_message(message_id, user["id"])
        db.execute("DELETE FROM message_reactions WHERE message_id=? AND user_id=? AND emoji=?", (message_id, user["id"], emoji.strip()))
        fresh = db.query_one("SELECT * FROM messages WHERE id=?", (message_id,))
        assert fresh is not None
        out = core.serialize_message(fresh)
        await core.manager.broadcast(core.chat_member_ids(int(fresh["chat_id"])), {"type": "reaction_updated", "message": out})
        return {"message": out}

    @app.post("/api/messages/{message_id}/forward")
    async def forward_message(
        message_id: int, payload: ForwardIn, user: dict[str, Any] = Depends(core.current_user)
    ) -> dict[str, Any]:
        row, _ = _get_visible_message(message_id, user["id"])
        if row.get("deleted_for_all"):
            raise HTTPException(status_code=400, detail="Сообщение удалено")
        core.require_member(payload.chat_id, user["id"])
        sender = core.get_user(int(row["sender_id"]))
        fwd_name = (sender or {}).get("display_name") or "Пользователь"
        new_row = core.create_message(
            payload.chat_id, user["id"],
            mtype=row.get("type") or "text",
            text=row.get("text") or "",
            forwarded_from=fwd_name,
            media_url=row.get("media_url") or "",
            media_type=row.get("media_type") or "",
            media_name=row.get("media_name") or "",
            media_size=int(row.get("media_size") or 0),
            duration_ms=int(row.get("duration_ms") or 0),
            sticker_id=row.get("sticker_id"),
        )
        await core.push_message(new_row)
        fresh = db.query_one("SELECT * FROM messages WHERE id=?", (new_row["id"],))
        return {"message": core.serialize_message(fresh or new_row)}

    # ---------- stickers ----------
    def _pack_payload(pack: dict[str, Any], viewer_id: int) -> dict[str, Any]:
        stickers = db.query("SELECT id, url, created_at FROM stickers WHERE pack_id=? ORDER BY id", (pack["id"],))
        installed = db.query_one("SELECT 1 AS x FROM user_sticker_packs WHERE user_id=? AND pack_id=?", (viewer_id, pack["id"]))
        return {
            "id": pack["id"],
            "owner_id": pack["owner_id"],
            "name": pack["name"],
            "description": pack["description"],
            "published": bool(pack["published"]),
            "stickers": stickers,
            "installed": bool(installed),
            "owned": pack["owner_id"] == viewer_id,
            "created_at": pack["created_at"],
        }

    @app.get("/api/stickers/packs")
    async def list_sticker_packs(user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        rows = db.query("SELECT * FROM sticker_packs WHERE published=1 OR owner_id=? ORDER BY id DESC", (user["id"],))
        return {"packs": [_pack_payload(r, user["id"]) for r in rows]}

    @app.get("/api/stickers/installed")
    async def installed_sticker_packs(user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        rows = db.query(
            """SELECT p.* FROM sticker_packs p JOIN user_sticker_packs u ON u.pack_id=p.id
               WHERE u.user_id=? ORDER BY p.id DESC""",
            (user["id"],),
        )
        return {"packs": [_pack_payload(r, user["id"]) for r in rows]}

    @app.post("/api/stickers/packs")
    async def create_sticker_pack(payload: PackIn, user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        name = payload.name.strip()
        if not name:
            raise HTTPException(status_code=422, detail="Укажите название стикерпака")
        if len(name) > core.MAX_STICKER_PACK_NAME:
            raise HTTPException(status_code=422, detail=f"Название — до {core.MAX_STICKER_PACK_NAME} символов")
        if name in core.RESERVED_STICKER_NAMES or name.lower() in {x.lower() for x in core.RESERVED_STICKER_NAMES}:
            raise HTTPException(status_code=409, detail="Это название зарезервировано")
        if db.query_one("SELECT id FROM sticker_packs WHERE owner_id=? AND lower(name)=lower(?)", (user["id"], name)):
            raise HTTPException(status_code=409, detail="У вас уже есть такой стикерпак")
        desc = payload.description.strip()[:120]
        pack_id = db.execute(
            "INSERT INTO sticker_packs(owner_id, name, description, created_at) VALUES (?,?,?,?)",
            (user["id"], name, desc, db.now_ms()),
        )
        row = db.query_one("SELECT * FROM sticker_packs WHERE id=?", (pack_id,))
        assert row is not None
        return {"pack": _pack_payload(row, user["id"])}

    def _require_pack(pack_id: int, user_id: int) -> dict[str, Any]:
        row = db.query_one("SELECT * FROM sticker_packs WHERE id=?", (pack_id,))
        if not row:
            raise HTTPException(status_code=404, detail="Стикерпак не найден")
        if int(row["owner_id"]) != int(user_id):
            raise HTTPException(status_code=403, detail="Изменять стикерпак может только владелец")
        return row

    @app.post("/api/stickers/packs/{pack_id}/stickers")
    async def upload_sticker(
        pack_id: int, file: UploadFile = File(...), user: dict[str, Any] = Depends(core.current_user)
    ) -> dict[str, Any]:
        _require_pack(pack_id, user["id"])
        data = await file.read(512 * 1024 + 1)
        if len(data) > 512 * 1024:
            raise HTTPException(status_code=413, detail="Стикер больше 512 КБ")
        ext = core.detect_image_ext(data)
        if ext not in ("png", "webp"):
            raise HTTPException(status_code=400, detail="Стикер должен быть PNG или WebP (до 512 КБ)")
        count = db.query_one("SELECT COUNT(*) AS c FROM stickers WHERE pack_id=?", (pack_id,))["c"]
        if int(count) >= 50:
            raise HTTPException(status_code=400, detail="В стикерпаке уже максимум 50 стикеров")
        name = f"p{pack_id}_{int(time.time() * 1000)}_{secrets.token_hex(3)}.{ext}"
        with open(os.path.join(_sticker_root(), name), "wb") as fh:
            fh.write(data)
        sticker_id = db.execute(
            "INSERT INTO stickers(pack_id, url, created_at) VALUES (?,?,?)",
            (pack_id, f"/stickers/{name}", db.now_ms()),
        )
        row = db.query_one("SELECT id, url, created_at FROM stickers WHERE id=?", (sticker_id,))
        return {"sticker": row}

    @app.post("/api/stickers/packs/{pack_id}/publish")
    async def publish_sticker_pack(pack_id: int, user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        _require_pack(pack_id, user["id"])
        count = db.query_one("SELECT COUNT(*) AS c FROM stickers WHERE pack_id=?", (pack_id,))["c"]
        if int(count) == 0:
            raise HTTPException(status_code=400, detail="Добавьте хотя бы один стикер перед публикацией")
        db.execute("UPDATE sticker_packs SET published=1 WHERE id=?", (pack_id,))
        row = db.query_one("SELECT * FROM sticker_packs WHERE id=?", (pack_id,))
        assert row is not None
        return {"ok": True, "pack": _pack_payload(row, user["id"])}

    @app.post("/api/stickers/packs/{pack_id}/install")
    async def install_sticker_pack(pack_id: int, user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        row = db.query_one("SELECT * FROM sticker_packs WHERE id=?", (pack_id,))
        if not row:
            raise HTTPException(status_code=404, detail="Стикерпак не найден")
        if not row["published"] and int(row["owner_id"]) != int(user["id"]):
            raise HTTPException(status_code=403, detail="Стикерпак ещё не опубликован")
        db.execute(
            "INSERT OR REPLACE INTO user_sticker_packs(user_id, pack_id, installed_at) VALUES (?,?,?)",
            (user["id"], pack_id, db.now_ms()),
        )
        return {"ok": True, "pack": _pack_payload(row, user["id"])}

    @app.delete("/api/stickers/packs/{pack_id}/install")
    async def uninstall_sticker_pack(pack_id: int, user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        db.execute("DELETE FROM user_sticker_packs WHERE user_id=? AND pack_id=?", (user["id"], pack_id))
        return {"ok": True}

    @app.get("/stickers/{filename}")
    async def serve_sticker(filename: str) -> FileResponse:
        if not FILE_RE.match(filename) or ".." in filename:
            raise HTTPException(status_code=404, detail="Файл не найден")
        path = os.path.join(_sticker_root(), filename)
        if not os.path.isfile(path):
            raise HTTPException(status_code=404, detail="Файл не найден")
        ext = filename.rsplit(".", 1)[-1].lower()
        media = {"png": "image/png", "webp": "image/webp"}.get(ext, "application/octet-stream")
        return FileResponse(path, media_type=media, headers={"Cache-Control": "public, max-age=86400"})

    # ---------- gifts progress & pawnshop ----------
    @app.get("/api/gifts/progress")
    async def gifts_progress(user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        rows = db.query("SELECT * FROM gift_progress WHERE user_id=?", (user["id"],))
        by_gift = {r["gift_id"]: r for r in rows}
        inv_rows = db.query(
            "SELECT gift_id, COUNT(*) AS c FROM inventory WHERE user_id=? AND used_at IS NULL GROUP BY gift_id",
            (user["id"],),
        )
        inv = {r["gift_id"]: int(r["c"]) for r in inv_rows}
        result = []
        for g in core.GIFTS:
            p = by_gift.get(g["id"]) or {}
            xp = int(p.get("xp") or 0)
            level = _gift_level(xp)
            sell_price = _sell_price(g["id"], level)
            result.append({
                "gift_id": g["id"],
                "name": g["name"],
                "xp": xp,
                "level": level,
                "next_level_xp": min(5, level + 1) * 50 if level < 5 else None,
                "sent": int(p.get("sent") or 0),
                "received": int(p.get("received") or 0),
                "count": inv.get(g["id"], 0),
                "sell_price": sell_price,
            })
        return {"progress": result}

    @app.post("/api/gifts/sell")
    async def sell_gift(payload: SellGiftIn, user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        gift_id = payload.gift_id.strip()
        gift = core.GIFT_BY_ID.get(gift_id)
        if not gift:
            raise HTTPException(status_code=404, detail="Подарок не найден")
        inv = db.query_one(
            "SELECT id FROM inventory WHERE user_id=? AND gift_id=? AND used_at IS NULL ORDER BY id LIMIT 1",
            (user["id"], gift_id),
        )
        if not inv:
            raise HTTPException(status_code=400, detail="У вас нет этого подарка в инвентаре")
        prog = db.query_one("SELECT xp FROM gift_progress WHERE user_id=? AND gift_id=?", (user["id"], gift_id))
        level = _gift_level(int((prog or {}).get("xp") or 0))
        price = _sell_price(gift_id, level)
        now = db.now_ms()
        with db.transaction() as conn:
            cur = conn.execute("UPDATE inventory SET used_at=? WHERE id=? AND used_at IS NULL", (now, inv["id"]))
            if cur.rowcount == 0:
                raise HTTPException(status_code=409, detail="Подарок уже использован")
            conn.execute("UPDATE users SET balance = balance + ? WHERE id=?", (price, user["id"]))
            conn.execute(
                "INSERT INTO wallet_transactions(user_id, amount, kind, note, created_at) VALUES (?,?,?,?,?)",
                (user["id"], price, "gift_sell", f"Ломбард: продажа подарка «{gift['name']}» (уровень {level})", now),
            )
        wallet = core.wallet_payload(user["id"])
        await core.manager.send_to_user(user["id"], {"type": "wallet", "wallet": wallet, "credited": price, "reason": "gift_sell"})
        return {
            "ok": True,
            "gift_id": gift_id,
            "gift_name": gift["name"],
            "level": level,
            "price": price,
            "wallet": wallet,
            "message": f"Подарок «{gift['name']}» продан за {price} рубликов",
        }

    # ---------- owner admin summary ----------
    @app.get("/api/admin/owner/status")
    async def owner_status(user: dict[str, Any] = Depends(core.current_user)) -> dict[str, Any]:
        require_owner(user)
        return await admin_status(user)

    # ---------- monkeypatched helpers for levels ----------
    async def _patch_loop():
        await _install_monkeypatches()

    try:
        import asyncio as _asyncio
        loop = _asyncio.get_event_loop()
        if loop.is_running():
            loop.create_task(_patch_loop())
        else:
            pass
    except Exception:
        pass


def _sell_price(gift_id: str, level: int) -> int:
    core = _core()
    gift = core.GIFT_BY_ID.get(gift_id)
    if not gift:
        return 0
    return max(1, int(round(gift["price"] * (0.55 + 0.05 * max(0, level - 1)))))


# --------------------------------------------------------------------------- #
# WebSocket: звонки (WebRTC-сигналинг)
# --------------------------------------------------------------------------- #
async def handle_ws(ws: WebSocket, user_id: int, data: dict[str, Any]) -> bool:
    core = _core()
    mtype = data.get("type") or ""
    if mtype in ("call_offer", "call_answer", "call_ice", "call_end", "call_decline"):
        target = data.get("to_user_id")
        if not isinstance(target, int) or target == user_id:
            await ws.send_json({"type": "error", "message": "Некорректный вызываемый пользователь"})
            return True
        target_user = core.get_user(target)
        if not target_user:
            await ws.send_json({"type": "error", "message": "Пользователь не найден"})
            return True
        call_id = str(data.get("call_id") or secrets.token_hex(6))
        sender = core.get_user(user_id)
        out = {
            "type": mtype,
            "call_id": call_id,
            "from_user_id": user_id,
            "from": core.public_user(sender) if sender else None,
            "to_user_id": target,
            "video": bool(data.get("video", False)),
            "sdp": data.get("sdp"),
            "candidate": data.get("candidate"),
            "accept": bool(data.get("accept", False)),
            "reason": data.get("reason") or "",
        }
        if mtype in ("call_answer", "call_ice"):
            out["from"] = core.public_user(sender) if sender else None
        created_row = None
        if mtype in ("call_end", "call_decline"):
            status = data.get("status") or ("declined" if mtype == "call_decline" else "ended")
            duration = int(data.get("duration_ms") or 0)
            video = bool(data.get("video", False))
            chat_id = data.get("chat_id")
            if not isinstance(chat_id, int):
                existing = db.query_one(
                    """SELECT c.id FROM chats c JOIN chat_members a ON a.chat_id=c.id AND a.user_id=?
                       JOIN chat_members b ON b.chat_id=c.id AND b.user_id=?
                       WHERE c.kind='dm' LIMIT 1""",
                    (user_id, target),
                )
                if existing:
                    chat_id = int(existing["id"])
            if isinstance(chat_id, int):
                try:
                    core.require_member(chat_id, user_id)
                    status_ru = {"ended": "Звонок завершён", "declined": "Звонок отклонён", "missed": "Пропущенный звонок"}.get(status, status)
                    created_row = core.create_message(
                        chat_id, user_id, mtype="call", text=status_ru,
                        call_status=status, call_duration=duration, call_video=video,
                    )
                    out["message"] = core.serialize_message(created_row)
                except HTTPException:
                    pass
        delivered = await core.manager.send_to_user(target, out)
        if created_row is not None:
            await core.push_message(created_row)
        await ws.send_json({"type": "call_ack", "call_id": call_id, "delivered": delivered, "to_user_id": target})
        return True
    if mtype == "call_ping":
        await ws.send_json({"type": "call_pong", "call_id": data.get("call_id")})
        return True
    return False
