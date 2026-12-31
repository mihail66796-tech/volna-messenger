#!/usr/bin/env python3
"""Тесты новых серверных возможностей: аватары, профиль (телефон/био),
каталог из 24+ уникальных подарков и безопасная админ-очистка тестовых данных.

Запуск: python3 tests/test_features.py   (или pytest -q tests/test_features.py)
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import time

import httpx

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHECKS: list[str] = []


def check(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(f"CHECK FAILED: {label}")
    CHECKS.append(label)
    print(f"  [OK] {label}", flush=True)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAFgwJ/lvB4WQAAAABJRU5ErkJggg=="
)


async def scenario(base: str, tmpdir: str, admin_secret: str) -> None:
    async with httpx.AsyncClient(base_url=base, timeout=20.0) as client:
        suffix = str(int(time.time() * 1000))[-8:]

        # ---- каталог подарков: 24+ уникальных ----------------------------- #
        r = await client.get("/api/gifts/catalog")
        gifts = r.json()["gifts"]
        check(r.status_code == 200 and len(gifts) >= 24, f"каталог подарков: {len(gifts)} >= 24")
        check(len({g["shape"] for g in gifts}) == len(gifts), "у всех подарков уникальные shape")
        check(len({g["id"] for g in gifts}) == len(gifts), "у всех подарков уникальные id")
        check(all(not ("волн" in (g["name"] + " " + g["description"]).lower()) for g in gifts), "в названиях/описаниях подарков нет «Волны»")
        check(all(len(g["colors"]) >= 2 and g["price"] > 0 for g in gifts), "у каждого подарка палитра и цена")
        ids = {g["id"] for g in gifts}
        check({"heart", "star", "flower", "rocket", "cake", "crown", "diamond", "planet"} <= ids, "старые 8 подарков сохранены")
        check({"teddy", "ring", "car", "icecream", "guitar", "trophy", "moon", "balloon", "candy", "coffee", "phone", "key", "gamepad", "lightning", "cat", "rainbow"} <= ids, "16 новых подарков на месте")

        # ---- регистрация двух пользователей ------------------------------ #
        alice_u, bob_u = f"buyerA{suffix}", f"buyerB{suffix}"
        r = await client.post("/api/auth/register", json={"username": alice_u, "password": "pass1234", "display_name": "Алиса Аватар"})
        check(r.status_code == 200, "регистрация Алисы")
        alice = r.json()
        ha = {"Authorization": f"Bearer {alice['token']}"}
        check(alice["user"]["avatar_url"] is None, "у нового пользователя нет аватарки (инициалы)")

        r = await client.post("/api/auth/register", json={"username": bob_u, "password": "pass1234", "display_name": "Борис Наблюдатель"})
        check(r.status_code == 200, "регистрация Бориса")
        bob = r.json()
        hb = {"Authorization": f"Bearer {bob['token']}"}

        # ---- профиль: имя, телефон, био ---------------------------------- #
        r = await client.patch("/api/me", headers=ha, json={"display_name": "Алиса Новая", "phone": "+7 914 443-59-33", "bio": "Люблю подарки"})
        check(r.status_code == 200, "PATCH /api/me (имя, телефон, био)")
        u = r.json()["user"]
        check(u["display_name"] == "Алиса Новая" and u["phone"] == "+79144435933" and u["phone_verified"] is True and u["bio"] == "Люблю подарки", "профиль обновился, телефон нормализован и подтверждён")
        r = await client.patch("/api/me", headers=ha, json={"phone": "abc"})
        check(r.status_code == 422, "некорректный телефон -> 422")

        # ---- загрузка аватарки ------------------------------------------ #
        r = await client.post("/api/me/avatar", headers=ha, files={"file": ("avatar.png", PNG_1X1, "image/png")})
        check(r.status_code == 200, "POST /api/me/avatar -> 200")
        avatar_url = r.json()["user"]["avatar_url"]
        check(isinstance(avatar_url, str) and avatar_url.startswith("/avatars/"), "avatar_url вернулся в user")
        r = await client.get(avatar_url)
        check(r.status_code == 200 and r.content == PNG_1X1, "GET /avatars/... отдаёт загруженный файл")
        check(r.headers.get("content-type", "").startswith("image/png"), "Content-Type аватарки image/png")

        # аватарка видна другому пользователю в поиске и /api/me
        r = await client.get(f"/api/users/search?q={alice_u}", headers=hb)
        found = [x for x in r.json()["users"] if x["username"].lower() == alice_u.lower()]
        check(bool(found) and found[0]["avatar_url"] == avatar_url, "другой пользователь видит avatar_url в поиске")
        r = await client.get("/api/me", headers=ha)
        check(r.json()["user"]["avatar_url"] == avatar_url and r.json()["user"]["phone"].startswith("+7"), "GET /api/me содержит avatar_url и телефон")

        # невалидный файл и смена аватарки
        r = await client.post("/api/me/avatar", headers=ha, files={"file": ("bad.txt", b"not an image", "text/plain")})
        check(r.status_code == 400, "не-картинка -> 400")
        r = await client.post("/api/me/avatar", headers=ha, files={"file": ("avatar2.png", PNG_1X1, "image/png")})
        check(r.status_code == 200 and r.json()["user"]["avatar_url"] != avatar_url, "повторная загрузка меняет avatar_url")
        old_r = await client.get(avatar_url)
        check(old_r.status_code == 404, "старый файл аватарки удалён")
        new_avatar = r.json()["user"]["avatar_url"]

        # ---- WS-событие user_updated при смене аватарки ------------------ #
        ws_base = "ws://" + base[len("http://"):]
        import websockets

        async with websockets.connect(f"{ws_base}/ws?token={bob['token']}", open_timeout=10) as ws_b:
            hello = json.loads(await asyncio.wait_for(ws_b.recv(), 10))
            check(hello["type"] == "hello", "Борис подключился по WS")
            r = await client.post("/api/me/avatar", headers=ha, files={"file": ("avatar3.png", PNG_1X1, "image/png")})
            check(r.status_code == 200, "третья загрузка аватарки")
            got_event = False
            deadline = time.time() + 8
            while time.time() < deadline:
                ev = json.loads(await asyncio.wait_for(ws_b.recv(), timeout=max(0.1, deadline - time.time())))
                if ev.get("type") == "user_updated" and ev["user"]["id"] == alice["user"]["id"]:
                    got_event = ev["user"]["avatar_url"] == r.json()["user"]["avatar_url"]
                    break
            check(got_event, "другой пользователь получает user_updated с новым avatar_url по WS")

        # ---- удаление аватарки ------------------------------------------ #
        r = await client.delete("/api/me/avatar", headers=ha)
        check(r.status_code == 200 and r.json()["user"]["avatar_url"] is None, "DELETE /api/me/avatar сбрасывает аватарку")
        r = await client.get(r.json().get("avatar_url") or new_avatar)
        check(r.status_code == 404, "файл удалённой аватарки больше не отдаётся")

        # ---- админ-очистка тестовых аккаунтов ---------------------------- #
        test_users = [f"pub_alice_{suffix}", f"pub_bob_{suffix}", f"probe_{suffix}", f"test_{suffix}", f"seed_{suffix}"]
        for uname in test_users:
            r = await client.post("/api/auth/register", json={"username": uname, "password": "pass1234", "display_name": "Тест"})
            check(r.status_code == 200, f"создан тестовый аккаунт {uname}")

        r = await client.post("/api/admin/cleanup")
        check(r.status_code == 403, "очистка без секрета -> 403")
        r = await client.post("/api/admin/cleanup", headers={"X-Admin-Secret": "wrong"})
        check(r.status_code == 403, "очистка с неверным секретом -> 403")
        r = await client.post("/api/admin/cleanup", headers={"X-Admin-Secret": admin_secret})
        body = r.json()
        check(r.status_code == 200 and body.get("ok") is True, "очистка с верным секретом -> 200")
        check(body["deleted_users"] >= len(test_users), f"удалено тестовых пользователей: {body['deleted_users']}")
        check(body["remaining_users"] >= 2, f"обычные пользователи остались: remaining_users={body['remaining_users']}")

        r = await client.post("/api/auth/login", json={"username": test_users[0], "password": "pass1234"})
        check(r.status_code == 401, "удалённый тестовый аккаунт не может войти")
        r = await client.get("/api/me", headers=ha)
        check(r.status_code == 200 and r.json()["user"]["username"].lower() == alice_u.lower(), "обычный аккаунт Алисы не затронут очисткой")
        r = await client.get("/api/me", headers=hb)
        check(r.status_code == 200, "обычный аккаунт Бориса не затронут очисткой")


def main() -> int:
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    tmpdir = tempfile.mkdtemp(prefix="volna-feat-")
    db_path = os.path.join(tmpdir, "test.db")
    log_path = os.path.join(tmpdir, "server.log")
    admin_secret = "test-admin-secret"
    env = dict(os.environ)
    env.update({
        "DATABASE_PATH": db_path,
        "AVATAR_DIR": os.path.join(tmpdir, "avatars"),
        "ADMIN_SECRET": admin_secret,
        "CLEANUP_TEST_USERS": "1",
        "PYTHONUNBUFFERED": "1",
    })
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
        print(f"Server started on {base} (db: {db_path})")
        asyncio.run(scenario(base, tmpdir, admin_secret))
        print(f"\nALL {len(CHECKS)} CHECKS PASSED")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


def test_features() -> None:
    assert main() == 0


if __name__ == "__main__":
    sys.exit(main())
