# Деплой бота

Бот работает через long polling, поэтому публичный адрес или вебхук не нужен — только постоянно запущенный процесс с доступом в интернет. База данных всегда в Supabase PostgreSQL (`DATABASE_URL`).

## Текущий хостинг: локальный ПК (активно)

Fly.io без карты **не держит бота дольше 5 минут**: 5 декабря 2026 машина `80ee54df514448` приложения `besteventbot` (новый аккаунт `nofeks.org@gmail.com`) остановилась с сообщением `Trial machine stopping. To run for longer than 5m0s, add a credit card`. Поэтому основной хостинг — этот ПК; Fly-приложение оставлено остановленным как запасной вариант (включится только после привязки карты).

- Запуск: `run_bot.ps1` в корне проекта. Скрипт держит ровно один процесс и перезапускает его при падении или зависании (watchdog по health).
- Автозапуск: планировщик Windows, задача `StaticGramBot` (триггер «при входе пользователя»). Проверка: `Get-ScheduledTask -TaskName StaticGramBot`.
- Вручную: `Start-ScheduledTask -TaskName StaticGramBot` / `Stop-ScheduledTask -TaskName StaticGramBot` (и завершить `python.exe` с `bot.py`).
- Логи: `logs\bot_*.out.log`, `logs\bot_*.err.log`, `logs\loop.log`. Health-check: `http://127.0.0.1:8080/health` → `200 OK`.
- Питание: при работе от сети отключены сон и гибернация (`powercfg /change standby-timeout-ac 0`, `hibernate-timeout-ac 0`), поэтому бот работает круглосуточно, пока ПК включён.
- База данных не меняется: всё в Supabase (`DATABASE_URL`), поэтому подписки, ивенты и статистика сохраняются при любой смене хостинга.
- Ограничение: при выключенном ПК бот не работает — нужен внешний хостинг.
- GitHub Actions **отключён** (`disabled_manually`), Fly-машина остановлена — второй копии нет, `TelegramConflictError` не возникает.

### Fly.io (запасной, сейчас остановлен)

- Приложение: `besteventbot`, регион `ams`, аккаунт `nofeks.org@gmail.com` (организация `LALLALLALZLXV`).
- Секреты заданы: `BOT_TOKEN`, `DATABASE_URL`, `STATICGRAM_API_BASE`, `PORT=8080`.
- Деплой: `fly deploy --app besteventbot --ha=false --depot=false` (Depot-builder иногда падает с TLS-таймаутом, резервный remote builder работает).
- Без карты Fly останавливает машину через 5 минут. После привязки карты запуск: `fly machine start 80ee54df514448 --app besteventbot`.
- **Перед запуском Fly обязательно остановить локального бота** (`Stop-ScheduledTask -TaskName StaticGramBot` + завершить `python.exe` с `bot.py`), иначе два поллера дадут `409 Conflict`.

Ниже сохранена историческая схема на GitHub Actions (сейчас выключена).

## Текущее состояние

- Проект Supabase `staticgram` создан (организация `Flibb3rCat`, регион Europe), Free-план.
- `DATABASE_URL` записан в локальный `.env` и в **Secrets → Actions** репозитория; в код не попадал.
- База `bot.db` перенесена в PostgreSQL: все таблицы и строки совпадают с локальной базой.
- ID в схеме используют `BIGINT` — обычный `INTEGER` не вмещает Telegram ID.
- Новый токен записан в `.env` и в **Secrets → Actions** (`BOT_TOKEN`), в код не попадал.
- Репозиторий: `https://github.com/Flibb3rCat/staticgram-bot` (публичный; секретов в файлах нет).
- Workflow `.github/workflows/bot.yml`: запуск по `workflow_dispatch`, `concurrency` не допускает параллельных копий.
- Каждый запуск работает ~270 секунд (`BOT_RUN_SECONDS`), затем корректно останавливает polling.
- В конце успешного запуска workflow сам ставит следующий (`Queue next run`), поэтому паузы между окнами минимальны. Supabase Cron остаётся страховкой.
- **Если бот перестал отвечать на `/start`:** проверьте `gh run list`; если новых запусков нет — обновите токен диспетчера: `.\venv\Scripts\python.exe update_dispatch_token.py`.
- Перед сменой хостинга сделайте бэкап базы: `.\venv\Scripts\python.exe backup_db.py` (файл появится в `backups/`, в git не попадает).
- **Supabase Cron (`pg_cron` + `pg_net` + `http`) каждую минуту проверяет GitHub API и запускает workflow, только если активных раннов нет.** Проверено: задание `staticgram-bot-dispatch` активно (`* * * * *`), dispatch возвращает HTTP 204, ранны зелёные, очереди не накапливаются.
- Встроенный `on.schedule` в workflow оставлен как запасной, но GitHub не доставлял эти события вовремя — основным считается Supabase Cron.
- Render не используется: при создании Blueprint он запросил привязку карты/верификацию личности.

## 1. Как это работает

1. `pg_cron` в Supabase каждую минуту выполняет `public.dispatch_bot_workflow()`.
2. Функция через расширение `http` делает `GET .../actions/runs?per_page=30` и считает активными статусы `queued`, `in_progress`, `pending`, `requested`, `waiting`. Если активных запусков нет, через `pg_net` делает `POST .../actions/workflows/434702321/dispatches` с заголовком `Authorization: Bearer <токен GitHub CLI>` и телом `{"ref":"main"}`. Важно: `extensions.http_get(url, jsonb)` воспринимает jsonb как параметры запроса, а не как заголовки — поэтому проверка активных раннов использует низкоуровневый `extensions.http()` с массивом `http_header`. Иначе GitHub отдаёт 403 (лимит для анонимного IP) и новые запуски не создаются. Параметр `status` в GitHub API принимает только одно значение, поэтому статусы фильтруются по JSON-ответу.
3. GitHub запускает workflow `StaticGram bot` (событие `workflow_dispatch`). Проверка активных раннов не даёт образоваться очереди.
4. Workflow ставит Python 3.13, `pip install -r requirements.txt`, выполняет `python bot.py`.
5. Бот подключается к PostgreSQL и long-polling к Telegram, через 270 секунд сам останавливается (`dp.stop_polling()`).
6. `concurrency` ставит новые запуски в очередь, если предыдущий ещё идёт — параллельных копий не бывает.

