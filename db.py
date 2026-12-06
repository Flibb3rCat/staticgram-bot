# db.py
import os
import sqlite3
import json
import datetime
import math
import re
import time

DB_PATH = "bot.db"
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
USE_PG = bool(DATABASE_URL)

if USE_PG:
    try:
        import psycopg
    except ImportError as e:
        raise RuntimeError(
            "DATABASE_URL задан, но драйвер psycopg не установлен. "
            "Выполни: pip install 'psycopg[binary]'"
        ) from e


# Подписки хранятся с точным временем: "1 день" = 24 часа с момента выдачи.
# Формат без ':' — чтобы дату можно было передать в callback_data кнопки отката.
EXP_FORMAT = "%Y-%m-%d-%H%M%S"
# Всё, что выдаётся «навсегда», храним одной датой-маркером, а не +36500 дней.
FOREVER_EXPIRY = "9999-12-31-235959"


def format_expiry(value: datetime.datetime) -> str:
    return value.strftime(EXP_FORMAT)


def expiry_after_days(days: int) -> str:
    # Храним срок в UTC (сервер Actions живёт в UTC), а показываем пользователю МСК.
    if days >= 36500:
        return FOREVER_EXPIRY
    now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    return format_expiry(now_utc + datetime.timedelta(days=days))


