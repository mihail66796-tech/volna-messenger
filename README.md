# Волна — мессенджер

Android-приложение (Kotlin, Jetpack Compose) и сервер (Python, FastAPI + SQLite + WebSocket).
Сервер — в каталоге `server/`, в корне лежит `render.yaml` для бесплатного деплоя на Render.

## Деплой сервера на Render (бесплатно)

1. Зарегистрируйтесь на render.com (можно войти через GitHub).
2. New → Web Service → подключите этот репозиторий.
   Или New → Blueprint — Render сам прочитает `render.yaml`.
3. Если вручную: Language = Docker, Root Directory = `server`,
   Dockerfile Path = `server/Dockerfile`, Instance Type = Free,
   Health Check Path = `/health`.
4. Нажмите Deploy Web Service и дождитесь статуса Live.
5. Адрес сервера будет вида `https://volna-server-xxxx.onrender.com` — его нужно
   вписать в приложении в настройках сервера (или он уже вшит в сборку APK).

## Ограничения бесплатного тарифа Render

- Сервис засыпает после 15 минут без запросов и просыпается ~30–60 секунд.
- Диск непостоянный: база SQLite (пользователи, сообщения, коды) сбрасывается
  при перезапуске/редеплое. Для реальной продажи кодов нужен постоянный диск
  или внешняя база (Postgres).

## Коды пополнения (FunPay)

- `python tools/gen_codes.py --coins 100 --count 5000 --out codes.txt` — генерация списка.
- `python tools/import_codes.py --file codes.txt --coins 100` — импорт в базу.
- Коды вводятся в приложении на экране «Пополнить» → вкладка «Купить».

## Локальный запуск сервера

```bash
cd server
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Проверка: `curl http://127.0.0.1:8000/health`.
