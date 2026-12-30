#!/usr/bin/env python3
"""Импорт готового списка кодов пополнения «Волна» в БД сервера.

Пример:
    python tools/import_codes.py --file codes.txt --coins 100
    python tools/import_codes.py --file codes.txt --coins 100 --db /path/volna.db

Файл: один код в строке (VOLNA-XXXX-XXXX). Пробелы и регистр нормализуются.
Дубликаты и невалидные строки пропускаются и подсчитываются в отчёте.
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
from app.codes import is_valid_code, normalize_code  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Импорт кодов пополнения «Волна» из файла")
    parser.add_argument("--file", required=True, help="файл с кодами (по одному в строке)")
    parser.add_argument("--coins", type=int, default=100, help="сколько рубликов даёт один код")
    parser.add_argument("--db", default=None, help="путь к SQLite-БД сервера (необязательно)")
    parser.add_argument("--batch", default=None, help="метка партии (для отчёта)")
    args = parser.parse_args(argv)

    if args.coins <= 0:
        parser.error("--coins должен быть больше 0")
    file_path = os.path.abspath(os.path.expanduser(args.file))
    if not os.path.isfile(file_path):
        print(f"ОШИБКА: файл не найден: {file_path}", file=sys.stderr)
        return 1
    if args.db:
        db.reset_for_tests(os.path.abspath(args.db))
    batch = args.batch or time.strftime("import-%Y%m%d-%H%M%S")

    total = 0
    invalid = 0
    duplicates_in_file = 0
    unique_codes: list[str] = []
    seen: set[str] = set()
    invalid_examples: list[str] = []
    with open(file_path, "r", encoding="utf-8-sig") as fh:
        for raw_line in fh:
            total += 1
            code = normalize_code(raw_line)
            if not code:
                continue
            if not is_valid_code(code):
                invalid += 1
                if len(invalid_examples) < 5:
                    invalid_examples.append(raw_line.strip()[:40])
                continue
            if code in seen:
                duplicates_in_file += 1
                continue
            seen.add(code)
            unique_codes.append(code)

    inserted = 0
    already_in_db = 0
    now = db.now_ms()
    with db.transaction() as conn:
        for code in unique_codes:
            cur = conn.execute(
                "INSERT OR IGNORE INTO redeem_codes(code, coins, created_at, batch) VALUES (?,?,?,?)",
                (code, args.coins, now, batch),
            )
            if cur.rowcount == 1:
                inserted += 1
            else:
                already_in_db += 1

    print(f"Файл: {file_path}")
    print(f"Строк прочитано: {total}")
    print(f"Уникальных валидных кодов: {len(unique_codes)}")
    print(f"Вставлено в БД ({db.DB_PATH}): {inserted} по {args.coins} рубликов (партия {batch})")
    print(f"Дубликатов в файле: {duplicates_in_file}")
    print(f"Уже было в БД: {already_in_db}")
    print(f"Невалидных строк: {invalid}" + (f" (напр.: {invalid_examples})" if invalid_examples else ""))
    if not unique_codes:
        print("ОШИБКА: в файле нет валидных кодов.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
