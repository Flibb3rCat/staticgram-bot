# migrate_sqlite_to_pg.py
"""
Одноразовый перенос локального bot.db в PostgreSQL.

Запуск:
    set DATABASE_URL=postgresql://...
    python migrate_sqlite_to_pg.py

Или на Linux/macOS:
    DATABASE_URL=postgresql://... python migrate_sqlite_to_pg.py

По умолчанию источник — локальный bot.db. Другой файл можно задать через SQLITE_DB_PATH.
ВНИМАНИЕ: при повторном запуске данные локального bot.db перезапишут конфликтующие строки в базе.
"""
import os
import sqlite3

SQLITE_PATH = os.getenv("SQLITE_DB_PATH", "bot.db")
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

if not DATABASE_URL:
    raise SystemExit("[ERR] DATABASE_URL не задан. Укажи строку подключения к PostgreSQL.")

if not os.path.exists(SQLITE_PATH):
    raise SystemExit(f"[ERR] Не найден файл базы: {SQLITE_PATH}")

# db.py должен сразу работать с Postgres.
os.environ["DATABASE_URL"] = DATABASE_URL

import db  # noqa: E402
import psycopg  # noqa: E402

EVENT_COLUMNS = [
    "chat_id", "active", "hold_seconds", "event_text", "leader_id",
    "leader_name", "deadline", "notified", "event_type", "chance",
    "creator_id", "publish_at",
]

EVENT_DEFAULTS = {
    "active": 1,
    "hold_seconds": 0,
    "notified": "[]",
    "event_type": "bump",
    "chance": 0,
}

TABLES = {
    "settings": (["key", "value"], "key"),
    "known_groups": (["chat_id", "title"], "chat_id"),
    "subscriptions": (["user_id", "username", "expires_at", "status"], "user_id"),
    "subscription_notifications": (
        ["user_id", "sent_3d", "sent_1d", "sent_expired"], "user_id"
    ),
    "admins": (["user_id", "username"], "user_id"),
    "events": (EVENT_COLUMNS, "chat_id"),
}


def source_tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def source_columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def read_rows(src, table, columns):
    if table not in source_tables(src):
        return []

    available = source_columns(src, table)
    use = [c for c in columns if c in available]
    if not use:
        return []

    query = f"SELECT {', '.join(use)} FROM {table}"
    rows = []
    for row in src.execute(query).fetchall():
        values = dict(zip(use, row))
        if table == "events":
            cleaned = []
            for column in columns:
                value = values.get(column, EVENT_DEFAULTS.get(column))
                if value is None:
                    value = EVENT_DEFAULTS.get(column)
                cleaned.append(value)
            rows.append(tuple(cleaned))
        else:
            rows.append(tuple(values.get(c) for c in columns))
    return rows


def upsert_rows(conn, table, columns, primary_key, rows):
    if not rows:
        return 0

    col_sql = ", ".join(columns)
    placeholders = ", ".join(["%s"] * len(columns))
    updates = ", ".join(f"{c}=excluded.{c}" for c in columns if c != primary_key)
    sql = (
        f"INSERT INTO {table} ({col_sql}) VALUES ({placeholders}) "
        f"ON CONFLICT ({primary_key}) DO UPDATE SET {updates}"
    )
    with conn.cursor() as cur:
        for row in rows:
            cur.execute(sql, row)
    return len(rows)


def ensure_schema():
    """Структура уже может быть создана — не создаём её повторно без нужды."""
    required = {
        "events", "known_groups", "subscriptions", "settings",
        "subscription_notifications", "admins",
    }
    with psycopg.connect(DATABASE_URL, prepare_threshold=None, autocommit=True) as c:
        existing = {r[0] for r in c.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname='public'"
        )}
    if required.issubset(existing):
        print("Структура уже есть, пропускаю создание.")
        return
    for attempt in range(3):
        try:
            db.init_db()
            return
        except Exception as e:
            print(f"init_db попытка {attempt + 1}: {str(e)[:100]}")
    raise RuntimeError("Не удалось создать структуру в PostgreSQL")


def main():
    print(f"Источник SQLite: {SQLITE_PATH}")
    print("Создаю структуру в PostgreSQL...")
    ensure_schema()

    src = sqlite3.connect(SQLITE_PATH)
    src.row_factory = None

    try:
        for table, (columns, primary_key) in TABLES.items():
            rows = read_rows(src, table, columns)
            if not rows:
                print(f"  {table}: 0 строк")
                continue
            for attempt in range(4):
                try:
                    with psycopg.connect(DATABASE_URL, prepare_threshold=None, autocommit=True) as dst:
                        count = upsert_rows(dst, table, columns, primary_key, rows)
                    print(f"  {table}: {count} строк")
                    break
                except Exception as e:
                    print(f"  {table}: попытка {attempt + 1} не удалась: {str(e)[:80]}")
                    if attempt == 3:
                        raise
    finally:
        src.close()

    print("[OK] Миграция завершена.")


if __name__ == "__main__":
    main()
