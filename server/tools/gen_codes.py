#!/usr/bin/env python3
"""Генератор кодов пополнения «Волна» (VOLNA-XXXX-XXXX).

Примеры:
    python tools/gen_codes.py --coins 100 --count 5000 --out codes.txt
    python tools/gen_codes.py --coins 100 --count 5000 --out codes.txt --db /path/volna.db
    python tools/gen_codes.py --coins 500 --count 10 --no-db --out codes.txt

По умолчанию коды и пишутся в файл (если указан --out), и вставляются в БД
(путь к БД: --db, иначе переменная окружения DATABASE_PATH, иначе server/volna.db).
Одна строка файла — один код (удобно для загрузки в FunPay как товары автовыдачи).
"""
from __future__ import annotations

import argparse
import os
import sys
import time

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from app import db  # noqa: E402
from app.codes import generate_unique_codes  # noqa: E402


def insert_codes(codes: list[str], coins: int, batch: str) -> list[str]:
    """Вставляет коды пачкой (INSERT OR IGNORE), возвращает реально вставленные."""
    inserted: list[str] = []
    now = db.now_ms()
    with db.transaction() as conn:
        for code in codes:
            cur = conn.execute(
                "INSERT OR IGNORE INTO redeem_codes(code, coins, created_at, batch) VALUES (?,?,?,?)",
                (code, coins, now, batch),
            )
            if cur.rowcount == 1:
                inserted.append(code)
    return inserted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Генерация кодов пополнения «Волна»")
    parser.add_argument("--coins", type=int, default=100, help="сколько рубликов даёт один код")
    parser.add_argument("--count", type=int, default=100, help="сколько кодов сгенерировать")
    parser.add_argument("--out", default=None, help="файл для записи кодов (по одному в строке)")
    parser.add_argument("--db", default=None, help="путь к SQLite-БД сервера (необязательно)")
    parser.add_argument("--no-db", action="store_true", help="не вставлять коды в БД, только файл")
    parser.add_argument("--batch", default=None, help="метка партии (для --db)")
    args = parser.parse_args(argv)

    if args.coins <= 0:
        parser.error("--coins должен быть больше 0")
    if args.count <= 0:
        parser.error("--count должен быть больше 0")
    if args.no_db and not args.out:
        parser.error("При --no-db нужно указать --out")
    if args.db:
        db.reset_for_tests(os.path.abspath(args.db))
    batch = args.batch or time.strftime("gen-%Y%m%d-%H%M%S")

    candidates = generate_unique_codes(args.count)
    final_codes: list[str]
    if args.no_db:
        final_codes = candidates
        print(f"БД пропущена (--no-db). Сгенерировано кодов: {len(final_codes)}")
    else:
        final_codes = insert_codes(candidates, args.coins, batch)
        attempts = 0
        while len(final_codes) < args.count and attempts < 20:
            need = args.count - len(final_codes)
            extra = generate_unique_codes(need + 8)
            final_codes.extend(insert_codes(extra, args.coins, batch))
            attempts += 1
        if len(final_codes) != args.count:
            print(
                f"ОШИБКА: в БД вставлено {len(final_codes)} из {args.count} (коллизии).",
                file=sys.stderr,
            )
            return 1
        print(f"Вставлено в БД ({db.DB_PATH}): {len(final_codes)} кодов по {args.coins} рубликов (партия {batch})")

    if args.out:
        out_path = os.path.abspath(os.path.expanduser(args.out))
        out_dir = os.path.dirname(out_path)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(final_codes) + "\n")
        print(f"Файл: {out_path} (строк: {len(final_codes)})")
        print(f"Пример: {final_codes[0]} ... {final_codes[-1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
