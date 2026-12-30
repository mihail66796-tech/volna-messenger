"""Генерация и нормализация кодов пополнения «Волна» (формат VOLNA-XXXX-XXXX).

Алфавит без легко перепутываемых символов: без 0, O, 1, I.
Коды генерируются криптостойким ``secrets`` и уникальны.
"""
from __future__ import annotations

import re
import secrets

# 32 символа: A-Z без I и O, цифры 2-9 (без 0 и 1)
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_PREFIX = "VOLNA"
CODE_RE = re.compile(r"^VOLNA-[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$")
NORMALIZE_STRIP_RE = re.compile(r"\s+")


def normalize_code(raw: str | None) -> str:
    """Убирает пробелы/переводы строк и приводит код к верхнему регистру."""
    if not raw:
        return ""
    return NORMALIZE_STRIP_RE.sub("", raw).upper()


def is_valid_code(code: str) -> bool:
    return bool(CODE_RE.match(code))


def generate_code() -> str:
    part1 = "".join(secrets.choice(CODE_ALPHABET) for _ in range(4))
    part2 = "".join(secrets.choice(CODE_ALPHABET) for _ in range(4))
    return f"{CODE_PREFIX}-{part1}-{part2}"


def generate_unique_codes(count: int) -> list[str]:
    """Генерирует ``count`` уникальных кодов (уникальность внутри списка)."""
    if count <= 0:
        return []
    seen: set[str] = set()
    result: list[str] = []
    while len(result) < count:
        code = generate_code()
        if code not in seen:
            seen.add(code)
            result.append(code)
    return result
