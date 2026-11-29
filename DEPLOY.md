# Деплой бота на Render + PostgreSQL

Схема: **Render free Web Service** + **Supabase PostgreSQL**. Бот работает через long polling, поэтому серверу не нужен домен или вебхук — нужен только живой процесс и доступ в интернет.

## Текущее состояние

- Проект Supabase `staticgram` создан (организация `Flibb3rCat`, регион Europe), Free-план.
- Строка `DATABASE_URL` записана в локальный `.env` (файл не коммитится).
- База `bot.db` перенесена в PostgreSQL: все таблицы и строки совпадают с локальной базой.
- ID в схеме используют `BIGINT` — обычный `INTEGER` не вмещает Telegram ID.
- Новый токен от @BotFather записан в `.env`.
- Приватный GitHub-репозиторий создан: `https://github.com/Flibb3rCat/staticgram-bot`.
- В репозиторий не попали `.env`, `bot.db`, бэкапы и `venv/`.
- **Осталось:** авторизоваться в Render (требуется hCaptcha — только в браузере пользователя) и создать Web Service из `render.yaml`.

## 1. Важно: токен

Старый токен был захардкожен в коде и попадал в переписку. Перед выкладкой:

1. Создайте нового бота или сбросьте токен через **@BotFather → /token**.
2. Никуда не вставляйте токен в код.
3. Передайте его только через переменную окружения `BOT_TOKEN`.

## 2. Локальная подготовка

```powershell
copy .env.example .env
```

Заполните `.env`:

```env
BOT_TOKEN=токен_от_BotFather
DATABASE_URL=postgresql://...
STATICGRAM_API_BASE=https://api.staticgram.top
PORT=8080
```

Установка зависимостей:

```powershell
.\venv\Scripts\python.exe -m pip install -r requirements.txt
```

Проверка:

```powershell
.\venv\Scripts\python.exe -m py_compile bot.py db.py config.py migrate_sqlite_to_pg.py
.\venv\Scripts\python.exe -c "import bot; print('IMPORT OK')"
```

## 3. База данных

Создайте бесплатный PostgreSQL:

- **Supabase**: Project → Settings → Database → Connection string → **Transaction pooler** (или Session pooler).
- **Neon**: Console → кнопка **Connect** → **Connection string** → **Pooled connection**.

Скопируйте строку вида:

```text
postgresql://user:password@host:5432/dbname
```

Важно:

- в строке может быть плейсхолдер `[YOUR-PASSWORD]` — замените его на пароль, который задавали при создании проекта;
- если строка содержит `?sslmode=require` — оставьте как есть;
- `prepare_threshold=None` уже выставлен в `db.py`, поэтому Transaction pooler Supabase работает без ошибок.

Если `DATABASE_URL` задан, `db.py` автоматически работает с PostgreSQL. Если не задан — с локальным `bot.db`.

## 4. Перенос текущей базы

Сделайте бэкап `bot.db`, затем запустите:

```powershell
$env:DATABASE_URL="postgresql://..."
.\venv\Scripts\python.exe migrate_sqlite_to_pg.py
```

Скрипт создаст таблицы и перенесёт:

- подписки;
- добавленных админов;
- `settings` (в том числе `log_chat_id`);
- известные группы;
- ивенты;
- состояния уведомлений о подписке.

ВНИМАНИЕ: при повторном запуске локальный `bot.db` перезапишет конфликтующие строки в PostgreSQL. После успешной миграции не запускайте скрипт снова без необходимости.

## 5. GitHub

Создайте приватный репозиторий и залейте туда файлы проекта.

НЕ загружайте:

- `.env`
- `bot.db`
- `.venv/`
- `__pycache__/`

Эти пути уже добавлены в `.gitignore`.

## 6. Render

Способ через Blueprint:

1. New → Blueprint.
2. Подключите GitHub-репозиторий.
3. Render найдёт `render.yaml`.
4. Заполните env vars:
   - `BOT_TOKEN` — новый токен;
   - `DATABASE_URL` — строка подключения.
5. Create resources.

Или вручную:

1. New → Web Service → Python.
2. Build Command: `pip install -r requirements.txt`
3. Start Command: `python bot.py`
4. Переменные окружения те же две.
5. Health Check Path: `/`

Сервис отвечает `200 OK` на `/` и `/health`.

## 7. Защита от сна Render

Бесплатный Render засыпает без входящих запросов. Заведите бесплатный пинг:

- <https://cron-job.org> — GET раз в 5–10 минут на `https://<service>.onrender.com/`
- или UptimeRobot — HTTP(s) мониторинг с тем же интервалом.

## 8. Проверка после деплоя

1. В логах Render нет `BOT_TOKEN не задан` и ошибок подключения к БД.
2. `/start` отвечает.
3. Админ-панель открывается.
4. Выдача подписки пишется в лог-чат с кнопкой «Откатить».
5. Добавление админа работает.
6. Уведомления о подписке приходят.
7. После рестарта Render база не пустая.

## Известные нюансы

- После сна Render polling подхватится автоматически, но пропущенные пороги таймера не восстановятся задним числом.
- Supabase/Neon free могут отвечать медленнее после простоя — это нормально.
- Старый токен нужно считать скомпрометированным.