def parse_expiry(value: str):
    """Читает и новый формат с временем, и старые записи вида 'YYYY-MM-DD'."""
    if not value:
        return None
    try:
        return datetime.datetime.strptime(value, EXP_FORMAT)
    except (TypeError, ValueError):
        pass
    try:
        # Старые подписки действовали до конца указанного дня.
        return datetime.datetime.strptime(value, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
    except (TypeError, ValueError):
        return None


def display_expiry(value: str) -> str:
    parsed = parse_expiry(value)
    if not parsed:
        return str(value)
    if parsed.year >= 2090:
        return "Бесконечно"
    # Старые записи вида «YYYY-MM-DD» уже были московской датой, новые хранятся в UTC.
    if not (isinstance(value, str) and len(value) == 10):
        parsed += datetime.timedelta(hours=3)
    return parsed.strftime("%d.%m.%Y %H:%M МСК")


def is_forever(value: str) -> bool:
    """«Навсегда» — это срок дальше 2090 года (тариф 36500 дней)."""
    parsed = parse_expiry(value)
    return bool(parsed and parsed.year >= 2090)


def utcnow() -> datetime.datetime:
    """Текущее время в UTC без tzinfo — в этом виде хранятся все сроки."""
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def effective_now_utc() -> datetime.datetime:
    """Время, по которому считаем остаток: при заморозке оно стоит на её старте."""
    if subscriptions_frozen():
        start = frozen_started_at()
        if start:
            return datetime.datetime.fromtimestamp(
                start, datetime.timezone.utc
            ).replace(tzinfo=None)
    return utcnow()


TIME_TYPE = "DOUBLE PRECISION" if USE_PG else "REAL"
PAYMENT_ID_COL = "id BIGSERIAL PRIMARY KEY" if USE_PG else "id INTEGER PRIMARY KEY AUTOINCREMENT"

# Supabase-пулер открывает соединение ~0.4 с. Если делать это на каждый
# запрос, весь event loop бота встаёт — кнопки отвечают через 5 секунд.
# Держим одно соединение и переподключаем только при обрыве.
_PG_CONN = None
# Пулер Supabase на этом канале стабильно рвёт соединение на 5-м запросе.
# Переподключаемся заранее после 4 запросов, чтобы не ловить обрыв.
_PG_QUERY_COUNT = 0

# Сетевые таймауты: если пулер перестал отвечать, соединение оборвётся само,
# а не зависнет навсегда и не заморозит весь event loop.
PG_KWARGS = dict(
    prepare_threshold=None,
    connect_timeout=10,
    autocommit=True,
    keepalives=1,
    keepalives_idle=30,
    keepalives_interval=10,
    keepalives_count=3,
    tcp_user_timeout=30000,
)


def _pg_connection():
    global _PG_CONN, _PG_QUERY_COUNT
    if _PG_CONN is None or _PG_CONN.closed:
        _PG_CONN = psycopg.connect(DATABASE_URL, **PG_KWARGS)
        # Жёсткий таймаут на запрос: лучше ошибка через 15 секунд, чем
        # зависший event loop на все 2 минуты серверного statement_timeout.
        try:
            init = _PG_CONN.cursor()
            init.execute("SET statement_timeout = 15000")
            init.close()
        except Exception:
            pass
        _PG_QUERY_COUNT = 1
    elif _PG_CONN.info.transaction_status == psycopg.pq.TransactionStatus.INERROR:
        _PG_CONN.rollback()
    return _PG_CONN


def _reset_pg_connection():
    global _PG_CONN, _PG_QUERY_COUNT
    if _PG_CONN is not None:
        try:
            _PG_CONN.close()
        except Exception:
            pass
    _PG_CONN = None
    _PG_QUERY_COUNT = 0


class _SharedCursor:
    """Курсор с автопереподключением, если пулер закрыл соединение."""

    def __init__(self):
        self._cur = _pg_connection().cursor()

    def execute(self, sql, params=None):
        global _PG_QUERY_COUNT
        for attempt in range(2):
            try:
                # Проактивно меняем соединение до «смертельного» 5-го запроса.
                if _PG_QUERY_COUNT >= 4:
                    _reset_pg_connection()
                    self._cur = _pg_connection().cursor()
                if params is None:
                    result = self._cur.execute(sql)
                else:
                    result = self._cur.execute(sql, params)
                _PG_QUERY_COUNT += 1
                return result
            except psycopg.OperationalError:
                if attempt:
                    raise
                _reset_pg_connection()
                self._cur = _pg_connection().cursor()

    def __getattr__(self, name):
        return getattr(self._cur, name)


class _SharedPgConnection:
    """Обёртка: close() ничего не закрывает, соединение общее для всех вызовов."""

    def cursor(self):
        return _SharedCursor()

    def commit(self):
        try:
            _pg_connection().commit()
        except psycopg.OperationalError:
            _reset_pg_connection()
            _pg_connection().commit()

    def rollback(self):
        try:
            _pg_connection().rollback()
        except psycopg.OperationalError:
            _reset_pg_connection()

    def close(self):
        pass


def _connect():
    if USE_PG:
        return _SharedPgConnection()
    return sqlite3.connect(DB_PATH)


def _q(sql: str) -> str:
    """SQLite использует ?, PostgreSQL — %s."""
    return sql.replace("?", "%s") if USE_PG else sql


def _exec(cursor, sql: str, params=None):
    sql = _q(sql)
    if params is None:
        return cursor.execute(sql)
    return cursor.execute(sql, params)


def init_db():
    """Создаёт и обновляет структуру. Устойчив к обрывам соединения пулера."""
    if USE_PG:
        def run(sql, fetch=False):
            last_error = None
            for attempt in range(4):
                conn = None
                try:
                    conn = psycopg.connect(DATABASE_URL, **PG_KWARGS)
                    cur = conn.cursor()
                    cur.execute(sql)
                    return cur.fetchall() if fetch else None
                except Exception as e:
                    last_error = e
                    time.sleep(0.5)
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
            raise last_error
    else:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()

        def run(sql, fetch=False):
            c.execute(sql)
            return c.fetchall() if fetch else None

    run(f"""
        CREATE TABLE IF NOT EXISTS events (
            chat_id      BIGINT PRIMARY KEY,
            active       INTEGER NOT NULL DEFAULT 1,
            hold_seconds INTEGER NOT NULL,
            event_text   TEXT,
            leader_id    BIGINT,
            leader_name  TEXT,
            deadline     {TIME_TYPE},
            notified     TEXT DEFAULT '[]',
            allowed_users TEXT DEFAULT '[]'
        )
    """)
    run("""
        CREATE TABLE IF NOT EXISTS known_groups (
            chat_id BIGINT PRIMARY KEY,
            title   TEXT
        )
    """)
    run("""
        CREATE TABLE IF NOT EXISTS subscriptions (
            user_id    BIGINT PRIMARY KEY,
            username   TEXT,
            expires_at TEXT,
            status     TEXT DEFAULT 'active'
        )
    """)
    run("""
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    run(f"""
        CREATE TABLE IF NOT EXISTS bot_fsm (
            key        TEXT PRIMARY KEY,
            state      TEXT,
            data       TEXT DEFAULT '{{}}',
            updated_at {TIME_TYPE}
        )
    """)
    run("""
        CREATE TABLE IF NOT EXISTS subscription_notifications (
            user_id BIGINT PRIMARY KEY,
            sent_3d INTEGER DEFAULT 0,
            sent_1d INTEGER DEFAULT 0,
            sent_expired INTEGER DEFAULT 0
        )
    """)
    run("""
        CREATE TABLE IF NOT EXISTS admins (
            user_id BIGINT PRIMARY KEY,
            username TEXT
        )
    """)
    run(f"""
        CREATE TABLE IF NOT EXISTS bot_users (
            user_id BIGINT PRIMARY KEY,
            username TEXT,
            last_seen {TIME_TYPE}
        )
    """)
    run(f"""
        CREATE TABLE IF NOT EXISTS payments (
            {PAYMENT_ID_COL},
            payer_id BIGINT NOT NULL,
            payer_username TEXT,
            recipient_id BIGINT,
            recipient_username TEXT,
            days INTEGER DEFAULT 0,
            stars INTEGER NOT NULL,
            kind TEXT DEFAULT 'sub',
            payload TEXT,
            created_at {TIME_TYPE} NOT NULL
        )
    """)
    # Подтягиваем уже известных пользователей из старых таблиц.
    for table in ("subscriptions", "admins"):
        run(
            f"INSERT INTO bot_users (user_id, username, last_seen) "
            f"SELECT user_id, username, {time.time()} FROM {table} WHERE TRUE "
            "ON CONFLICT(user_id) DO NOTHING"
        )
    # Миграция: новые поля для типов ивентов и отложенной публикации.
    # Должна идти ДО перехода на id: иначе SQLite не сможет скопировать
    # отсутствующие колонки в новую таблицу events.
    if USE_PG:
        existing = {row[0] for row in run(
            "SELECT column_name FROM information_schema.columns WHERE table_name='events'",
            fetch=True,
        ) or []}
    else:
        existing = {row[1] for row in run("PRAGMA table_info(events)", fetch=True) or []}
    for column, definition in (
        ("event_type", "TEXT DEFAULT 'bump'"),
        ("chance", "REAL DEFAULT 0"),
        ("creator_id", "BIGINT"),
        ("publish_at", TIME_TYPE),
        ("leader_since", TIME_TYPE),
        ("allowed_users", "TEXT DEFAULT '[]'"),
    ):
        if column not in existing:
            run(f"ALTER TABLE events ADD COLUMN {column} {definition}")

    # Миграция: один ивент на чат → несколько ивентов с числовыми ID.
    # ID нужен, чтобы «Мои ивенты» открывали именно тот ивент, который выбрал юзер.
    if USE_PG:
        event_cols = {row[0] for row in run(
            "SELECT column_name FROM information_schema.columns WHERE table_name='events'",
            fetch=True,
        ) or []}
        if "id" not in event_cols:
            run("ALTER TABLE events ADD COLUMN id BIGSERIAL")
            run("UPDATE events SET id = DEFAULT WHERE id IS NULL")
            for (name,) in run(
                "SELECT conname FROM pg_constraint "
                "WHERE conrelid='events'::regclass AND contype='p'",
                fetch=True,
            ) or []:
                run(f"ALTER TABLE events DROP CONSTRAINT {name}")
            run("ALTER TABLE events ALTER COLUMN id SET NOT NULL")
            run("ALTER TABLE events ADD PRIMARY KEY (id)")
    else:
        event_cols = {row[1] for row in run("PRAGMA table_info(events)", fetch=True) or []}
        if "id" not in event_cols:
            run(f"""
                CREATE TABLE events_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id BIGINT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    hold_seconds INTEGER NOT NULL,
                    event_text TEXT,
                    leader_id BIGINT,
                    leader_name TEXT,
                    deadline {TIME_TYPE},
                    notified TEXT DEFAULT '[]',
                    event_type TEXT DEFAULT 'bump',
                    chance REAL DEFAULT 0,
                    creator_id BIGINT,
                    publish_at {TIME_TYPE},
                    leader_since {TIME_TYPE},
                    allowed_users TEXT DEFAULT '[]'
                )
            """)
            run(
                "INSERT INTO events_new (chat_id, active, hold_seconds, event_text, "
                "leader_id, leader_name, deadline, notified, event_type, chance, "
                "creator_id, publish_at, leader_since, allowed_users) "
                "SELECT chat_id, active, hold_seconds, event_text, leader_id, leader_name, "
                "deadline, notified, event_type, chance, creator_id, publish_at, leader_since, "
                "allowed_users FROM events"
            )
            run("DROP TABLE events")
            run("ALTER TABLE events_new RENAME TO events")
    run("CREATE INDEX IF NOT EXISTS events_chat_active_idx ON events (chat_id, active, publish_at)")

    # REAL(float4) в PostgreSQL хранит время с точностью ~2 минуты — отсюда
    # «83 минуты» вместо 5. Переводим все временные поля в double precision,
    # но только один раз: ALTER TABLE берёт блокировку на всю таблицу.
    if USE_PG:
        types = {
            row[0]: row[1]
            for row in run(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_name='events'",
                fetch=True,
            ) or []
        }
        for column in ("deadline", "publish_at", "leader_since"):
            if types.get(column) != "double precision":
                run(f"ALTER TABLE events ALTER COLUMN {column} TYPE DOUBLE PRECISION")

    # Один раз перезапускаем отсчёт для активных лидеров, чтобы stale-deadline
    # от старого ивента не портил новое время. При каждом запуске сбрасывать
    # нельзя — иначе 5-минутный ивент никогда не завершится между запусками.
    flag = run("SELECT value FROM settings WHERE key='timer_v2'", fetch=True)
    if not flag:
        now = time.time()
        run(
            f"UPDATE events SET leader_since={now}, "
            f"deadline={now} + hold_seconds "
            "WHERE active=1 AND leader_id IS NOT NULL"
        )
        run("INSERT INTO settings (key, value) VALUES ('timer_v2', '1') "
            "ON CONFLICT(key) DO NOTHING")
    if not USE_PG:
        conn.commit()
        conn.close()


def get_setting(key):
    conn = _connect()
    c = conn.cursor()
    _exec(c, "SELECT value FROM settings WHERE key=?", (key,))
    row = c.fetchone()
    conn.close()
    return row[0] if row else None


def ping() -> float:
    """Быстрая проверка БД для /ping, в миллисекундах."""
    started = time.perf_counter()
    conn = _connect()
    try:
        c = conn.cursor()
        _exec(c, "SELECT 1")
        c.fetchone()
    finally:
        conn.close()
    return (time.perf_counter() - started) * 1000


def set_setting(key, value):
    conn = _connect()
    c = conn.cursor()
    _exec(c, "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    conn.commit()
    conn.close()


def fsm_get(key: str):
    """Состояние и данные диалога aiogram из БД (переживают перезапуск хоста)."""
    conn = _connect()
    try:
        c = conn.cursor()
        _exec(c, "SELECT state, data, updated_at FROM bot_fsm WHERE key=?", (key,))
        row = c.fetchone()
    finally:
        conn.close()
    if not row:
        return None, {}
    state, raw, updated_at = row
    # Брошенный черновик не должен перехватывать сообщения через сутки.
    if updated_at and time.time() - float(updated_at) > 6 * 3600:
        return None, {}
    try:
        data = json.loads(raw) if raw else {}
    except Exception:
        data = {}
    return state, (data if isinstance(data, dict) else {})


def fsm_set_state(key: str, state):
    conn = _connect()
    try:
        c = conn.cursor()
        _exec(c, """
            INSERT INTO bot_fsm (key, state, data, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                state=excluded.state,
                updated_at=excluded.updated_at
        """, (key, state, "{}", time.time()))
        conn.commit()
    finally:
        conn.close()


def fsm_set_data(key: str, data):
    raw = json.dumps(data or {}, ensure_ascii=False)
    conn = _connect()
    try:
        c = conn.cursor()
        _exec(c, """
            INSERT INTO bot_fsm (key, state, data, updated_at)
            VALUES (?, NULL, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                data=excluded.data,
                updated_at=excluded.updated_at
        """, (key, raw, time.time()))
        conn.commit()
    finally:
        conn.close()


def fsm_delete(key: str):
    conn = _connect()
    try:
        c = conn.cursor()
        _exec(c, "DELETE FROM bot_fsm WHERE key=?", (key,))
        conn.commit()
    finally:
        conn.close()


EVENT_COLUMNS = "id, chat_id, active, hold_seconds, event_text, leader_id, leader_name, deadline, notified, event_type, chance, creator_id, publish_at, leader_since, allowed_users"


def _norm_allowed_users(raw):
    """Нормализует allowed_users: id (\"12345\") или юзернейм без @ (\"nick\")."""
    if raw is None:
        return []
    try:
        arr = json.loads(raw) or []
    except Exception:
        return []
    if not isinstance(arr, list):
        return []
    out = []
    for x in arr:
        s = str(x).strip().lstrip("@").lower()
        if not s or s in out:
            continue
        out.append(s)
    return out


def _row_to_dict(row):
    if row is None: return None
    keys = ["id", "chat_id", "active", "hold_seconds", "event_text", "leader_id", "leader_name", "deadline", "notified", "event_type", "chance", "creator_id", "publish_at", "leader_since", "allowed_users"]
    d = dict(zip(keys, row))
    d["notified"] = json.loads(d["notified"] or "[]")
    d["event_type"] = d["event_type"] or "bump"
    d["chance"] = d["chance"] or 0
    d["allowed_users"] = _norm_allowed_users(d.get("allowed_users"))
    return d


def effective_deadline(event: dict):
    """Таймер всегда считается от момента смены лидера + заданная длительность."""
    if not event:
        return None
    since = event.get("leader_since")
    hold = int(event.get("hold_seconds") or 0)
    if since and hold > 0:
        return since + hold
    return event.get("deadline")


def remaining_seconds(event: dict) -> int:
    deadline = effective_deadline(event)
    if not deadline:
        return 0
    return max(0, int(deadline - time.time()))


def get_event(chat_id: int):
    """Активный (или ближайший запланированный) ивент чата. Для старых вызовов."""
    conn = _connect()
    c = conn.cursor()
    _exec(
        c,
        f"SELECT {EVENT_COLUMNS} FROM events WHERE chat_id=? "
        "ORDER BY active DESC, publish_at DESC, id DESC LIMIT 1",
        (chat_id,),
    )
    row = c.fetchone()
    conn.close()
    return _row_to_dict(row)


def get_event_by_id(event_id: int):
    conn = _connect()
    c = conn.cursor()
    _exec(c, f"SELECT {EVENT_COLUMNS} FROM events WHERE id=?", (event_id,))
    row = c.fetchone()
    conn.close()
    return _row_to_dict(row)


def get_events_for_chat(chat_id: int):
    conn = _connect()
    c = conn.cursor()
    _exec(c, f"SELECT {EVENT_COLUMNS} FROM events WHERE chat_id=? ORDER BY id DESC", (chat_id,))
    rows = c.fetchall()
    conn.close()
    return [_row_to_dict(r) for r in rows]


def get_active_events_for_chat(chat_id: int):
    conn = _connect()
    c = conn.cursor()
    _exec(c, f"SELECT {EVENT_COLUMNS} FROM events WHERE chat_id=? AND active=1", (chat_id,))
    rows = c.fetchall()
    conn.close()
    return [_row_to_dict(r) for r in rows]


def get_user_events(user_id: int, include_all: bool = False):
    """Только текущие и ещё не опубликованные запланированные ивенты."""
    now = time.time()
    conn = _connect()
    c = conn.cursor()
    live = "active=1 OR (publish_at IS NOT NULL AND publish_at > ?)"
    if include_all:
        _exec(
            c,
            f"SELECT {EVENT_COLUMNS} FROM events "
            f"WHERE ({live}) ORDER BY id DESC",
            (now,),
        )
    else:
        _exec(
            c,
            f"SELECT {EVENT_COLUMNS} FROM events "
            f"WHERE creator_id=? AND ({live}) ORDER BY id DESC",
            (user_id, now),
        )
    rows = c.fetchall()
    conn.close()
    return [_row_to_dict(r) for r in rows]


def find_event_by_type(chat_id: int, event_type: str):
    """Не даём создать второй активный ивент того же типа в том же чате."""
    conn = _connect()
    c = conn.cursor()
    _exec(
        c,
        f"SELECT {EVENT_COLUMNS} FROM events "
        "WHERE chat_id=? AND event_type=? AND (active=1 OR publish_at IS NOT NULL) "
        "ORDER BY id DESC LIMIT 1",
        (chat_id, event_type),
    )
    row = c.fetchone()
    conn.close()
    return _row_to_dict(row)


def get_all_active_events():
    conn = _connect()
    c = conn.cursor()
    _exec(c, f"SELECT {EVENT_COLUMNS} FROM events WHERE active=1")
    rows = c.fetchall()
    conn.close()
    return [_row_to_dict(r) for r in rows]


def get_all_events():
    conn = _connect()
    c = conn.cursor()
    _exec(c, f"SELECT {EVENT_COLUMNS} FROM events")
    rows = c.fetchall()
    conn.close()
    return [_row_to_dict(r) for r in rows]


def has_live_events() -> bool:
    """True if any event is active or scheduled to be published."""
    conn = _connect()
    c = conn.cursor()
    _exec(c, "SELECT 1 FROM events WHERE active=1 OR publish_at IS NOT NULL LIMIT 1")
    row = c.fetchone()
    conn.close()
    return row is not None


def get_scheduled_events():
    conn = _connect()
    c = conn.cursor()
    _exec(c, f"SELECT {EVENT_COLUMNS} FROM events WHERE active=0 AND publish_at IS NOT NULL")
    rows = c.fetchall()
    conn.close()
    return [_row_to_dict(r) for r in rows]


def upsert_event(chat_id: int, hold_seconds: int, event_text: str,
                 creator_id: int = None, event_type: str = "bump",
                 chance: float = 0, publish_at: float = None, allowed_users=None):
    """Создаёт новый ивент и возвращает его номер."""
    conn = _connect()
    c = conn.cursor()
    active = 0 if publish_at is not None else 1
    sql = """
        INSERT INTO events (chat_id, active, hold_seconds, event_text, leader_id, leader_name,
                            deadline, notified, event_type, chance, creator_id, publish_at, leader_since, allowed_users)
        VALUES (?, ?, ?, ?, NULL, NULL, NULL, '[]', ?, ?, ?, ?, NULL, ?)
    """
    if USE_PG:
        sql += " RETURNING id"
    _exec(c, sql, (chat_id, active, hold_seconds, event_text, event_type, chance, creator_id, publish_at, json.dumps(allowed_users) if allowed_users else "[]"))
    if USE_PG:
        event_id = c.fetchone()[0]
    else:
        event_id = c.lastrowid
    conn.commit()
    conn.close()
    return event_id


def _event_filter(chat_id=None, event_id=None):
    if event_id is not None:
        return "id=?", (event_id,)
    return "chat_id=?", (chat_id,)


def publish_event(chat_id: int, event_id: int = None):
    where, params = _event_filter(chat_id, event_id)
    conn = _connect()
    c = conn.cursor()
    _exec(c, f"UPDATE events SET active=1, publish_at=NULL WHERE {where}", params)
    conn.commit()
    conn.close()


def set_leader(chat_id: int, leader_id: int, leader_name: str, deadline: float,
               leader_since: float = None, event_id: int = None):
    where, params = _event_filter(chat_id, event_id)
    conn = _connect()
    c = conn.cursor()
    _exec(
        c,
        f"UPDATE events SET leader_id=?, leader_name=?, deadline=?, leader_since=?, notified='[]' WHERE {where}",
        (leader_id, leader_name, deadline, leader_since if leader_since is not None else time.time(), *params),
    )
    conn.commit()
    conn.close()


def mark_notified(chat_id: int, threshold: int, event_id: int = None):
    where, params = _event_filter(chat_id, event_id)
    conn = _connect()
    c = conn.cursor()
    _exec(c, f"SELECT notified FROM events WHERE {where}", params)
    row = c.fetchone()
    notified = json.loads(row[0] or "[]") if row else []
    if threshold not in notified: notified.append(threshold)
    _exec(c, f"UPDATE events SET notified=? WHERE {where}", (json.dumps(notified), *params))
    conn.commit()
    conn.close()


def record_gift_win(chat_id: int, user_id: int, event_id: int = None):
    """Считает каждую выдачу подарка, даже повторную тому же пользователю."""
    where, params = _event_filter(chat_id, event_id)
    conn = _connect()
    c = conn.cursor()
    _exec(c, f"SELECT notified FROM events WHERE {where}", params)
    row = c.fetchone()
    wins = json.loads(row[0] or "[]") if row else []
    wins.append(user_id)
    _exec(c, f"UPDATE events SET notified=? WHERE {where}", (json.dumps(wins), *params))
    conn.commit()
    conn.close()
    return len(wins)


def deactivate_event(chat_id: int, event_id: int = None):
    where, params = _event_filter(chat_id, event_id)
    conn = _connect()
    c = conn.cursor()
    _exec(
        c,
        f"UPDATE events SET active=0, leader_id=NULL, leader_name=NULL, deadline=NULL, "
        f"leader_since=NULL, notified='[]', publish_at=NULL WHERE {where}",
        params,
    )
    conn.commit()
    conn.close()


def deactivate_all_events():
    """Отменяет все активные и запланированные ивенты. Возвращает их количество."""
    conn = _connect()
    c = conn.cursor()
    _exec(
        c,
        "UPDATE events SET active=0, leader_id=NULL, leader_name=NULL, deadline=NULL, "
        "leader_since=NULL, notified='[]', publish_at=NULL "
        "WHERE active=1 OR publish_at IS NOT NULL",
    )
    count = c.rowcount if c.rowcount is not None and c.rowcount >= 0 else 0
    conn.commit()
    conn.close()
    return count


def add_known_group(chat_id: int, title: str):
    conn = _connect()
    c = conn.cursor()
    _exec(c, "INSERT INTO known_groups (chat_id, title) VALUES (?, ?) ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title", (chat_id, title))
    conn.commit()
    conn.close()


def get_known_groups():
    conn = _connect()
    c = conn.cursor()
    _exec(c, "SELECT chat_id, title FROM known_groups")
    rows = c.fetchall()
    conn.close()
    return rows


def set_subscription(user_id: int, username: str, expires_at: str, sub_type: str = "Premium"):
    conn = _connect()
    c = conn.cursor()
    _exec(c, """
        INSERT INTO subscriptions (user_id, username, expires_at, status) 
        VALUES (?, ?, ?, ?) 
        ON CONFLICT(user_id) DO UPDATE SET 
            username=excluded.username, 
            expires_at=excluded.expires_at, 
            status=excluded.status
    """, (user_id, username, expires_at, sub_type))
    conn.commit()
    conn.close()
    # Новая подписка = новый цикл: старые напоминания сбрасываем.
    reset_subscription_notifications(user_id)


def ensure_owner_subscription(user_id: int):
    """У владельца подписка должна быть реально бессрочной, а не «до 2026»."""
    sub = get_subscription(user_id)
    if sub and is_forever(sub[2]) and (sub[3] or "").lower() == "owner":
        return
    name = (sub[1] if sub else None) or "owner"
    set_subscription(user_id, name, FOREVER_EXPIRY, "Owner")


def reset_subscription_notifications(user_id: int):
    conn = _connect()
    c = conn.cursor()
    _exec(c, """
        INSERT INTO subscription_notifications (user_id, sent_3d, sent_1d, sent_expired)
        VALUES (?, 0, 0, 0)
        ON CONFLICT(user_id) DO UPDATE SET
            sent_3d=0, sent_1d=0, sent_expired=0
    """, (user_id,))
    conn.commit()
    conn.close()


def get_subscription_notifications(user_id: int):
    conn = _connect()
    c = conn.cursor()
    _exec(c, "SELECT sent_3d, sent_1d, sent_expired FROM subscription_notifications WHERE user_id=?", (user_id,))
    row = c.fetchone()
    conn.close()
    if not row:
        return {"3d": False, "1d": False, "expired": False}
    return {"3d": bool(row[0]), "1d": bool(row[1]), "expired": bool(row[2])}


def mark_subscription_notified(user_id: int, stage: str):
    column = {"3d": "sent_3d", "1d": "sent_1d", "expired": "sent_expired"}.get(stage)
    if not column:
        return
    conn = _connect()
    c = conn.cursor()
    if USE_PG:
        c.execute("INSERT INTO subscription_notifications (user_id) VALUES (%s) ON CONFLICT (user_id) DO NOTHING", (user_id,))
    else:
        c.execute("INSERT OR IGNORE INTO subscription_notifications (user_id) VALUES (?)", (user_id,))
    _exec(c, f"UPDATE subscription_notifications SET {column}=1 WHERE user_id=?", (user_id,))
    conn.commit()
    conn.close()


def get_user_access(user_id: int):
    """Запрос на входе в меню: подписка и админство одним запросом к БД."""
    conn = _connect()
    c = conn.cursor()
    _exec(
        c,
        "SELECT (SELECT expires_at FROM subscriptions WHERE user_id=?), "
        "EXISTS(SELECT 1 FROM admins WHERE user_id=?)",
        (user_id, user_id),
    )
    row = c.fetchone()
    conn.close()
    expires_at = row[0] if row else None
    admin = bool(row[1]) if row else False
    active = subscription_is_active(expires_at) if expires_at is not None else False
    frozen = subscriptions_frozen() if expires_at is not None else False
    return {
        "is_admin": admin,
        "has_sub": active,
        "ever": expires_at is not None,
        "expires_at": expires_at,
        "frozen": frozen,
    }


def get_subscription(user_id: int):
    conn = _connect()
    c = conn.cursor()
    _exec(c, "SELECT user_id, username, expires_at, status FROM subscriptions WHERE user_id=?", (user_id,))
    row = c.fetchone()
    conn.close()
    return row


def get_all_subscriptions():
    conn = _connect()
    c = conn.cursor()
    _exec(c, "SELECT user_id, username, expires_at, status FROM subscriptions")
    rows = c.fetchall()
    conn.close()
    return rows


def record_payment(payer_id: int, payer_username: str, recipient_id: int,
                   recipient_username: str, days: int, stars: int,
                   kind: str = "sub", payload: str = None):
    """Учитываем каждую успешную оплату: покупку подписки или донат."""
    conn = _connect()
    c = conn.cursor()
    _exec(
        c,
        "INSERT INTO payments (payer_id, payer_username, recipient_id, "
        "recipient_username, days, stars, kind, payload, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            payer_id, payer_username, recipient_id, recipient_username,
            days, stars, kind, payload, time.time(),
        ),
    )
    conn.commit()
    conn.close()


def get_payment_stats():
    """Всего оплат, звёзд и отдельно по покупкам подписок."""
    conn = _connect()
    c = conn.cursor()
    _exec(
        c,
        "SELECT COUNT(*), COALESCE(SUM(stars), 0), "
        "COALESCE(SUM(CASE WHEN kind='sub' THEN 1 ELSE 0 END), 0), "
        "COALESCE(SUM(CASE WHEN kind='sub' THEN stars ELSE 0 END), 0) "
        "FROM payments",
    )
    row = c.fetchone() or (0, 0, 0, 0)
    conn.close()
    return {
        "payments": int(row[0]),
        "stars": int(row[1]),
        "sub_payments": int(row[2]),
        "sub_stars": int(row[3]),
    }


def get_payer_stats(limit: int = 15):
    """Кто платил: ID, имя, число оплат, звёзды, купленные дни."""
    conn = _connect()
    c = conn.cursor()
    _exec(
        c,
        "SELECT payer_id, payer_username, COUNT(*), SUM(stars), "
        "COALESCE(SUM(CASE WHEN kind='sub' THEN days ELSE 0 END), 0) "
        "FROM payments GROUP BY payer_id, payer_username "
        "ORDER BY SUM(stars) DESC LIMIT ?",
        (limit,),
    )
    rows = c.fetchall()
    conn.close()
    return rows


def get_recipient_purchase_days():
    """Кому куплена подписка: сколько дней и сколько покупок."""
    conn = _connect()
    c = conn.cursor()
    _exec(
        c,
        "SELECT recipient_id, recipient_username, SUM(days), COUNT(*) "
        "FROM payments WHERE kind='sub' "
        "GROUP BY recipient_id, recipient_username ORDER BY SUM(days) DESC",
    )
    rows = c.fetchall()
    conn.close()
    return rows


def add_admin(user_id: int, username: str):
    conn = _connect()
    c = conn.cursor()
    _exec(c, """
        INSERT INTO admins (user_id, username) VALUES (?, ?)
        ON CONFLICT(user_id) DO UPDATE SET username=excluded.username
    """, (user_id, username))
    conn.commit()
    conn.close()


def is_admin(user_id: int) -> bool:
    conn = _connect()
    c = conn.cursor()
    _exec(c, "SELECT 1 FROM admins WHERE user_id=?", (user_id,))
    row = c.fetchone()
    conn.close()
    return row is not None


def get_admins():
    conn = _connect()
    c = conn.cursor()
    _exec(c, "SELECT user_id, username FROM admins")
    rows = c.fetchall()
    conn.close()
    return rows


def register_user(user_id: int, username: str = None):
    """Запоминаем пользователя, чтобы админ мог разослать ему уведомление."""
    conn = _connect()
    c = conn.cursor()
    _exec(
        c,
        "INSERT INTO bot_users (user_id, username, last_seen) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, last_seen=excluded.last_seen",
        (user_id, username, time.time()),
    )
    # Подписка привязана к ID; юзернейм обновляем только для отображения.
    if username:
        _exec(c, "UPDATE subscriptions SET username=? WHERE user_id=?", (username, user_id))
    conn.commit()
    conn.close()


def get_all_bot_users():
    conn = _connect()
    c = conn.cursor()
    _exec(c, "SELECT user_id, username FROM bot_users ORDER BY last_seen DESC")
    rows = c.fetchall()
    conn.close()
    return rows


def find_user_by_identity(raw: str):
    """Ищет ID по юзернейму/ID только в базе бота — без вызовов Telegram API."""
    raw = (raw or "").strip()
    uname = raw.lstrip("@").lower()
    if re.fullmatch(r"\d{1,15}", raw):
        uid = int(raw)
        name = None
        for table in ("bot_users", "subscriptions", "admins"):
            conn = _connect()
            c = conn.cursor()
            _exec(c, f"SELECT username FROM {table} WHERE user_id=?", (uid,))
            row = c.fetchone()
            conn.close()
            if row and row[0]:
                name = row[0]
                break
        return uid, name or str(uid)

    if not re.fullmatch(r"[A-Za-z0-9_]{2,32}", uname):
        raise ValueError("Некорректный юзернейм: латиница, цифры и _, от 2 до 32 символов.")

    for table in ("bot_users", "subscriptions", "admins"):
        conn = _connect()
        c = conn.cursor()
        _exec(c, f"SELECT user_id, username FROM {table} WHERE lower(username)=lower(?)", (uname,))
        row = c.fetchone()
        conn.close()
        if row:
            return row[0], row[1] or uname
    raise ValueError(
        "Пользователь не найден в базе бота. Попроси его сначала написать боту /start, "
        "затем повтори операцию."
    )


def remove_subscription(user_id: int):
    conn = _connect()
    c = conn.cursor()
    _exec(c, "DELETE FROM subscriptions WHERE user_id=?", (user_id,))
    deleted = c.rowcount
    _exec(c, "DELETE FROM subscription_notifications WHERE user_id=?", (user_id,))
    conn.commit()
    conn.close()
    return deleted


def remove_subscription_by_username(username: str):
    conn = _connect()
    c = conn.cursor()
    uname = username.lstrip("@")
    _exec(c, "SELECT user_id FROM subscriptions WHERE lower(username)=lower(?)", (uname,))
    ids = [row[0] for row in c.fetchall()]
    _exec(c, "DELETE FROM subscriptions WHERE lower(username)=lower(?)", (uname,))
    deleted = c.rowcount
    for uid in ids:
        _exec(c, "DELETE FROM subscription_notifications WHERE user_id=?", (uid,))
    conn.commit()
    conn.close()
    return deleted


def remove_all_subscriptions():
    conn = _connect()
    c = conn.cursor()
    _exec(c, "DELETE FROM subscriptions")
    deleted = c.rowcount
    _exec(c, "DELETE FROM subscription_notifications")
    conn.commit()
    conn.close()
    return deleted


def subscriptions_frozen() -> bool:
    return get_setting("subs_frozen") == "1"


def frozen_started_at() -> float:
    try:
        return float(get_setting("subs_frozen_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def subscription_is_active(expires_at: str, frozen: bool = None,
                           frozen_at: float = None) -> bool:
    """Учитывает заморозку: срок, истёкший до её начала, не становится активным."""
    parsed = parse_expiry(expires_at)
    if not parsed:
        return False
    now_utc = utcnow()
    if frozen is None:
        frozen = subscriptions_frozen()
    if frozen:
        start = frozen_at if frozen_at is not None else frozen_started_at()
        if start:
            start_utc = datetime.datetime.fromtimestamp(
                start, datetime.timezone.utc
            ).replace(tzinfo=None)
            return parsed > start_utc
        return True
    return now_utc <= parsed


def freeze_all_subscriptions() -> int:
    """Заморозка без потери дат: просто запоминаем момент и не даём срокам истекать."""
    if subscriptions_frozen():
        return len(get_all_subscriptions())
    subs = get_all_subscriptions()
    set_setting("subs_frozen", "1")
    set_setting("subs_frozen_at", str(time.time()))
    return len(subs)


def unfreeze_all_subscriptions() -> int:
    """Разморозка: добавляем к каждому сроку время, что подписки были заморожены."""
    if not subscriptions_frozen():
        return 0
    frozen_at = frozen_started_at()
    elapsed = max(0, time.time() - frozen_at) if frozen_at else 0
    start_utc = (
        datetime.datetime.fromtimestamp(frozen_at, datetime.timezone.utc).replace(tzinfo=None)
        if frozen_at else None
    )

    subs = get_all_subscriptions()
    for uid, uname, exp, status in subs:
        if is_forever(exp):
            continue
        parsed = parse_expiry(exp)
        if not parsed:
            continue
        # Просроченные до заморозки подписки не «оживают» задним числом.
        if start_utc and parsed <= start_utc:
            continue
        new_exp = format_expiry(parsed + datetime.timedelta(seconds=elapsed))
        set_subscription(uid, uname, new_exp, status)

    set_setting("subs_frozen", "0")
    set_setting("subs_frozen_at", "")
    return len(subs)


def change_subscription_time(user_id: int, delta_days: int, username: str = None):
    """Изменяет оставшееся время подписки на delta_days. Возвращает новую дату или None."""
    if not delta_days:
        sub = get_subscription(user_id)
        return sub[2] if sub else None

    today = utcnow().date()
    sub = get_subscription(user_id)
    if not sub:
        if delta_days < 0:
            return None
        new_str = expiry_after_days(delta_days)
        set_subscription(user_id, username or str(user_id), new_str, "Premium")
        return new_str

    current = parse_expiry(sub[2]) or utcnow()
    if current.date() < today:
        current = datetime.datetime.combine(today, current.time())

    new_exp = current + datetime.timedelta(days=delta_days)
    if new_exp.date() < today:
        remove_subscription(user_id)
        return None

    new_str = format_expiry(new_exp)
    conn = _connect()
    c = conn.cursor()
    _exec(c, "UPDATE subscriptions SET expires_at=? WHERE user_id=?", (new_str, user_id))
    conn.commit()
    conn.close()
    # Дата изменилась — напоминания должны считаться заново.
    reset_subscription_notifications(user_id)
    return new_str


def get_subscription_time_left(user_id: int):
    sub = get_subscription(user_id)
    if not sub:
        return 0, 0
    exp_date = parse_expiry(sub[2])
    if not exp_date:
        return 0, 0
    # При заморозке остаток не должен уменьшаться: считаем от её начала.
    now = effective_now_utc()
    if now > exp_date:
        return 0, 0

    # Округляем вверх до часа: сразу после выдачи "1 день" выглядит как 1 день 0 часов,
    # а не как 0 дней 23 часа из-за прошедших секунд.
    hours_total = math.ceil((exp_date - now).total_seconds() / 3600)
    return divmod(hours_total, 24)