Между запусками возможны короткие паузы в ответах бота. Все данные хранятся в PostgreSQL, поэтому ничего не теряется.

## 2. Секреты и токены

### GitHub Secrets (Settings → Secrets and variables → Actions)

- `BOT_TOKEN` — токен из @BotFather;
- `DATABASE_URL` — строка Supabase Transaction pooler.

`STATICGRAM_API_BASE=https://api.staticgram.top` задан прямо в workflow (не секрет).

### Supabase

В таблице `public.bot_dispatch_secret` (одна строка) лежит OAuth-токен GitHub CLI, который нужен `pg_cron` для вызова GitHub API. Таблица закрыта от `anon`/`authenticated`, функция `public.dispatch_bot_workflow()` создана с `security definer`. Полная SQL-настройка сохранена в `supabase_dispatch.sql`.

Если токен GitHub CLI сменился (например, после перелогина), обновите его локально:

```powershell
.\venv\Scripts\python.exe update_dispatch_token.py
```

Скрипт берёт токен из `gh auth token` и `DATABASE_URL` из `.env`; секреты никуда не выводятся.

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

1. Supabase → SQL Editor: `select jobid, jobname, schedule, active from cron.job where jobname = 'staticgram-bot-dispatch';` → активно, `* * * * *`.
2. GitHub → Actions → последний run зелёный; в логе `Бот запущен`, `Run polling for bot @besteventbot`, `Polling stopped`, нет ошибок БД.
3. `/start` отвечает.
4. Админ-панель открывается.
5. Выдача подписки пишется в лог-чат с кнопкой «Откатить».
6. Добавление админа работает.
7. Уведомления о подписке приходят.
8. После нового запуска данные на месте (в PostgreSQL).

## 6. Если нужно вернуться на Render

Render требует верификацию личности/карту даже для Free Blueprint. Если она пройдена: New → Blueprint → репозиторий `Flibb3rCat/staticgram-bot` → env vars `BOT_TOKEN`, `DATABASE_URL`. Файл `render.yaml` уже готов (Web Service, Python, `python bot.py`, health check `/`). Бесплатный сервис засыпает — нужен внешний пинг каждые 5–10 минут на `/`.

## Известные нюансы

- Supabase free может отвечать медленнее после простоя — это нормально.
- Старый токен, попадавший в чат, считается скомпрометированным: после проверки работы рекомендуется перевыпустить его в @BotFather и обновить secret + `.env`.
- Между запусками возможны короткие паузы в ответах бота — это плата за бесплатный план без карты.
- После простоя Telegram присылает накопленные сообщения пачкой; бот может упереться в `flood control`. В `bot.py` есть обработчик `@dp.error()`, который ждёт `retry_after` и повторяет запрос, поэтому ответы не теряются.
- Подписки выдаются ровно на 24 часа с момента выдачи (`db.expiry_after_days`), время хранится в UTC и показывается как `ДД.ММ.ГГГГ ЧЧ:ММ UTC`. Старые записи вида `YYYY-MM-DD` продолжают действовать до 23:59 этого дня — `db.parse_expiry` их понимает.

## Хостинг на Fly Sprites (текущий режим, без карты)

- Спрайт `besteventbot` в организации `LALLALLALZLXV`, URL `https://besteventbot-b7hpo.sprites.app`, публичный `url-auth: public`.
- Бот работает в **режиме webhook** (`WEBHOOK_URL`, `WEBHOOK_PATH` в `.env` спрайта): StaticGram сам будит спрайт запросом; простаивающий спрайт не тарифицируется, поэтому это единственный устойчивый бесплатный вариант без карты.
- Секрет пути webhook хранится только в `.env` спрайта и в локальном `.env`; в репозиторий не попадает.
- `WEBHOOK_URL` не задан → бот автоматически работает через long polling, как раньше (локальный запуск).
- Пока есть активные или запланированные ивенты, `sprite_hold_loop()` держит спрайт через Tasks API (`PUT /v1/tasks/bot`, продление каждые 10 с), чтобы `timer_loop()` успел опубликовать ивенты. Когда живых ивентов нет, задача снимается и спрайт снова засыпает.
- `db.has_live_events()` — проверка «есть ли активные/запланированные ивенты».
- Служба внутри спрайта: `sprite-env services get bot` (cmd `/.sprite/bin/python3`, args `bot.py`, dir `/home/sprite/besteventbot`, http_port 8080, лог `/.sprite/logs/services/bot.log`).
- Перезапуск: `sprite-env services restart bot --no-stream`; health: `curl http://127.0.0.1:8080/health` → `OK`.
- Управление спрайтом извне — через Fly MCP (`https://mcp.fly.io`) или дашборд `https://fly.io/dashboard/lallallalzlxv/sprites/besteventbot`; прямой `api.sprites.dev` с домашней сети блокируется.
- Локальная задача `StaticGramBot` **выключена**, Fly Machines приложение `besteventbot` остановлено. Одновременно должен работать только один поллер/webhook, иначе `409 Conflict`.

