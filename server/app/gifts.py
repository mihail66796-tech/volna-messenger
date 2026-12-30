"""Gift catalog for the Volna messenger.

Prices are in ``рублики`` — the in-app playful currency. Every gift has a
``shape`` key that the Android client renders procedurally (3D-styled animated
vector art drawn with Compose Canvas), so no proprietary assets are needed.
"""
from __future__ import annotations

GIFTS: list[dict] = [
    {
        "id": "heart",
        "name": "Алое сердце",
        "description": "Тёплый знак внимания, который всегда кстати.",
        "price": 50,
        "shape": "heart",
        "colors": ["#FF4D6D", "#FF8FA3", "#FFD1DC"],
        "rarity": "Обычный",
    },
    {
        "id": "star",
        "name": "Золотая звезда",
        "description": "Сияет так, будто её сняли прямо с неба.",
        "price": 120,
        "shape": "star",
        "colors": ["#FFD166", "#FFB703", "#FFF3B0"],
        "rarity": "Обычный",
    },
    {
        "id": "flower",
        "name": "Нежный цветок",
        "description": "Лепестки, которые распускаются в чате.",
        "price": 200,
        "shape": "flower",
        "colors": ["#FF6FB5", "#FFB3D9", "#FFE3F1"],
        "rarity": "Редкий",
    },
    {
        "id": "rocket",
        "name": "Космическая ракета",
        "description": "Отправляет настроение на орбиту.",
        "price": 350,
        "shape": "rocket",
        "colors": ["#4D9BFF", "#A9C9FF", "#FF6B6B"],
        "rarity": "Редкий",
    },
    {
        "id": "cake",
        "name": "Праздничный торт",
        "description": "Повод порадоваться найдётся всегда.",
        "price": 500,
        "shape": "cake",
        "colors": ["#FF8FA3", "#FFE5EC", "#FFD166"],
        "rarity": "Редкий",
    },
    {
        "id": "crown",
        "name": "Корона волны",
        "description": "Для тех, кто царствует в этом чате.",
        "price": 900,
        "shape": "crown",
        "colors": ["#FFD700", "#FFB300", "#FFF8DC"],
        "rarity": "Эпический",
    },
    {
        "id": "diamond",
        "name": "Сияющий бриллиант",
        "description": "Каждая грань ловит блик по-своему.",
        "price": 1500,
        "shape": "diamond",
        "colors": ["#5BE7FF", "#B8F2FF", "#FFFFFF"],
        "rarity": "Эпический",
    },
    {
        "id": "planet",
        "name": "Планета Волна",
        "description": "Целый мир в подарок — с кольцами и свечением.",
        "price": 2500,
        "shape": "planet",
        "colors": ["#6C5CE7", "#A29BFE", "#00D2FF"],
        "rarity": "Легендарный",
    },
]

GIFT_BY_ID: dict[str, dict] = {g["id"]: g for g in GIFTS}

DAILY_BONUS = 100
START_BALANCE = 500
