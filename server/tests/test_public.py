#!/usr/bin/env python3
"""Проверка «Волны» через ПУБЛИЧНЫЙ сервер на Render (HTTPS/WSS).

Базовый адрес по умолчанию: https://volna-server-k6id.onrender.com
(WebSocket строится автоматически: wss://volna-server-k6id.onrender.com/ws).

Учитывает особенности Render Free:
  * холодный старт: первый запрос может идти 30–60 секунд (таймауты увеличены,
    /health опрашивается до 150 секунд);
  * бесплатный сервис засыпает после 15 минут простоя;
  * база SQLite эфемерна (обнуляется при редеплое), поэтому коды пополнения
    нужно либо передать через --code (если код уже импортирован в БД Render),
    либо проверяются только валидация и ошибки активации.

Проверяется: /health, регистрация двух пользователей, WebSocket через wss://,
личный чат, сообщение, статусы доставки/прочтения, «печатает…», подарок,
активация кода (успех — если передан --code; иначе «Введите код» / «Код не найден»).

Запуск:
    python3 tests/test_public.py
    python3 tests/test_public.py --base https://... --code VOLNA-XXXX-XXXX
    VOLNA_BASE_URL=https://... VOLNA_TEST_CODE=VOLNA-XXXX-XXXX python3 tests/test_public.py
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid

import httpx
import websockets

DEFAULT_BASE = "https://volna-server-k6id.onrender.com"
CHECKS: list[str] = []
SKIPPED: list[str] = []
RETRYABLE_ERRORS = (httpx.TransportError, httpx.TimeoutException)


def check(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(f"CHECK FAILED: {label}")
    CHECKS.append(label)
    print(f"  [OK] {label}", flush=True)


def skip(label: str, reason: str) -> None:
    SKIPPED.append(f"{label}: {reason}")
    print(f"  [SKIP] {label} — {reason}", flush=True)


async def request(client: httpx.AsyncClient, method: str, url: str, *, attempts: int = 5, **kwargs):
    """HTTP-запрос с повторами: холодный старт Render и сетевые сбои прокси."""
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            r = await client.request(method, url, **kwargs)
            if r.status_code in (502, 503, 504) and attempt < attempts:
                print(f"    ... {method} {url} -> HTTP {r.status_code}, повтор {attempt + 1}/{attempts}", flush=True)
                await asyncio.sleep(5)
                continue
            return r
        except RETRYABLE_ERRORS as exc:
            last_exc = exc
            if attempt < attempts:
                print(f"    ... {method} {url}: {type(exc).__name__}, повтор {attempt + 1}/{attempts}", flush=True)
                await asyncio.sleep(5)
    raise AssertionError(f"HTTP {method} {url} не удался за {attempts} попыток: {type(last_exc).__name__}: {last_exc}")


async def wait_health(client: httpx.AsyncClient, max_wait: float = 150.0) -> None:
    """Ждёт холодный старт Render Free: опрашивает /health до 150 секунд."""
    started = time.time()
    attempt = 0
    while time.time() - started < max_wait:
        attempt += 1
        try:
            r = await client.get("/health", timeout=120.0)
            if r.status_code == 200 and r.json().get("status") == "ok":
                elapsed = time.time() - started
                check(True, f"GET /health по публичному HTTPS -> ok (попытка {attempt}, {elapsed:.1f} с)")
                return
        except Exception as exc:  # холодный старт / таймаут / TLS-сбой прокси
            print(f"    ... /health попытка {attempt}: {type(exc).__name__}", flush=True)
        await asyncio.sleep(3)
    raise AssertionError(f"/health не ответил за {max_wait} с (Render не проснулся?)")


async def connect_ws(url: str, label: str, attempts: int = 5):
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return await websockets.connect(url, open_timeout=120, ping_interval=20, ping_timeout=60)
        except Exception as exc:
            last_exc = exc
            if attempt < attempts:
                print(f"    ... WS {label}: {type(exc).__name__}, повтор {attempt + 1}/{attempts}", flush=True)
                await asyncio.sleep(5)
    raise AssertionError(f"WebSocket {label} не подключился: {type(last_exc).__name__}: {last_exc}")


async def recv_until(ws, predicate, timeout: float = 25.0):
    deadline = time.time() + timeout
    seen = []
    while time.time() < deadline:
        remaining = max(0.05, deadline - time.time())
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        except asyncio.TimeoutError:
            break
        event = json.loads(raw)
        seen.append(event)
        if predicate(event):
            return event, seen
    raise AssertionError(f"WS event not received in {timeout}s; seen: {[e.get('type') for e in seen]}")


async def scenario(base: str, ws_base: str, redeem_code: str | None) -> None:
    # websockets 17 иногда логирует безвредный AttributeError recv_messages при закрытии
    # соединения — глушим только эту известную библиотечную шумную ошибку.
    loop = asyncio.get_running_loop()
    prev_handler = loop.get_exception_handler()

    def _quiet_ws_noise(loop_, ctx):
        exc = ctx.get("exception")
        if isinstance(exc, AttributeError) and "recv_messages" in str(exc):
            return
        if prev_handler is not None:
            prev_handler(loop_, ctx)
        else:
            loop_.default_exception_handler(ctx)

    loop.set_exception_handler(_quiet_ws_noise)
    # Таймауты с запасом на холодный старт Render Free (до 120 с на запрос).
    async with httpx.AsyncClient(base_url=base, timeout=httpx.Timeout(120.0, connect=30.0), http1=True) as client:
        suffix = uuid.uuid4().hex[:8]
        alice_u, bob_u = f"pub_alice_{suffix}", f"pub_bob_{suffix}"

        # ---- health (с ожиданием холодного старта) ------------------------ #
        await wait_health(client)

        # ---- регистрация двух пользователей ------------------------------ #
        r = await request(client, "POST", "/api/auth/register", json={"username": alice_u, "password": "secret123", "display_name": "Алиса Публичная"})
        check(r.status_code == 200, f"регистрация Алисы ({alice_u}) -> 200")
        alice = r.json()
        a_token, a_id = alice["token"], alice["user"]["id"]
        check(alice["wallet"]["balance"] == 500, "стартовый баланс Алисы 500 рубликов")

        r = await request(client, "POST", "/api/auth/register", json={"username": bob_u, "password": "secret456", "display_name": "Борис Публичный"})
        check(r.status_code == 200, f"регистрация Бориса ({bob_u}) -> 200")
        bob = r.json()
        b_token, b_id = bob["token"], bob["user"]["id"]

        ha = {"Authorization": f"Bearer {a_token}"}
        hb = {"Authorization": f"Bearer {b_token}"}
        r = await request(client, "GET", "/api/me", headers=ha)
        check(r.status_code == 200 and r.json()["user"]["username"] == alice_u, "GET /api/me по токену")

        # ---- поиск и личный чат ------------------------------------------ #
        r = await request(client, "GET", f"/api/users/search?q={bob_u}", headers=ha)
        check(r.status_code == 200 and any(u["username"] == bob_u for u in r.json()["users"]), "поиск Бориса по логину")
        r = await request(client, "POST", "/api/chats", headers=ha, json={"username": bob_u})
        check(r.status_code == 200, "создание личного чата -> 200")
        chat_id = r.json()["chat"]["id"]

        # ---- WebSocket через wss:// -------------------------------------- #
        ws_url = f"{ws_base}/ws?token="
        ws_a = await connect_ws(ws_url + a_token, "Алиса")
        ws_b = await connect_ws(ws_url + b_token, "Борис")
        try:
            hello_a = json.loads(await asyncio.wait_for(ws_a.recv(), 30))
            hello_b = json.loads(await asyncio.wait_for(ws_b.recv(), 30))
            check(hello_a["type"] == "hello" and hello_a["user"]["id"] == a_id, "WebSocket wss:// Алиса: hello")
            check(hello_b["type"] == "hello" and hello_b["user"]["id"] == b_id, "WebSocket wss:// Борис: hello")

            # сообщение Алисы -> Борису
            await ws_a.send(json.dumps({"type": "message", "chat_id": chat_id, "text": "Привет с Render по wss! 👋", "client_id": "pub-1"}))
            ev_b, _ = await recv_until(ws_b, lambda e: e.get("type") == "message" and e["message"]["client_id"] == "pub-1")
            check(ev_b["message"]["text"] == "Привет с Render по wss! 👋", "Борис получил сообщение по wss://")

            # доставка/прочтение
            msg_id = ev_b["message"]["id"]
            ev_a, _ = await recv_until(
                ws_a, lambda e: e.get("type") == "message_status" and e.get("message_id") == msg_id and e.get("status") == "delivered"
            )
            check(ev_a["status"] == "delivered", "статус «доставлено» пришёл Алисе")
            await ws_b.send(json.dumps({"type": "read", "chat_id": chat_id, "message_id": msg_id}))
            ev_a, _ = await recv_until(
                ws_a, lambda e: e.get("type") == "messages_read" and e.get("chat_id") == chat_id and e.get("user_id") == b_id
            )
            check(ev_a["up_to_id"] >= msg_id, "статус «прочитано» пришёл Алисе")

            # «печатает…»
            await ws_b.send(json.dumps({"type": "typing", "chat_id": chat_id, "typing": True}))
            ev_a, _ = await recv_until(
                ws_a, lambda e: e.get("type") == "typing" and e.get("user_id") == b_id and e.get("typing") is True
            )
            check(ev_a["chat_id"] == chat_id and ev_a["display_name"] == "Борис Публичный", "событие «печатает…» по wss://")

            # ---- подарок: купить и отправить одним запросом ---------------- #
            r = await request(client, "POST", "/api/gifts/buy-and-send", headers=ha, json={"chat_id": chat_id, "gift_id": "heart", "text": "С приветом с Render!"})
            check(r.status_code == 200, "POST /api/gifts/buy-and-send (сердце, 50) -> 200")
            check(r.json().get("balance") == 450, "баланс Алисы после подарка: 500 - 50 = 450")
            ev_b, _ = await recv_until(ws_b, lambda e: e.get("type") == "message" and e["message"].get("gift_id") == "heart")
            check(ev_b["message"]["type"] == "gift" and ev_b["message"]["gift"]["name"] == "Алое сердце", "Борис получил подарок по wss://")
        finally:
            for ws in (ws_a, ws_b):
                try:
                    await ws.close()
                except Exception:
                    pass

        # ---- активация кода пополнения ---------------------------------- #
        r = await request(client, "POST", "/api/wallet/redeem", headers=ha, json={"code": ""})
        check(r.status_code == 422 and r.json().get("detail") == "Введите код", "пустой код -> 422 «Введите код»")
        r = await request(client, "POST", "/api/wallet/redeem", headers=ha, json={"code": "VOLNA-AAAA-BBBB"})
        check(r.status_code == 404 and r.json().get("detail") == "Код не найден", "неизвестный код -> 404 «Код не найден»")

        if redeem_code:
            r = await request(client, "POST", "/api/wallet/redeem", headers=ha, json={"code": redeem_code})
            check(r.status_code == 200 and r.json().get("ok") is True, f"активация кода {redeem_code} -> 200")
            check(r.json().get("coins") == 100 and r.json()["wallet"]["balance"] == 550, "код зачислен: 450 + 100 = 550")
            r = await request(client, "POST", "/api/wallet/redeem", headers=ha, json={"code": redeem_code})
            check(r.status_code == 409 and r.json().get("detail") == "Код уже использован", "повторная активация кода -> 409 «Код уже использован»")
        else:
            skip("успешная активация кода и повторная активация",
                 "код не передан (--code/VOLNA_TEST_CODE); на Render Free БД эфемерна и пуста, импортировать код удалённо нельзя")
        expected_msgs = 2

        # ---- история и подарки в БД --------------------------------------- #
        r = await request(client, "GET", f"/api/chats/{chat_id}/messages?limit=50", headers=ha)
        msgs = r.json()["messages"]
        check(len(msgs) == expected_msgs and msgs[0]["text"].startswith("Привет с Render по wss"), "история чата: текст + подарок")
        check(msgs[1]["type"] == "gift" and msgs[1]["gift"]["id"] == "heart", "подарок сохранился в истории")
        r = await request(client, "GET", "/api/me", headers=hb)
        check(r.json()["stats"]["gifts_received"] == 1, "статистика Бориса: 1 полученный подарок")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="E2E-проверка «Волны» по публичному адресу Render")
    parser.add_argument("positional_base", nargs="?", default=None)
    parser.add_argument("--base", default=None, help=f"базовый URL (по умолчанию {DEFAULT_BASE})")
    parser.add_argument("--code", default=None, help="свежий код пополнения для проверки успешной активации")
    args = parser.parse_args(argv)

    base = (args.base or args.positional_base or os.environ.get("VOLNA_BASE_URL") or DEFAULT_BASE).rstrip("/")
    code = args.code or os.environ.get("VOLNA_TEST_CODE")
    ws_base = "wss://" + base[len("https://"):] if base.startswith("https://") else "ws://" + base[len("http://"):]
    print(f"Публичный URL: {base}  (WS: {ws_base})")
    asyncio.run(scenario(base, ws_base, code))
    print(f"\nALL {len(CHECKS)} CHECKS PASSED" + (f", {len(SKIPPED)} SKIPPED" if SKIPPED else "") + " — публичный HTTPS/WSS работает end-to-end")
    for s in SKIPPED:
        print(f"  SKIPPED: {s}")
    return 0


def test_public_live() -> None:
    """Pytest-точка входа: выполняется только если задан VOLNA_BASE_URL (или явно VOLNA_PUBLIC_LIVE=1)."""
    if not (os.environ.get("VOLNA_BASE_URL") or os.environ.get("VOLNA_PUBLIC_LIVE") == "1"):
        import pytest

        pytest.skip("нужен VOLNA_BASE_URL (или VOLNA_PUBLIC_LIVE=1) для живого публичного теста")
    assert main([]) == 0


if __name__ == "__main__":
    sys.exit(main())
