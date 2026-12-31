#!/usr/bin/env python3
"""Проверки «Волны 2.0»: email-коды, лимиты, owner/бот/каналы, платежи и подписки,
сообщения (реакции/правка/удаление/reply/forward), вложения, стикеры, уровни/ломбард, звонки."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import sqlite3
import subprocess
import threading
import sys
import tempfile
import time

import httpx

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHECKS: list[str] = []
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAFgwJ/lvB4WQAAAABJRU5ErkJggg==")


class FakeSMTP(threading.Thread):
    """Минимальный SMTP-сервер для проверки реальной отправки писем без внешней сети."""
    def __init__(self, host: str = "127.0.0.1") -> None:
        super().__init__(daemon=True)
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, 0))
        self.sock.listen(5)
        self.host, self.port = self.sock.getsockname()
        self.messages: list[bytes] = []
        self._stopped = False

    def run(self) -> None:
        self.sock.settimeout(0.5)
        while not self._stopped:
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self._handle(conn)
            except Exception:
                pass
            finally:
                try: conn.close()
                except Exception: pass

    def _handle(self, conn: socket.socket) -> None:
        f = conn.makefile("rwb", buffering=0)
        conn.sendall(b"220 localhost fake SMTP\r\n")
        while True:
            line = f.readline()
            if not line:
                break
            cmd = line.decode("utf-8", "replace").strip()
            up = cmd.upper()
            if up.startswith("EHLO") or up.startswith("HELO"):
                conn.sendall(b"250-localhost\r\n250 OK\r\n")
            elif up.startswith("MAIL FROM") or up.startswith("RCPT TO") or up.startswith("RSET"):
                conn.sendall(b"250 OK\r\n")
            elif up.startswith("DATA"):
                conn.sendall(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                data = b""
                while True:
                    dl = f.readline()
                    if not dl or dl in (b".\r\n", b".\n"):
                        break
                    data += dl
                self.messages.append(data)
                conn.sendall(b"250 OK queued\r\n")
            elif up.startswith("QUIT"):
                conn.sendall(b"221 Bye\r\n")
                break
            else:
                conn.sendall(b"250 OK\r\n")

    def stop(self) -> None:
        self._stopped = True
        try: self.sock.close()
        except Exception: pass


def read_code(db_path: str, email: str, purpose: str) -> str:
    con = sqlite3.connect(db_path, timeout=10)
    try:
        row = con.execute("SELECT code FROM email_codes WHERE email=? AND purpose=?", (email, purpose)).fetchone()
        return row[0] if row else ""
    finally:
        con.close()


def check(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(f"CHECK FAILED: {label}")
    CHECKS.append(label)
    print(f"  [OK] {label}", flush=True)


def free_port() -> int:
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


async def scenario(base: str, db_path: str, smtp_port: int) -> None:
    ws_base = "ws://" + base[len("http://"):]
    async with httpx.AsyncClient(base_url=base, timeout=30.0) as c:
        sfx = str(int(time.time() * 1000))[-7:]

        # 1. Email-регистрация и вход по коду (реальная отправка через SMTP)
        email = f"alice{sfx}@example.com"
        uname = f"alicev2{sfx}"
        r = await c.post("/api/auth/email/request-code", json={"email": email, "username": uname, "display_name": "Алиса Вторая", "password": "pass1234"})
        check(r.status_code == 503 and "Почта не настроена" in r.json().get("detail", ""), "email: без настроек почты -> 503 без dev_code")
        check("dev_code" not in r.text, "email: dev_code отсутствует в ответе")
        r = await c.post("/api/auth/login", json={"username": "owner", "password": "owner123456"})
        check(r.status_code == 200, "owner входит для настройки почты")
        ho = {"Authorization": f"Bearer {r.json()['token']}"}
        r = await c.get("/api/admin/settings/email", headers=ho)
        check(r.status_code == 200 and r.json()["configured"] is False, "GET настроек почты owner: не настроено")
        r = await c.put("/api/admin/settings/email", headers=ho, json={
            "smtp_host": "127.0.0.1", "smtp_port": smtp_port, "smtp_user": "",
            "smtp_from": "noreply@volna.test", "smtp_tls": False,
        })
        check(r.status_code == 200 and r.json()["configured"] is True and r.json()["source"] == "db", "PUT настроек почты owner: SMTP сохранён в БД")
        r = await c.post("/api/admin/settings/email/test", headers=ho, json={"to": "owner@example.com"})
        check(r.status_code == 200 and r.json().get("ok") is True, "POST тестового письма -> 200")
        r = await c.post("/api/auth/email/request-code", json={"email": email, "username": uname, "display_name": "Алиса Вторая", "password": "pass1234"})
        check(r.status_code == 200 and r.json().get("ok") is True and "dev_code" not in r.json(), "email: запрос кода регистрации -> 200 (письмо отправлено, без dev_code)")
        code = read_code(db_path, email, "register")
        check(len(code) == 6 and code.isdigit(), "email: в БД сохранён 6-значный код")
        r2 = await c.post("/api/auth/email/request-code", json={"email": email, "username": uname, "display_name": "Алиса Вторая", "password": "pass1234"})
        check(r2.status_code == 429, "email: повторный запрос раньше 60 с -> 429")
        r = await c.post("/api/auth/email/verify-code", json={"email": email, "code": "000000", "purpose": "register"})
        check(r.status_code == 400, "email: неверный код -> 400")
        r = await c.post("/api/auth/email/verify-code", json={"email": email, "code": code, "purpose": "register"})
        check(r.status_code == 200 and r.json()["user"]["email"] == email and r.json()["user"]["email_verified"] is True, "email: код подтверждает регистрацию и почту")
        alice = r.json(); ha = {"Authorization": f"Bearer {alice['token']}"}
        r = await c.post("/api/auth/email/verify-code", json={"email": email, "code": code, "purpose": "register"})
        check(r.status_code == 400, "email: код одноразовый")
        r = await c.post("/api/auth/email/login-code/request", json={"email": email})
        check(r.status_code == 200 and r.json().get("ok") and "dev_code" not in r.json(), "email: запрос кода входа (без dev_code)")
        login_code = read_code(db_path, email, "login")
        r = await c.post("/api/auth/email/verify-code", json={"email": email, "code": login_code, "purpose": "login"})
        check(r.status_code == 200 and r.json()["token"], "email: вход по коду -> токен")
        r = await c.post("/api/auth/email/request-code", json={"email": "bad", "username": uname, "display_name": "X", "password": "pass1234"})
        check(r.status_code == 422, "email: некорректный email -> 422")

        # 2. Зарезервированные имена и логин 5–32
        for reserved in ("volna", "owner", "volna_news"):
            r = await c.post("/api/auth/register", json={"username": reserved, "password": "pass1234", "display_name": "Занято"})
            check(r.status_code == 409, f"username «{reserved}» зарезервирован (409)")
        r = await c.post("/api/auth/register", json={"username": "abc", "password": "pass1234", "display_name": "Коротко"})
        check(r.status_code == 422, "username короче 5 -> 422")
        bob_u = f"bobv2{sfx}"
        r = await c.post("/api/auth/register", json={"username": bob_u, "password": "pass1234", "display_name": "Борис Второй"})
        check(r.status_code == 200, "регистрация Бориса по паролю")
        bob = r.json(); hb = {"Authorization": f"Bearer {bob['token']}"}
        r = await c.post("/api/auth/register", json={"username": bob_u, "password": "pass1234", "display_name": "Дубль"})
        check(r.status_code == 409 and "занят" in r.json()["detail"], "дубль username -> 409 «Этот юзернейм занят»")
        r = await c.patch("/api/me", headers=ha, json={"bio": "x" * 71})
        check(r.status_code == 422, "био > 70 -> 422")
        r = await c.patch("/api/me", headers=ha, json={"display_name": "x" * 65})
        check(r.status_code == 422, "имя > 64 -> 422")

        # 3. Системные аккаунты, бот, канал анонсов, избранные
        r = await c.get("/api/channels", headers=ha)
        chans = r.json()["channels"]
        ann = next((x for x in chans if x["username"] == "volna_news"), None)
        check(ann is not None and ann["announcements"] and ann["subscribed"], "канал анонсов volna_news существует и подписан")
        r = await c.get("/api/chats", headers=ha)
        chats = r.json()["chats"]
        check(any(x["kind"] == "saved" and x["pinned"] and x["title"] == "Избранные" for x in chats), "Избранные — закреплённый чат в списке")
        bot_chat = next((x for x in chats if x["kind"] == "bot" and x["peer"] and x["peer"]["username"] == "volna"), None)
        check(bot_chat is not None and bot_chat["peer"]["is_bot"] and bot_chat["peer"]["verified"], "бот «Волна» — верифицированный, с чатом")
        check(any(x.get("username") == "volna_news" and x["pinned"] for x in chats), "канал анонсов закреплён в чатах")
        r = await c.get(f"/api/chats/{bot_chat['id']}/messages", headers=ha)
        check(any(m["type"] == "service" and "Добро пожаловать" in m["text"] for m in r.json()["messages"]), "бот прислал приветственное сообщение")

        # 4. Профиль: смена username, ошибки, эмодзи-статус только Premium
        new_uname = f"alice_new{sfx}"
        r = await c.patch("/api/me", headers=ha, json={"username": new_uname, "bio": "Люблю «Волну» и котиков"})
        check(r.status_code == 200 and r.json()["user"]["username"] == new_uname, "смена username и био (≤70) работает")
        r = await c.patch("/api/me", headers=ha, json={"username": bob_u})
        check(r.status_code == 409, "смена username на занятый -> 409")
        r = await c.patch("/api/me", headers=ha, json={"username": "bad name"})
        check(r.status_code == 422, "некорректный username -> 422")
        r = await c.patch("/api/me", headers=ha, json={"emoji_status": "😎"})
        check(r.status_code == 402, "эмодзи-статус без Premium -> 402")
        r = await c.patch("/api/me/preferences", headers=ha, json={"theme": "ocean"})
        check(r.status_code == 402, "кастомная тема без Premium -> 402")

        # 5. Платёжная информация (карта, без FunPay)
        r = await c.get("/api/payment/info", headers=ha)
        pinfo = r.json()
        check(pinfo["card_number"] == "2200701235407175" and pinfo["amounts"] == [25, 50, 100, 200, 300, 500, 1000], "PAYMENT_CARD и номиналы 25–1000 отдаются сервером")
        check("funpay" not in json.dumps(pinfo, ensure_ascii=False).lower(), "в платёжной информации нет FunPay")

        # 6. Заявка на пополнение, owner, approve/reject, код и бот
        r = await c.post("/api/payment/requests", headers=hb, json={"kind": "topup", "amount": 100, "comment": "Тест пополнения"})
        check(r.status_code == 200 and r.json()["request"]["status"] == "pending", "заявка на пополнение создана (pending)")
        req_id = r.json()["request"]["id"]
        r = await c.post("/api/auth/login", json={"username": "owner", "password": "owner123456"})
        check(r.status_code == 200, "owner входит (OWNER_PASSWORD по умолчанию)")
        owner = r.json(); ho = {"Authorization": f"Bearer {owner['token']}"}
        r = await c.get("/api/admin/status", headers=hb)
        check(r.status_code == 403, "админ-статус не для owner -> 403")
        r = await c.get("/api/admin/status", headers=ho)
        check(r.status_code == 200 and r.json()["pending_requests"] >= 1, "owner видит админ-статус и заявки")
        r = await c.post(f"/api/payment/requests/{req_id}/approve", headers=hb)
        check(r.status_code == 403, "подтвердить заявку может только owner")
        r = await c.get("/api/payment/requests", headers=ho)
        check(any(x["id"] == req_id and x.get("user") for x in r.json()["requests"]), "owner видит заявки с данными пользователя")
        r = await c.post(f"/api/payment/requests/{req_id}/approve", headers=ho)
        check(r.status_code == 200 and r.json()["code"].startswith("VOLNA-"), "owner подтверждает заявку, выдаётся код VOLNA-…")
        code = r.json()["code"]
        r = await c.post("/api/wallet/redeem", headers=hb, json={"code": code})
        check(r.status_code == 200 and r.json()["coins"] == 100, "выданный код активируется на 100 рубликов")
        r = await c.post("/api/payment/requests", headers=hb, json={"kind": "topup", "amount": 50})
        req2 = r.json()["request"]["id"]
        r = await c.post(f"/api/payment/requests/{req2}/reject", headers=ho, json={"reason": "Не поступило"})
        check(r.status_code == 200 and r.json()["request"]["status"] == "rejected", "owner отклоняет заявку")
        bob_chats = (await c.get("/api/chats", headers=hb)).json()["chats"]
        bob_bot_chat = next(x for x in bob_chats if x["kind"] == "bot")
        r = await c.get(f"/api/chats/{bob_bot_chat['id']}/messages", headers=hb)
        texts = " | ".join(m["text"] for m in r.json()["messages"])
        check("Заявка" in texts and "код" in texts.lower() and "отклонена" in texts, "бот пишет пользователю о заявке, коде и отклонении")
        r = await c.post("/api/payment/requests", headers=hb, json={"kind": "topup", "amount": 10})
        check(r.status_code == 422, "сумма меньше 25 -> 422")

        # 7. Premium: заявка, подтверждение, лимиты, реакции, темы/иконки
        r = await c.get("/api/premium/plans", headers=ha)
        plans = {p["id"]: p for p in r.json()["plans"]}
        check(plans["premium"]["price"] == 199 and plans["premium_plus"]["price"] == 399, "тарифы Premium 199 ₽ и Premium+ 399 ₽")
        r = await c.post("/api/premium/request", headers=ha, json={"plan": "premium"}) if False else await c.post("/api/payment/requests", headers=ha, json={"kind": "premium", "plan": "premium"})
        check(r.status_code == 200 and r.json()["request"]["amount"] == 199, "заявка Premium на 199 ₽")
        pid = r.json()["request"]["id"]
        r = await c.post(f"/api/payment/requests/{pid}/approve", headers=ho)
        check(r.status_code == 200, "owner подтверждает Premium")
        r = await c.get("/api/me", headers=ha)
        check(r.json()["user"]["premium_active"] and r.json()["user"]["premium_plan"] == "premium", "Premium активирован в профиле")
        r = await c.patch("/api/me", headers=ha, json={"emoji_status": "😎"})
        check(r.status_code == 200 and r.json()["user"]["emoji_status"] == "😎", "эмодзи-статус доступен с Premium")
        r = await c.patch("/api/me/preferences", headers=ha, json={"theme": "ocean", "app_icon": "dark"})
        check(r.status_code == 200 and r.json()["theme"] == "ocean", "кастомная тема и иконка доступны с Premium")
        r = await c.patch("/api/me/preferences", headers=ha, json={"theme": "nope"})
        check(r.status_code == 422, "неизвестная тема -> 422")
        r = await c.get("/api/me/preferences", headers=ha)
        check(r.json()["theme"] == "ocean" and r.json()["app_icon"] == "dark", "настройки темы/иконки сохраняются")
        r = await c.post("/api/payment/requests", headers=ha, json={"kind": "premium_plus", "plan": "premium_plus"})
        pidp = r.json()["request"]["id"]
        await c.post(f"/api/payment/requests/{pidp}/approve", headers=ho)
        r = await c.get("/api/premium/status", headers=ha)
        check(r.json()["active"] and r.json()["plan"] == "premium_plus" and r.json()["reactions_limit"] == 3, "Premium+ активен, лимит реакций 3")

        # 8. Личные сообщения: reply, правка, реакции, лимиты, удаление, пересылка, вложение
        r = await c.post("/api/chats", headers=ha, json={"username": bob_u})
        chat_id = r.json()["chat"]["id"]
        r = await c.post(f"/api/chats/{chat_id}/messages", headers=ha, json={"text": "x" * 4097})
        check(r.status_code == 422, "сообщение > 4096 -> 422")
        r = await c.post(f"/api/chats/{chat_id}/messages", headers=ha, json={"text": "Привет, Борис!"})
        check(r.status_code == 200, "отправка сообщения")
        m1 = r.json()["message"]["id"]
        r = await c.post(f"/api/chats/{chat_id}/messages", headers=hb, json={"text": "Привет!", "reply_to_id": m1})
        check(r.status_code == 200 and r.json()["message"]["reply_to"]["id"] == m1 and r.json()["message"]["reply_to"]["text"] == "Привет, Борис!", "ответ (reply) с цитатой")
        m2 = r.json()["message"]["id"]
        r = await c.patch(f"/api/messages/{m1}", headers=hb, json={"text": "Чужое"})
        check(r.status_code == 403, "редактировать чужое сообщение нельзя")
        r = await c.patch(f"/api/messages/{m1}", headers=ha, json={"text": "Привет, Борис! (ред.)"})
        check(r.status_code == 200 and r.json()["message"]["edited_at"] and "(ред.)" in r.json()["message"]["text"], "правка своего сообщения (edited_at)")
        # реакции: у Бориса нет Premium -> 1 реакция
        r = await c.post(f"/api/messages/{m1}/reactions", headers=hb, json={"emoji": "👍"})
        check(r.status_code == 200 and r.json()["message"]["reactions"][0]["count"] == 1, "реакция 👍 поставлена")
        r = await c.post(f"/api/messages/{m1}/reactions", headers=hb, json={"emoji": "❤️"})
        check(r.status_code == 403, "вторая реакция без Premium -> 403")
        r = await c.post(f"/api/messages/{m1}/reactions", headers=ha, json={"emoji": "🔥"})
        r = await c.post(f"/api/messages/{m1}/reactions", headers=ha, json={"emoji": "😂"})
        r = await c.post(f"/api/messages/{m1}/reactions", headers=ha, json={"emoji": "😍"})
        check(r.status_code == 200 and len(r.json()["message"]["reactions"]) == 4, "Premium+ ставит 3 реакции на сообщение (плюс реакция Бориса)")
        r = await c.post(f"/api/messages/{m1}/reactions", headers=ha, json={"emoji": "👌"})
        check(r.status_code == 403, "четвёртая реакция Premium+ -> 403")
        r = await c.delete(f"/api/messages/{m2}/reactions", headers=hb, params={"emoji": "👍"})
        check(r.status_code == 200, "снятие реакции")
        # вложение
        r = await c.post("/api/uploads", headers=ha, files={"file": ("photo.png", PNG, "image/png")})
        check(r.status_code == 200 and r.json()["url"].startswith("/uploads/") and r.json()["kind"] == "image", "загрузка вложения (фото) и ссылка")
        media_url = r.json()["url"]
        r = await c.get(media_url)
        check(r.status_code == 200 and r.content == PNG, "файл вложения отдаётся")
        r = await c.post(f"/api/chats/{chat_id}/messages", headers=ha, json={"type": "media", "text": "Фото", "media_url": media_url, "media_type": "image/png", "media_name": "photo.png", "media_size": len(PNG)})
        check(r.status_code == 200 and r.json()["message"]["media_url"] == media_url, "медиа-сообщение с подписью")
        m_media = r.json()["message"]["id"]
        r = await c.post(f"/api/chats/{chat_id}/messages", headers=ha, json={"type": "media", "text": "x" * 1025, "media_url": media_url})
        check(r.status_code == 422, "подпись к медиа > 1024 -> 422")
        # голосовое
        r = await c.post("/api/uploads", headers=ha, files={"file": ("voice.m4a", b"fakeaudio", "audio/mp4")})
        voice_url = r.json()["url"]
        r = await c.post(f"/api/chats/{chat_id}/messages", headers=ha, json={"type": "voice", "media_url": voice_url, "media_type": "audio/mp4", "media_name": "voice.m4a", "duration_ms": 4200})
        check(r.status_code == 200 and r.json()["message"]["duration_ms"] == 4200 and r.json()["message"]["type"] == "voice", "голосовое сообщение с длительностью")
        # пересылка в Избранные
        saved_chat = next(x for x in (await c.get("/api/chats", headers=ha)).json()["chats"] if x["kind"] == "saved")
        r = await c.post(f"/api/messages/{m1}/forward", headers=ha, json={"chat_id": saved_chat["id"]})
        check(r.status_code == 200 and r.json()["message"]["forwarded_from"] == "Алиса Новая" or r.json()["message"]["forwarded_from"], "пересылка сообщения в Избранные (forwarded_from)")
        # удалить у себя (Борис) и у всех (Алиса)
        r = await c.delete(f"/api/messages/{m2}", headers=hb)
        check(r.status_code == 200 and r.json()["for_everyone"] is False, "удаление сообщения только у себя")
        r = await c.delete(f"/api/messages/{m_media}", headers=hb, params={"for_everyone": "true"})
        check(r.status_code == 403, "удалить у всех чужое нельзя")
        r = await c.delete(f"/api/messages/{m_media}", headers=ha, params={"for_everyone": "true"})
        check(r.status_code == 200 and r.json()["for_everyone"] is True, "удаление своего сообщения у всех")
        r = await c.get(f"/api/chats/{chat_id}/messages", headers=hb)
        msgs = {m["id"]: m for m in r.json()["messages"]}
        check(m_media not in msgs or msgs[m_media]["deleted_for_all"], "удалённое у всех помечено deleted_for_all")
        check(m2 not in msgs, "удалённое у себя скрыто для Бориса")

        # 9. Каналы: создание, лимит 2 на бесплатном, подписка, публикация только админом, анонсы
        cids = []
        for i in range(2):
            r = await c.post("/api/channels", headers=hb, json={"title": f"Канал Бориса {i}", "description": "Описание"})
            check(r.status_code == 200, f"создание канала {i+1}")
            cids.append(r.json()["chat"]["id"])
        r = await c.post("/api/channels", headers=hb, json={"title": "Третий канал"})
        check(r.status_code == 403 and "Лимит" in r.json()["detail"], "третий канал без Premium -> 403 (лимит)")
        ch_id = cids[0]
        r = await c.post(f"/api/channels/{ch_id}/subscribe", headers=ha)
        check(r.status_code == 200 and r.json()["chat"]["channel"]["subscribed"], "подписка на канал")
        r = await c.post(f"/api/channels/{ch_id}/posts", headers=ha, json={"text": "Хочу писать"})
        check(r.status_code == 403, "пост в чужом канале -> 403")
        r = await c.post(f"/api/channels/{ch_id}/posts", headers=hb, json={"text": "Первый пост канала"})
        check(r.status_code == 200 and r.json()["message"]["text"] == "Первый пост канала", "владелец публикует пост в канале")
        r = await c.post(f"/api/channels/{ann['chat_id']}/posts", headers=hb, json={"text": "Нельзя"})
        check(r.status_code == 403, "пост в канале анонсов не owner -> 403")
        r = await c.post(f"/api/channels/{ann['chat_id']}/posts", headers=ho, json={"text": "Новость от владельца"})
        check(r.status_code == 200, "owner публикует анонс")
        r = await c.post(f"/api/channels/{ann['chat_id']}/unsubscribe", headers=ha)
        check(r.status_code == 400, "от канала анонсов нельзя отписаться")
        r = await c.post("/api/channels", headers=hb, json={"title": "x" * 129})
        check(r.status_code == 422, "название канала > 128 -> 422")

        # 10. Стикеры
        r = await c.post("/api/stickers/packs", headers=ha, json={"name": "Volna"})
        check(r.status_code == 409, "зарезервированное имя стикерпака -> 409")
        r = await c.post("/api/stickers/packs", headers=ha, json={"name": "x" * 31})
        check(r.status_code == 422, "название стикерпака > 30 -> 422")
        r = await c.post("/api/stickers/packs", headers=ha, json={"name": "Мои котики", "description": "Стикеры"})
        check(r.status_code == 200 and r.json()["pack"]["name"] == "Мои котики", "создание стикерпака")
        pack_id = r.json()["pack"]["id"]
        r = await c.post("/api/stickers/packs", headers=ha, json={"name": "Мои котики"})
        check(r.status_code == 409, "дубль имени стикерпака -> 409")
        r = await c.post(f"/api/stickers/packs/{pack_id}/stickers", headers=ha, files={"file": ("s.png", PNG, "image/png")})
        check(r.status_code == 200 and r.json()["sticker"]["url"].startswith("/stickers/"), "загрузка стикера PNG")
        sticker_id = r.json()["sticker"]["id"]
        r = await c.post(f"/api/stickers/packs/{pack_id}/stickers", headers=ha, files={"file": ("s.jpg", b"\xff\xd8\xff", "image/jpeg")})
        check(r.status_code == 400, "стикер не PNG/WebP -> 400")
        r = await c.post(f"/api/stickers/packs/{pack_id}/publish", headers=ha)
        check(r.status_code == 200 and r.json()["pack"]["published"], "публикация стикерпака")
        r = await c.post(f"/api/stickers/packs/{pack_id}/install", headers=hb)
        check(r.status_code == 200, "установка стикерпака")
        r = await c.get("/api/stickers/installed", headers=hb)
        check(any(p["id"] == pack_id for p in r.json()["packs"]), "установленный стикерпак в списке")
        r = await c.post(f"/api/chats/{chat_id}/messages", headers=hb, json={"sticker_id": sticker_id})
        check(r.status_code == 200 and r.json()["message"]["type"] == "sticker" and r.json()["message"]["media_url"].startswith("/stickers/"), "отправка стикера сообщением")

        # 11. Подарки: уровни и ломбард
        r = await c.get("/api/gifts/catalog")
        check(len(r.json()["gifts"]) == 24, "каталог 24 подарка")
        r = await c.get("/api/gifts/progress", headers=hb)
        check(len(r.json()["progress"]) == 24, "прогресс по 24 подаркам")
        # Борис покупает star (120) -> xp 10, уровень 1
        r = await c.post("/api/gifts/buy", headers=hb, json={"gift_id": "star"})
        check(r.status_code == 200, "покупка подарка star")
        r = await c.get("/api/gifts/progress", headers=hb)
        star = next(p for p in r.json()["progress"] if p["gift_id"] == "star")
        check(star["xp"] == 10 and star["level"] == 1 and star["count"] == 1, "опыт за покупку: 10 XP, уровень 1")
        r = await c.post("/api/gifts/sell", headers=hb, json={"gift_id": "star"})
        check(r.status_code == 200 and r.json()["price"] == 66 and r.json()["level"] == 1, "ломбард: продажа star за 66 рубликов (55% от 120)")
        r = await c.post("/api/gifts/sell", headers=hb, json={"gift_id": "star"})
        check(r.status_code == 400, "продать отсутствующий подарок нельзя")
        # прокачка до 2 уровня: 4 покупки (ещё 40 XP)
        for _ in range(4):
            r = await c.post("/api/gifts/buy", headers=hb, json={"gift_id": "star"})
            check(r.status_code == 200, "покупка star для прокачки")
        r = await c.get("/api/gifts/progress", headers=hb)
        star = next(p for p in r.json()["progress"] if p["gift_id"] == "star")
        check(star["xp"] == 50 and star["level"] == 2 and star["sell_price"] == 72, "уровень 2 при 50 XP, цена продажи 60% (72)")
        # отправка подарка: у отправителя +10, у получателя +15
        inv_item = await c.post("/api/gifts/send", headers=hb, json={"chat_id": chat_id, "gift_id": "star"}) if False else None
        # send-эндпоинт требует inventory: используем buy-and-send
        r = await c.post("/api/gifts/buy-and-send", headers=hb, json={"chat_id": chat_id, "gift_id": "star"}) if False else None
        # найдём правильный путь по openapi
        r = await c.get("/openapi.json")
        paths = r.json()["paths"]
        send_path = next((p for p in paths if p.startswith("/api/gifts/") and ("send" in p or "buy" in p)), None)
        check(send_path is not None, "эндпоинт отправки подарка существует")
        # пробуем /api/gifts/send с gift_id и chat_id
        r = await c.post("/api/gifts/send", headers=hb, json={"chat_id": chat_id, "gift_id": "star"})
        if r.status_code != 200:
            r = await c.post("/api/gifts/buy-and-send", headers=hb, json={"chat_id": chat_id, "gift_id": "star"})
        check(r.status_code == 200, "отправка подарка в чат")
        r = await c.get("/api/gifts/progress", headers=ha)
        star_a = next(p for p in r.json()["progress"] if p["gift_id"] == "star")
        check(star_a["xp"] == 15 and star_a["received"] == 1, "получатель подарка получает 15 XP")
        # пересылка подарка/стикера не обязательна, проверим ответы
        r = await c.get("/api/gifts/inventory", headers=hb)
        check(r.status_code == 200, "инвентарь доступен")

        # 12. Звонки по WebSocket (сигналинг + карточка звонка в чате)
        import websockets
        async with websockets.connect(f"{ws_base}/ws?token={alice['token']}", open_timeout=10) as ws_a, \
                   websockets.connect(f"{ws_base}/ws?token={bob['token']}", open_timeout=10) as ws_b:
            await asyncio.wait_for(ws_a.recv(), 10)
            await asyncio.wait_for(ws_b.recv(), 10)
            call_id = f"call{sfx}"
            await ws_a.send(json.dumps({"type": "call_offer", "to_user_id": bob["user"]["id"], "call_id": call_id, "video": False, "sdp": "offer"}))
            got = None
            for _ in range(3):
                ev = json.loads(await asyncio.wait_for(ws_b.recv(), 8))
                if ev.get("type") == "call_offer":
                    got = ev; break
            check(got is not None and got["call_id"] == call_id and got["from"]["username"] == new_uname, "WS call_offer доходит вызываемому")
            await ws_b.send(json.dumps({"type": "call_answer", "to_user_id": alice["user"]["id"], "call_id": call_id, "accept": True, "sdp": "answer"}))
            got = None
            for _ in range(4):
                ev = json.loads(await asyncio.wait_for(ws_a.recv(), 8))
                if ev.get("type") == "call_answer":
                    got = ev; break
            check(got is not None and got["call_id"] == call_id, "WS call_answer доходит вызывающему")
            await ws_a.send(json.dumps({"type": "call_ice", "to_user_id": bob["user"]["id"], "call_id": call_id, "candidate": {"c": "x"}}))
            got = None
            for _ in range(4):
                ev = json.loads(await asyncio.wait_for(ws_b.recv(), 8))
                if ev.get("type") == "call_ice":
                    got = ev; break
            check(got is not None and got["candidate"]["c"] == "x", "WS call_ice доходит")
            await ws_a.send(json.dumps({"type": "call_end", "to_user_id": bob["user"]["id"], "call_id": call_id, "chat_id": chat_id, "video": False, "duration_ms": 5000, "status": "ended"}))
            got = None
            for _ in range(4):
                ev = json.loads(await asyncio.wait_for(ws_b.recv(), 8))
                if ev.get("type") == "call_end":
                    got = ev; break
            check(got is not None and got.get("message", {}).get("type") == "call", "WS call_end доходит и создаёт карточку звонка")
            r = await c.get(f"/api/chats/{chat_id}/messages", headers=hb)
            check(any(m["type"] == "call" and m["call_status"] == "ended" and m["call_duration"] == 5000 for m in r.json()["messages"]), "карточка звонка в истории чата")

        # 13. Уведомления owner: список заявок и статус IMAP
        r = await c.get("/api/admin/status", headers=ho)
        st = r.json()
        check(st["owner"] is True and st["imap_configured"] is False, "админ-статус owner: IMAP не настроен без переменных")
        check(st["payment"]["card_number"] == "2200701235407175", "админ-статус содержит карту оплаты")

        # 14. 2.1.0: ссылка скачивания, приглашение, точный поиск, контакты по хэшам, телефон, демо отключено
        r = await c.get("/api/app/info")
        info = r.json()
        check(r.status_code == 200 and info["download_url"] == "https://gofile.io/d/LwlZn7tb", "app info: download_url по умолчанию — зеркало gofile")
        check(info["invite_text"] == "Я в «Волне» — мессенджер без рекламы. Скачать: https://volna-server-k6id.onrender.com/download", "app info: invite_text с ссылкой на /download")
        r = await c.get("/download", follow_redirects=False)
        check(r.status_code == 302 and r.headers["location"] == "https://gofile.io/d/LwlZn7tb", "GET /download -> 302 на ссылку из настроек")
        r = await c.put("/api/admin/settings/download", headers=ho, json={"download_url": "https://example.com/volna.apk"})
        check(r.status_code == 200 and r.json()["download_url"] == "https://example.com/volna.apk", "PUT /api/admin/settings/download owner -> 200")
        r = await c.get("/api/admin/settings/download", headers=ha)
        check(r.status_code == 403, "настройки скачивания только owner -> 403")
        r = await c.get("/download", follow_redirects=False)
        check(r.status_code == 302 and r.headers["location"] == "https://example.com/volna.apk", "GET /download -> 302 на новую ссылку")
        r = await c.get("/api/admin/settings/download", headers=ho)
        check(r.status_code == 200 and r.json()["download_url"] == "https://example.com/volna.apk", "GET /api/admin/settings/download owner -> 200")
        r = await c.put("/api/admin/settings/download", headers=ho, json={"download_url": "https://gofile.io/d/LwlZn7tb"})
        r = await c.get("/api/invite", headers=ha)
        check(r.status_code == 200 and r.json()["text"].startswith("Я в «Волне»") and "download" in r.json()["text"], "GET /api/invite содержит invite_text со ссылкой")
        # телефон: нормализация и флаг verified
        r = await c.patch("/api/me", headers=hb, json={"phone": "8 (999) 123-45-67"})
        check(r.status_code == 200 and r.json()["user"]["phone"] == "+79991234567" and r.json()["user"]["phone_verified"] is True, "телефон нормализован в +7XXXXXXXXXX и phone_verified=true")
        r = await c.patch("/api/me", headers=hb, json={"phone": "123"})
        check(r.status_code == 422, "некорректный телефон -> 422")
        # поиск только точный
        r = await c.get("/api/users/search?q=" + new_uname[:5], headers=hb)
        check(r.status_code == 200 and r.json()["users"] == [], "поиск по части логина ничего не возвращает")
        r = await c.get("/api/users/search?q=" + new_uname, headers=hb)
        check(any(u["username"] == new_uname for u in r.json()["users"]), "поиск по точному username находит пользователя")
        r = await c.get("/api/users/search?q=+7 (999) 123-45-67", headers=ha)
        check(any(u["username"] == bob_u for u in r.json()["users"]), "поиск по точному телефону (8/7 нормализация) находит пользователя")
        # контакты по хэшам телефонной книги
        salt = info["contacts_salt"]
        import hashlib as _hl
        h_known = _hl.sha256((salt + "79991234567").encode()).hexdigest()
        h_unknown = _hl.sha256((salt + "79000000000").encode()).hexdigest()
        r = await c.post("/api/contacts/match", headers=ha, json={"hashes": [h_known, h_unknown]})
        check(r.status_code == 200 and any(u["username"] == bob_u for u in r.json()["users"]) and r.json()["matched"] == 1, "POST /api/contacts/match находит только совпавший номер")
        # демо-пополнение отключено
        r = await c.post("/api/wallet/topup", headers=ha, json={"amount": 300})
        check(r.status_code == 410, "POST /api/wallet/topup отключён (410)")



def main() -> int:
    port = free_port(); base = f"http://127.0.0.1:{port}"
    smtp = FakeSMTP(); smtp.start()
    tmpdir = tempfile.mkdtemp(prefix="volna-v2-")
    db_path = os.path.join(tmpdir, "test.db")
    env = dict(os.environ)
    for k in ("SMTP_HOST", "RESEND_API_KEY", "BANK_IMAP_HOST", "BANK_IMAP_USER", "OWNER_PASSWORD"):
        env.pop(k, None)
    env.update({
        "DATABASE_PATH": db_path,
        "AVATAR_DIR": os.path.join(tmpdir, "avatars"),
        "UPLOAD_DIR": os.path.join(tmpdir, "uploads"),
        "STICKER_DIR": os.path.join(tmpdir, "stickers"),
        "ADMIN_SECRET": "test-secret",
        "CLEANUP_TEST_USERS": "0",
        "PYTHONUNBUFFERED": "1",
    })
    log_path = os.path.join(tmpdir, "server.log")
    log = open(log_path, "w")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=SERVER_DIR, env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                if httpx.get(base + "/health", timeout=1.0).status_code == 200:
                    break
            except Exception:
                time.sleep(0.2)
        else:
            raise RuntimeError("Server did not start; log:\n" + open(log_path).read())
        print(f"Server started on {base} (fake SMTP on {smtp.port})")
        asyncio.run(scenario(base, db_path, smtp.port))
        print(f"\nALL {len(CHECKS)} CHECKS PASSED")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        smtp.stop()


def test_v2() -> None:
    assert main() == 0


if __name__ == "__main__":
    sys.exit(main())
