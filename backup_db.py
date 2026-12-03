"""Резервная копия базы бота перед сменой хостинга.

Экспортирует все таблицы public-схемы (PostgreSQL/Supabase) или bot.db (SQLite)
в один JSON-файл в папке backups/. Секрет диспетчера GitHub не выгружается.

Запуск:
    .\\venv\\Scripts\\python.exe backup_db.py
"""

import base64
import datetime
import json
import os
import sqlite3
from pathlib import Path

from dotenv import load_dotenv

import config

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

# Токен GitHub для pg_cron — не часть данных бота, в бэкап не попадает.
EXCLUDED_TABLES = {"bot_dispatch_secret"}


def _jsonable(value):
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, datetime.timedelta):
        return value.total_seconds()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__bytes_base64__": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple, dict)):
        return value
    return str(value)


def _dump_pg(url: str):
    import psycopg
    from psycopg.rows import dict_row

    def connect():
        return psycopg.connect(
            url,
            prepare_threshold=None,
            connect_timeout=15,
            autocommit=True,
            row_factory=dict_row,
        )

    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "select table_name from information_schema.tables "
                "where table_schema='public' and table_type='BASE TABLE' "
                "order by table_name"
            )
            tables = [r["table_name"] for r in cur.fetchall()]
    finally:
        conn.close()

    result = {}
    for table in tables:
        if table in EXCLUDED_TABLES:
            continue
        last_error = None
        for _attempt in range(3):
            try:
                conn = connect()
                try:
                    with conn.cursor() as cur:
                        quoted = '"' + table.replace('"', '""') + '"'
                        cur.execute(f"select * from {quoted}")
                        rows = cur.fetchall()
                    result[table] = [
                        {key: _jsonable(value) for key, value in row.items()}
                        for row in rows
                    ]
                finally:
                    conn.close()
                break
            except Exception as exc:  # Supabase pooler иногда рвёт соединение
                last_error = exc
        else:
            raise RuntimeError(f"Не удалось выгрузить таблицу {table}: {last_error}")
    return result


def _dump_sqlite(path: str):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        tables = [
            r["name"]
            for r in conn.execute(
                "select name from sqlite_master "
                "where type='table' and name not like 'sqlite_%' order by name"
            ).fetchall()
        ]
        result = {}
        for table in tables:
            if table in EXCLUDED_TABLES:
                continue
            quoted = '"' + table.replace('"', '""') + '"'
            rows = conn.execute(f"select * from {quoted}").fetchall()
            result[table] = [
                {key: _jsonable(row[key]) for key in row.keys()} for row in rows
            ]
        return result
    finally:
        conn.close()


def main():
    url = os.getenv("DATABASE_URL", "").strip()
    if url:
        data = _dump_pg(url)
        source = "postgresql"
    else:
        db_path = os.getenv("DB_PATH", "bot.db")
        if not Path(db_path).exists():
            raise SystemExit(f"Нет DATABASE_URL и не найден {db_path}")
        data = _dump_sqlite(db_path)
        source = "sqlite"

    now = datetime.datetime.now(datetime.timezone.utc)
    out_dir = ROOT / "backups"
    out_dir.mkdir(exist_ok=True)
    out_path = out_dir / f"backup_{now.strftime('%Y%m%d_%H%M%S')}.json"

    payload = {
        "created_at_utc": now.isoformat(),
        "source": source,
        # Владелец и неизменяемые константы живут в коде — фиксируем их в бэкапе,
        # чтобы после смены хостинга не потерять «овнерку» и маркеры подписок.
        "meta": {
            "owner_id": config.OWNER_ID,
            "api_base": config.API_BASE,
            "forever_expiry": "9999-12-31-235959",
        },
        "tables": data,
    }
    out_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )

    print(f"Бэкап создан: {out_path}")
    print(f"Источник: {source}")
    for table, rows in data.items():
        print(f"  {table}: {len(rows)}")
    print(f"Размер: {out_path.stat().st_size} байт")


if __name__ == "__main__":
    main()
