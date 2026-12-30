#!/usr/bin/env python3
"""Тесты кодов пополнения «Волна» (FunPay-автовыдача).

Проверяется:
  * активация валидного кода начисляет рублики и помечает код использованным;
  * повторная активация тем же и другим пользователем -> «Код уже использован»;
  * несуществующий код -> «Код не найден»;
  * нормализация регистра и пробелов;
  * атомарность при одновременной активации одним и тем же кодом;
  * демо-пополнение (вкладка «Демо») реально начисляет тестовые рублики;
  * генератор gen_codes.py: 5000 уникальных кодов VOLNA-XXXX-XXXX + вставка в БД;
  * импорт import_codes.py: массовая вставка, дубликаты/невалидные строки.

Запуск: python3 tests/test_redeem.py   или   python3 -m pytest -q tests/test_redeem.py
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

import httpx
import websockets

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS_DIR = os.path.join(SERVER_DIR, "tools")
CODE_RE = re.compile(r"^VOLNA-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$")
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


def run_tool(script: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, os.path.join(TOOLS_DIR, script), *args],
        cwd=SERVER_DIR,
        capture_output=True,
        text=True,
        timeout=180,
    )


def db_rows(db_path: str, sql: str, params: tuple = ()) -> list[tuple]:
    con = sqlite3.connect(db_path, timeout=10)
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


async def scenario(base: str, ws_base: str, db_path: str, tmpdir: str) -> None:
    async with httpx.AsyncClient(base_url=base, timeout=15.0) as client:
        suffix = str(int(time.time() * 1000))[-8:]
        alice_u, bob_u = f"buyer{suffix}", f"buyer2{suffix}"

        r = await client.post("/api/auth/register", json={"username": alice_u, "password": "pass1234", "display_name": "Алиса"})
        check(r.status_code == 200, "register buyer 1")
        alice = r.json()
        ha = {"Authorization": f"Bearer {alice['token']}"}
        alice_id = alice["user"]["id"]

        r = await client.post("/api/auth/register", json={"username": bob_u, "password": "pass1234", "display_name": "Борис"})
        check(r.status_code == 200, "register buyer 2")
        bob = r.json()
        hb = {"Authorization": f"Bearer {bob['token']}"}
        bob_id = bob["user"]["id"]

        # ---- генерация кодов инструментом gen_codes.py ----------------------
        codes_file = os.path.join(tmpdir, "codes.txt")
        res = run_tool("gen_codes.py", "--coins", "100", "--count", "25", "--out", codes_file, "--db", db_path)
        check(res.returncode == 0, f"gen_codes.py exit 0 (stdout: {res.stdout.strip().splitlines()[-1] if res.stdout.strip() else res.stderr.strip()})")
        codes = [line.strip() for line in open(codes_file, encoding="utf-8") if line.strip()]
        check(len(codes) == 25 and len(set(codes)) == 25, "gen_codes: 25 unique codes written to file")
        check(all(CODE_RE.match(c) for c in codes), "gen_codes: every code matches VOLNA-XXXX-XXXX (no 0/O/1/I)")
        rows = db_rows(db_path, "SELECT COUNT(*), MIN(coins), MAX(coins) FROM redeem_codes")
        check(rows == [(25, 100, 100)], f"gen_codes: 25 rows inserted into DB with coins=100 (got {rows})")

        # ---- авторизация и валидация ----------------------------------------
        r = await client.post("/api/wallet/redeem", json={"code": codes[0]})
        check(r.status_code == 401, "redeem without token -> 401")
        r = await client.post("/api/wallet/redeem", headers=ha, json={"code": "   "})
        check(r.status_code == 422 and r.json()["detail"] == "Введите код", "redeem blank code -> 422 «Введите код»")
        unknown = "VOLNA-AAAA-AAAA" if "VOLNA-AAAA-AAAA" not in codes else "VOLNA-BBBB-BBBB"
        r = await client.post("/api/wallet/redeem", headers=ha, json={"code": unknown})
        check(r.status_code == 404 and r.json()["detail"] == "Код не найден", "unknown code -> 404 «Код не найден»")

        # ---- успешная активация с нормализацией регистра/пробелов -----------
        messy = "  " + codes[0].lower().replace("-", "- ") + "  "
        r = await client.post("/api/wallet/redeem", headers=ha, json={"code": messy})
        body = r.json()
        check(r.status_code == 200 and body["ok"] is True, "redeem valid code (lowercase + spaces) -> 200")
        check(body["coins"] == 100 and body["code"] == codes[0], "normalized code returned, coins=100")
        check(body["wallet"]["balance"] == 600, "balance credited: 500 + 100 = 600")
        check("100" in body["message"], "success message mentions 100")
        row = db_rows(db_path, "SELECT used_by, used_at FROM redeem_codes WHERE code=?", (codes[0],))[0]
        check(row[0] == alice_id and row[1] is not None, "DB: code marked used_by=alice, used_at set")
        tx = db_rows(db_path, "SELECT amount, kind FROM wallet_transactions WHERE user_id=? ORDER BY id DESC LIMIT 1", (alice_id,))
        check(tx == [(100, "code")], f"wallet history: credit with kind 'code' (got {tx})")
        r = await client.get("/api/wallet", headers=ha)
        check(r.json()["wallet"]["balance"] == 600, "GET /wallet shows 600")

        # ---- повторная активация тем же и другим пользователем --------------
        r = await client.post("/api/wallet/redeem", headers=ha, json={"code": codes[0]})
        check(r.status_code == 409 and r.json()["detail"] == "Код уже использован", "re-redeem by same user -> 409 «Код уже использован»")
        r = await client.get("/api/wallet", headers=ha)
        check(r.json()["wallet"]["balance"] == 600, "balance unchanged after failed re-redeem")
        r = await client.post("/api/wallet/redeem", headers=hb, json={"code": codes[0]})
        check(r.status_code == 409 and r.json()["detail"] == "Код уже использован", "redeem already-used code by another user -> 409")
        r = await client.get("/api/wallet", headers=hb)
        check(r.json()["wallet"]["balance"] == 500, "other user's balance unchanged")

        # ---- WebSocket-событие wallet после активации -----------------------
        async with websockets.connect(f"{ws_base}/ws?token={alice['token']}") as ws:
            hello = json.loads(await asyncio.wait_for(ws.recv(), 5))
            check(hello["type"] == "hello", "WS hello for buyer")
            r = await client.post("/api/wallet/redeem", headers=ha, json={"code": codes[1]})
            check(r.status_code == 200 and r.json()["wallet"]["balance"] == 700, "second code redeemed: 600 + 100 = 700")
            ev = None
            deadline = time.time() + 5
            while time.time() < deadline:
                raw = await asyncio.wait_for(ws.recv(), 3)
                obj = json.loads(raw)
                if obj.get("type") == "wallet":
                    ev = obj
                    break
            check(ev is not None and ev["wallet"]["balance"] == 700 and ev.get("credited") == 100 and ev.get("reason") == "code",
                  "WS wallet event delivered after redeem (balance 700, credited 100, reason code)")

        # ---- атомарность: одновременная активация кода двумя пользователями --
        race_code = codes[2]
        r1, r2 = await asyncio.gather(
            client.post("/api/wallet/redeem", headers=ha, json={"code": race_code}),
            client.post("/api/wallet/redeem", headers=hb, json={"code": race_code}),
        )
        statuses = sorted([r1.status_code, r2.status_code])
        check(statuses == [200, 409], f"concurrent redeem: exactly one success and one 409 (got {statuses})")
        winner = alice_id if r1.status_code == 200 else bob_id
        used_by = db_rows(db_path, "SELECT used_by FROM redeem_codes WHERE code=?", (race_code,))[0][0]
        check(used_by == winner, "DB used_by matches the winner of the race")
        ba = (await client.get("/api/wallet", headers=ha)).json()["wallet"]["balance"]
        bb = (await client.get("/api/wallet", headers=hb)).json()["wallet"]["balance"]
        check(ba + bb == 700 + 500 + 100, f"total coins conserved after race: {ba} + {bb} = 1300")

        # ---- демо-пополнение (вкладка «Демо») -------------------------------
        before = (await client.get("/api/wallet", headers=hb)).json()["wallet"]["balance"]
        r = await client.post("/api/wallet/topup", headers=hb, json={"amount": 300})
        top = r.json()
        check(r.status_code == 200 and top["status"] == "demo" and top["credited"] == 300, "POST /wallet/topup -> demo credit 300")
        check(top["wallet"]["balance"] == before + 300, "demo top-up credits balance")
        tx = db_rows(db_path, "SELECT amount, kind FROM wallet_transactions WHERE user_id=? ORDER BY id DESC LIMIT 1", (bob_id,))
        check(tx[0][1] == "demo" and tx[0][0] == 300, "wallet history: demo top-up recorded")
        r = await client.post("/api/wallet/topup", headers=hb, json={"amount": 0})
        check(r.status_code == 422, "demo top-up rejects amount=0")


def bulk_tools_test(tmpdir: str) -> None:
    """Массовая генерация 5000 кодов и импорт готового файла — без HTTP-сервера."""
    print("Bulk tools checks:")
    big_file = os.path.join(tmpdir, "big_codes.txt")
    big_db = os.path.join(tmpdir, "big.db")
    t0 = time.time()
    res = run_tool("gen_codes.py", "--coins", "100", "--count", "5000", "--out", big_file, "--db", big_db)
    elapsed = time.time() - t0
    check(res.returncode == 0, f"gen_codes.py --count 5000 -> exit 0 ({elapsed:.1f}s)")
    lines = [line.strip() for line in open(big_file, encoding="utf-8") if line.strip()]
    check(len(lines) == 5000, "5000 lines written")
    check(len(set(lines)) == 5000, "all 5000 codes are unique")
    check(all(CODE_RE.match(c) for c in lines), "all 5000 codes match VOLNA-XXXX-XXXX alphabet (no 0/O/1/I)")
    check(not any(ch in "01IO" for c in lines for ch in c.replace("VOLNA-", "")), "no confusing chars 0/O/1/I in code bodies")
    rows = db_rows(big_db, "SELECT COUNT(*), COUNT(DISTINCT code), MIN(coins), MAX(coins) FROM redeem_codes")
    check(rows == [(5000, 5000, 100, 100)], f"DB has 5000 distinct codes with 100 coins (got {rows})")

    # Повторный импорт того же файла -> ничего не вставляет (дубликаты)
    res2 = run_tool("import_codes.py", "--file", big_file, "--coins", "100", "--db", big_db)
    check(res2.returncode == 0, "import_codes.py on already-imported file -> exit 0")
    check("Вставлено в БД" in res2.stdout and ": 0 по 100" in res2.stdout, "re-import inserts 0 new codes")
    check("Уже было в БД: 5000" in res2.stdout, "re-import reports 5000 already in DB")

    # Импорт подготовленного списка (с дубликатом, невалидной строкой и пустой строкой)
    mixed_file = os.path.join(tmpdir, "mixed_codes.txt")
    with open(mixed_file, "w", encoding="utf-8") as fh:
        fh.write("volna-abcd-efgh\n")
        fh.write("  VOLNA-ABCD-EFGH  \n")  # дубликат после нормализации
        fh.write("\n")
        fh.write("NOT-A-CODE\n")
        fh.write("VOLNA-2345-6789\n")
        fh.write("VOLNA-ABCD-EFGI\n")  # содержит запрещённую I
    import_db = os.path.join(tmpdir, "import.db")
    res3 = run_tool("import_codes.py", "--file", mixed_file, "--coins", "250", "--db", import_db)
    check(res3.returncode == 0, "import_codes.py mixed file -> exit 0")
    check("Вставлено в БД" in res3.stdout and ": 2 по 250" in res3.stdout, "import: 2 valid unique codes inserted")
    check("Дубликатов в файле: 1" in res3.stdout, "import: 1 duplicate in file detected")
    check("Невалидных строк: 2" in res3.stdout, "import: 2 invalid lines detected")
    rows = db_rows(import_db, "SELECT code, coins FROM redeem_codes ORDER BY code")
    check(rows == [("VOLNA-2345-6789", 250), ("VOLNA-ABCD-EFGH", 250)], f"import: normalized codes stored with 250 coins (got {rows})")

    # Импорт в несуществующий файл -> ошибка
    res4 = run_tool("import_codes.py", "--file", os.path.join(tmpdir, "nope.txt"), "--coins", "100", "--db", import_db)
    check(res4.returncode == 1, "import_codes.py missing file -> exit 1")


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="volna-redeem-")
    db_path = os.path.join(tmpdir, "redeem.db")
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
        asyncio.run(scenario(base, ws_base, db_path, tmpdir))
        bulk_tools_test(tmpdir)
        print(f"\nALL {len(CHECKS)} CHECKS PASSED")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


def test_redeem() -> None:
    """Pytest entry point."""
    assert main() == 0


if __name__ == "__main__":
    sys.exit(main())
