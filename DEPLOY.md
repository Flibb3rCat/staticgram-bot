# Деплой бота: GitHub Actions + Supabase PostgreSQL

Схема: **GitHub Actions (бесплатно, без карты)** + **Supabase PostgreSQL**. Бот работает через long polling, поэтому ему не нужен публичный адрес или вебхук — нужен только запущенный процесс с доступом в интернет.

## Текущее состояние

- Проект Supabase `staticgram` создан (организация `Flibb3rCat`, регион Europe), Free-план.
- `DATABASE_URL` записан в локальный `.env` и в **Secrets → Actions** репозитория; в код не попадал.
- База `bot.db` перенесена в PostgreSQL: все таблицы и строки совпадают с локальной базой.
- ID в схеме используют `BIGINT` — обычный `INTEGER` не вмещает Telegram ID.
- Новый токен записан в `.env` и в **Secrets → Actions** (`BOT_TOKEN`), в код не попадал.
- Репозиторий: `https://github.com/Flibb3rCat/staticgram-bot` (публичный; секретов в файлах нет).
- Workflow: `.github/workflows/bot.yml` — запуск каждые 5 минут + кнопка **Run workflow**, лимит одной копии через `concurrency`.
- Каждый запуск работает ~270 секунд (`BOT_RUN_SECONDS`), затем корректно останавливает polling.
- Render не используется: при создании Blueprint он запросил привязку карты/верификацию личности.

## 1. Как это работает

`.github/workflows/bot.yml`:

- `on.schedule: '*/5 * * * *'` — запуск каждые 5 минут;
- `workflow_dispatch` — запуск вручную через Actions → StaticGram bot → Run workflow;
- `timeout-minutes: 6` — страховка, если процесс не завершился сам;
- `concurrency: staticgram-bot` — исключает параллельные запуски;
- Python 3.13, `pip install -r requirements.txt`, `python bot.py`;
- `BOT_RUN_SECONDS=270` — бот сам вызывает `dp.stop_polling()` и завершается до конца лимита.

GitHub может задерживать запланированные запуски на несколько минут — это нормально. Между запусками бот недоступен, но вся состояние хранится в PostgreSQL, поэтому данные не теряются.

## 2. Секреты репозитория

Settings → Secrets and variables → Actions:

- `BOT_TOKEN` — токен из @BotFather;
- `DATABASE_URL` — строка Supabase Transaction pooler.

`STATICGRAM_API_BASE=https://api.staticgram.top` задан прямо в workflow (не секрет).

Секреты можно обновить: **Edit** → новое значение → затем **Run workflow** для проверки.

## 3. База данных

`db.py` автоматически выбирает PostgreSQL, если задан `DATABASE_URL`, иначе локальный `bot.db` (SQLite). В `db.py` выставлен `prepare_threshold=None` — это нужно для Transaction pooler Supabase.

Строка подключения: Supabase → Project Settings → Database → Connection string → **Transaction pooler**. Если в строке есть `[YOUR-PASSWORD]`, замените её на пароль проекта.

Перенос исходной базы (уже выполнен, только при необходимости):

```powershell
$env:DATABASE_URL="postgresql://..."
.\venv\Scripts\python.exe migrate_sqlite_to_pg.py
```

ВНИМАНИЕ: повторный запуск миграции может перезаписать конфликтующие строки в PostgreSQL.

## 4. Локальный запуск

```powershell
copy .env.example .env
.\venv\Scripts\python.exe -m pip install -r requirements.txt
.\venv\Scripts\python.exe bot.py
```

Проверки:

```powershell
.\venv\Scripts\python.exe -m py_compile bot.py db.py config.py migrate_sqlite_to_pg.py
.\venv\Scripts\python.exe -c "import bot; print('IMPORT OK')"
```

Локально доступен health-сервер: `GET /` и `GET /health` возвращают `ok`. В GitHub Actions он поднимается, но наружу не торчит.

## 5. Проверка после запуска

1. Actions → последний run → зелёный статус; в логе есть `Бот запущен` и нет `BOT_TOKEN не задан` / ошибок БД.
2. `/start` отвечает.
3. Админ-панель открывается.
4. Выдача подписки пишется в лог-чат с кнопкой «Откатить».
5. Добавление админа работает.
6. Уведомления о подписке приходят.
7. После нового запуска данные на месте (в PostgreSQL).

## 6. Если нужно вернуться на Render

Render требует верификацию личности/карту даже для Free Blueprint. Если она пройдена: New → Blueprint → репозиторий `Flibb3rCat/staticgram-bot` → env vars `BOT_TOKEN`, `DATABASE_URL`. Файл `render.yaml` уже готов (Web Service, Python, `python bot.py`, health check `/`). Бесплатный сервис засыпает — нужен внешний пинг каждые 5–10 минут на `/`.

## Известные нюансы

- Supabase free может отвечать медленнее после простоя — это нормально.
- Старый токен, попадавший в чат, считается скомпрометированным: после проверки работы рекомендуется перевыпустить его в @BotFather и обновить secret + `.env`.
- Между запусками возможны короткие паузы в ответах бота — это плата за бесплатный план без карты.
