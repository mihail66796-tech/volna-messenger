#!/usr/bin/env python3
"""End-to-end auto-test for the Volna server.

Scenario (as required by the brief):
  * register two users
  * exchange messages over WebSocket (delivery, read receipts, typing, presence)
  * buy a gift and send it into the chat
  * daily bonus + top-up stub + auth guards

Run:  python3 tests/test_e2e.py      (or: pytest -q tests/test_e2e.py)
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time

import httpx
import websockets

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHECKS: list[str] = []


def check(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(f"CHECK FAILED: {label}")
    CHECKS.append(label)
    print(f"  [OK] {label}")


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def recv_until(ws, predicate, timeout: float = 8.0):
    """Read WS frames until predicate(event) is true."""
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
    raise AssertionError(f"Event not received in {timeout}s. Seen: {[e.get('type') for e in seen]}")


async def scenario(base: str, ws_base: str) -> None:
    async with httpx.AsyncClient(base_url=base, timeout=10.0) as client:
        suffix = str(int(time.time() * 1000))[-8:]
        alice_u, bob_u = f"alice{suffix}", f"bob{suffix}"

        # -- health & auth guards ------------------------------------------- #
        r = await client.get("/health")
        check(r.status_code == 200 and r.json()["status"] == "ok", "GET /health -> ok")
        r = await client.get("/api/me")
        check(r.status_code == 401, "GET /api/me without token -> 401")

        # -- registration of two users -------------------------------------- #
        r = await client.post(
            "/api/auth/register",
            json={"username": alice_u, "password": "secret123", "display_name": "Алиса"},
        )
        check(r.status_code == 200, f"register alice ({alice_u}) -> 200")
        alice = r.json()
        alice_token, alice_id = alice["token"], alice["user"]["id"]
        check(alice["wallet"]["balance"] == 500, "alice starts with 500 рубликов")
        check(alice["user"]["display_name"] == "Алиса", "display_name saved")

        r = await client.post(
            "/api/auth/register",
            json={"username": bob_u, "password": "secret456", "display_name": "Борис"},
        )
        check(r.status_code == 200, f"register bob ({bob_u}) -> 200")
        bob = r.json()
        bob_token, bob_id = bob["token"], bob["user"]["id"]

        r = await client.post(
            "/api/auth/register",
            json={"username": alice_u, "password": "x1234", "display_name": "Дубль"},
        )
        check(r.status_code == 409, "duplicate username -> 409")

        r = await client.post(
            "/api/auth/login", json={"username": alice_u, "password": "wrong"}
        )
        check(r.status_code == 401, "login with wrong password -> 401")
        r = await client.post(
            "/api/auth/login", json={"username": alice_u, "password": "secret123"}
        )
        check(r.status_code == 200 and r.json()["user"]["id"] == alice_id, "login alice -> 200 + token")

        ha = {"Authorization": f"Bearer {alice_token}"}
        hb = {"Authorization": f"Bearer {bob_token}"}

        # -- profile & user search ------------------------------------------ #
        r = await client.get("/api/me", headers=ha)
        check(r.status_code == 200 and r.json()["user"]["username"] == alice_u, "GET /api/me -> alice profile")
        r = await client.get(f"/api/users/search?q={bob_u[:4]}", headers=ha)
        check(r.status_code == 200 and r.json()["users"] == [], "partial username search returns nobody (strict exact match)")
        r = await client.get(f"/api/users/search?q={bob_u}", headers=ha)
        found = [u["username"] for u in r.json()["users"]]
        check(r.status_code == 200 and bob_u in found and alice_u not in found, "exact username search finds bob (self excluded)")

        # -- create private chat -------------------------------------------- #
        r = await client.post("/api/chats", headers=ha, json={"username": bob_u})
        check(r.status_code == 200, "alice creates chat with bob -> 200")
        chat = r.json()["chat"]
        chat_id = chat["id"]
        check(chat["peer"]["id"] == bob_id, "chat peer is bob")
        r = await client.post("/api/chats", headers=ha, json={"username": bob_u})
        check(r.json()["chat"]["id"] == chat_id, "re-opening chat returns same id")
        r = await client.get("/api/chats", headers=hb)
        check(
            r.status_code == 200 and any(c["id"] == chat_id for c in r.json()["chats"]),
            "bob sees the chat in GET /api/chats",
        )

        # -- WebSocket realtime --------------------------------------------- #
        async with websockets.connect(f"{ws_base}/ws?token={alice_token}") as ws_a, \
                websockets.connect(f"{ws_base}/ws?token={bob_token}") as ws_b:
            hello_a = json.loads(await asyncio.wait_for(ws_a.recv(), 5))
            hello_b = json.loads(await asyncio.wait_for(ws_b.recv(), 5))
            check(hello_a["type"] == "hello" and hello_a["user"]["id"] == alice_id, "WS alice hello")
            check(hello_b["type"] == "hello" and hello_b["user"]["id"] == bob_id, "WS bob hello")

            # hello carries the online snapshot; alice gets a live presence event for bob
            check(alice_id in hello_b["online_user_ids"], "WS hello for bob lists alice as online")
            ev_a, _ = await recv_until(
                ws_a, lambda e: e.get("type") == "presence" and e.get("user_id") == bob_id and e.get("online") is True
            )
            check(True, "presence: alice sees bob come online")

            # alice -> bob message over WebSocket
            await ws_a.send(json.dumps({"type": "message", "chat_id": chat_id, "text": "Привет, Борис! 👋", "client_id": "c-1"}))
            ev_b, _ = await recv_until(
                ws_b, lambda e: e.get("type") == "message" and e["message"]["client_id"] == "c-1"
            )
            msg1 = ev_b["message"]
            check(msg1["text"] == "Привет, Борис! 👋" and msg1["sender_id"] == alice_id, "bob receives alice's WS message")
            check(msg1["type"] == "text", "message type is text")
            ev_a, _ = await recv_until(ws_a, lambda e: e.get("type") == "message" and e["message"]["client_id"] == "c-1")
            check(ev_a["message"]["id"] == msg1["id"], "alice receives echo of her message")

            # delivered receipt reaches alice
            ev_a, _ = await recv_until(
                ws_a, lambda e: e.get("type") == "message_status" and e.get("message_id") == msg1["id"] and e.get("status") == "delivered"
            )
            check(True, "delivered receipt: alice gets status=delivered for message 1")

            # bob reads the chat -> alice gets messages_read
            await ws_b.send(json.dumps({"type": "read", "chat_id": chat_id, "message_id": msg1["id"]}))
            ev_a, _ = await recv_until(
                ws_a, lambda e: e.get("type") == "messages_read" and e.get("chat_id") == chat_id and e.get("user_id") == bob_id
            )
            check(ev_a["up_to_id"] >= msg1["id"], "read receipt: alice notified that bob read up to message 1")

            r = await client.get(f"/api/chats/{chat_id}/messages", headers=ha)
            check(
                any(m["id"] == msg1["id"] and m["status"] == "read" for m in r.json()["messages"]),
                "history: message 1 status is read",
            )

            # typing indicator bob -> alice
            await ws_b.send(json.dumps({"type": "typing", "chat_id": chat_id, "typing": True}))
            ev_a, _ = await recv_until(
                ws_a, lambda e: e.get("type") == "typing" and e.get("user_id") == bob_id and e.get("typing") is True
            )
            check(ev_a["display_name"] == "Борис", "typing: alice sees 'Борис печатает…'")

            # bob replies over WS
            await ws_b.send(json.dumps({"type": "message", "chat_id": chat_id, "text": "Привет! Как дела? 😊", "client_id": "c-2"}))
            ev_a, _ = await recv_until(ws_a, lambda e: e.get("type") == "message" and e["message"]["client_id"] == "c-2")
            msg2 = ev_a["message"]
            check(msg2["sender_id"] == bob_id and msg2["text"] == "Привет! Как дела? 😊", "alice receives bob's reply")

            # unread: alice did not read msg2 yet
            r = await client.get("/api/chats", headers=ha)
            chat_item = next(c for c in r.json()["chats"] if c["id"] == chat_id)
            check(chat_item["unread_count"] == 1, "unread_count for alice is 1 before reading")
            check(chat_item["last_message"]["id"] == msg2["id"], "chat list last_message is bob's reply")

            # REST read + REST-sent message delivered over WS
            r = await client.post(f"/api/chats/{chat_id}/read", headers=ha, json={})
            check(r.status_code == 200 and r.json()["marked"] == 1, "POST /read marks 1 unread message")
            ev_b, _ = await recv_until(
                ws_b, lambda e: e.get("type") == "messages_read" and e.get("user_id") == alice_id
            )
            check(ev_b["up_to_id"] >= msg2["id"], "bob gets read receipt for his message over WS")

            r = await client.post(
                f"/api/chats/{chat_id}/messages",
                headers=hb,
                json={"text": "Сообщение через REST", "client_id": "rest-1"},
            )
            check(r.status_code == 200, "POST /messages (REST) -> 200")
            ev_a, _ = await recv_until(ws_a, lambda e: e.get("type") == "message" and e["message"]["client_id"] == "rest-1")
            check(ev_a["message"]["text"] == "Сообщение через REST", "REST message delivered to alice over WS")

            # history endpoint
            r = await client.get(f"/api/chats/{chat_id}/messages?limit=50", headers=ha)
            msgs = r.json()["messages"]
            check(len(msgs) == 3 and [m["client_id"] for m in msgs] == ["c-1", "c-2", "rest-1"], "history returns 3 messages in order")
            check(msgs[-1]["type"] == "text", "history message types ok")

            # -- wallet: daily bonus + top-up stub -------------------------- #
            r = await client.post("/api/wallet/bonus", headers=ha)
            bonus = r.json()
            check(r.status_code == 200 and bonus["claimed"] is True and bonus["wallet"]["balance"] == 600, "daily bonus +100 (500 -> 600)")
            r = await client.post("/api/wallet/bonus", headers=ha)
            check(r.json()["claimed"] is False and r.json()["wallet"]["balance"] == 600, "second daily bonus rejected (same day)")
            r = await client.post("/api/wallet/topup", headers=ha, json={"amount": 300})
            check(r.status_code == 410, "demo top-up endpoint disabled (410)")
            r = await client.get("/api/wallet", headers=ha)
            check(r.json()["wallet"]["balance"] == 600, "balance unchanged after disabled demo top-up")

            # -- gifts: catalog, buy, send ---------------------------------- #
            r = await client.get("/api/gifts/catalog")
            catalog = {g["id"]: g for g in r.json()["gifts"]}
            check(r.status_code == 200 and len(catalog) >= 6 and catalog["star"]["price"] == 120, "gift catalog loaded (star = 120)")
            check(all("shape" in g and "colors" in g for g in catalog.values()), "every gift has shape+colors for 3D render")

            r = await client.post("/api/gifts/buy", headers=ha, json={"gift_id": "planet"})
            check(r.status_code == 400, "buying gift without enough рублики -> 400")

            r = await client.post("/api/gifts/buy", headers=ha, json={"gift_id": "star"})
            bought = r.json()
            check(r.status_code == 200 and bought["balance"] == 480, "buy star gift: 600 - 120 = 480")
            inv = {i["gift_id"]: i["count"] for i in bought["inventory"]}
            check(inv["star"] == 1, "inventory has 1 star after purchase")

            r = await client.post("/api/gifts/send", headers=ha, json={"chat_id": chat_id, "gift_id": "star", "text": "Сияй!"})
            check(r.status_code == 200, "POST /gifts/send -> 200")
            sent = r.json()
            check(sent["message"]["type"] == "gift" and sent["message"]["gift"]["name"] == "Золотая звезда", "gift message has gift payload")
            check(sent["balance"] == 480, "sending owned gift does not charge again")
            inv = {i["gift_id"]: i["count"] for i in sent["inventory"]}
            check(inv["star"] == 0, "inventory star consumed after send")

            ev_b, _ = await recv_until(
                ws_b, lambda e: e.get("type") == "message" and e["message"]["type"] == "gift"
            )
            check(ev_b["message"]["gift_id"] == "star" and ev_b["message"]["text"] == "Сияй!", "bob receives animated gift message over WS")

            r = await client.get(f"/api/chats/{chat_id}/messages?limit=50", headers=ha)
            gift_msgs = [m for m in r.json()["messages"] if m["type"] == "gift"]
            check(len(gift_msgs) == 1 and gift_msgs[0]["gift"]["price"] == 120, "gift persisted in history with catalog data")

            # buy-and-send in one call (heart = 50): 480 - 50 = 430
            r = await client.post(
                "/api/gifts/buy-and-send", headers=ha, json={"chat_id": chat_id, "gift_id": "heart", "text": "Просто так"}
            )
            check(r.status_code == 200 and r.json()["balance"] == 430, "buy-and-send heart: 480 - 50 = 430")
            ev_b, _ = await recv_until(
                ws_b, lambda e: e.get("type") == "message" and e["message"].get("gift_id") == "heart"
            )
            check(True, "bob receives heart gift over WS")

            # sending a gift you don't own -> 400
            r = await client.post("/api/gifts/send", headers=ha, json={"chat_id": chat_id, "gift_id": "crown"})
            check(r.status_code == 400, "sending unowned gift -> 400")

            # wallet endpoint reflects final balance
            r = await client.get("/api/wallet", headers=ha)
            check(r.json()["wallet"]["balance"] == 430, "GET /wallet final balance = 430")
            r = await client.get("/api/gifts/inventory", headers=ha)
            check(all(i["count"] == 0 for i in r.json()["inventory"]), "inventory empty after sends")

            # -- presence offline / online ---------------------------------- #
            await ws_b.close()
            ev_a, _ = await recv_until(
                ws_a, lambda e: e.get("type") == "presence" and e.get("user_id") == bob_id and e.get("online") is False
            )
            check(True, "presence: alice sees bob offline after disconnect")

        # reconnect bob -> alice (still connected? no, context closed). Reconnect both.
        async with websockets.connect(f"{ws_base}/ws?token={alice_token}") as ws_a, \
                websockets.connect(f"{ws_base}/ws?token={bob_token}") as ws_b:
            await asyncio.wait_for(ws_a.recv(), 5)
            await asyncio.wait_for(ws_b.recv(), 5)
            ev_a, _ = await recv_until(
                ws_a, lambda e: e.get("type") == "presence" and e.get("user_id") == bob_id and e.get("online") is True
            )
            check(True, "presence: alice sees bob online after reconnect")

        # -- profile update ------------------------------------------------ #
        r = await client.patch("/api/me", headers=hb, json={"display_name": "Борис В."})
        check(r.status_code == 200 and r.json()["user"]["display_name"] == "Борис В.", "PATCH /me updates display_name")
        r = await client.get("/api/me", headers=hb)
        check(r.json()["stats"]["gifts_received"] == 2, "bob stats: 2 gifts received")


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="volna-test-")
    db_path = os.path.join(tmpdir, "test.db")
    port = free_port()
    env = {**os.environ, "DATABASE_PATH": db_path, "PYTHONUNBUFFERED": "1"}
    log_path = os.path.join(tmpdir, "server.log")
    log = open(log_path, "w")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=SERVER_DIR,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    ws_base = f"ws://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                if httpx.get(base + "/health", timeout=1).status_code == 200:
                    break
            except Exception:
                time.sleep(0.2)
        else:
            raise RuntimeError("Server did not start; log:\n" + open(log_path).read())
        print(f"Server started on {base} (db: {db_path})")
        asyncio.run(scenario(base, ws_base))
        print(f"\nALL {len(CHECKS)} CHECKS PASSED")
        print("DB file: %s (%d bytes)" % (db_path, os.path.getsize(db_path)))
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


def test_e2e() -> None:
    """Pytest entry point: runs the whole scenario against a fresh server."""
    assert main() == 0


if __name__ == "__main__":
    sys.exit(main())
