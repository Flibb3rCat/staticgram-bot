"""Восстанавливает базу бота из JSON-бэкапа, созданного backup_db.py.

Используется при переезде на новый хостинг (в том числе Wispbyte), когда
нужно перенести абсолютно всё: подписки (включая тестовые и выданные),
пользователей, админов, группы, настройки, заморозку и ивенты.

Запуск:
    # локальная проверка на временном SQLite (безопасно):
    python restore_db.py --latest --sqlite C:\\Temp\\check.db

    # перенос в PostgreSQL / Supabase из .env:
    python restore_db.py --latest --yes

    # явный адрес PostgreSQL:
    python restore_db.py backups\\backup_XXXX.json --pg "postgresql://..." --yes

ВНИМАНИЕ: таблицы в целевой базе очищаются и заполняются данными из бэкапа.
Без флага --yes скрипт только показывает план и ничего не меняет.
"""

import argparse
import datetime
import json
import os
import sqlite3
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent


def latest_backup() -> Path:
    files = sorted((ROOT / "backups").glob("backup_*.json"))
    if not files:
        raise SystemExit("В папке backups/ нет ни одного backup_*.json")
    return files[-1]


def load_payload(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "tables" not in data:
        raise SystemExit(f"Файл {path} не похож на бэкап backup_db.py")
    return data


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def restore_pg(db, tables: dict):
    import psycopg

    conn = psycopg.connect(
        db.DATABASE_URL,
        prepare_threshold=None,
        connect_timeout=15,
        autocommit=False,
    )
    try:
        with conn.cursor() as cur:
            for table, rows in tables.items():
                quoted = quote_ident(table)
                cur.execute(f"DELETE FROM {quoted}")
                if not rows:
                    continue
                columns = list(rows[0].keys())
                col_sql = ", ".join(quote_ident(c) for c in columns)
                placeholders = ", ".join(["%s"] * len(columns))
                values = [
                    tuple(row.get(column) for column in columns)
                    for row in rows
                ]
                cur.executemany(
                    f"INSERT INTO {quoted} ({col_sql}) VALUES ({placeholders})",
                    values,
                )

                # После ручной вставки ID нужно сдвинуть SERIAL-последовательность,
                # иначе следующий INSERT получит уже занятый id.
                cur.execute(
                    "SELECT pg_get_serial_sequence(%s, 'id')",
                    (table,),
                )
                row = cur.fetchone()
                sequence = row[0] if row else None
                if sequence:
                    cur.execute(
                        f"SELECT setval(%s, "
                        f"COALESCE((SELECT MAX(id) FROM {quoted}), 1), true)",
                        (sequence,),
                    )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def restore_sqlite(db, tables: dict):
    conn = sqlite3.connect(db.DB_PATH)
    try:
        cur = conn.cursor()
        for table, rows in tables.items():
            quoted = quote_ident(table)
            cur.execute(f"DELETE FROM {quoted}")
            if not rows:
                continue
            columns = list(rows[0].keys())
            col_sql = ", ".join(quote_ident(c) for c in columns)
            placeholders = ", ".join(["?"] * len(columns))
            values = [
                tuple(row.get(column) for column in columns)
                for row in rows
            ]
            cur.executemany(
                f"INSERT INTO {quoted} ({col_sql}) VALUES ({placeholders})",
                values,
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="Восстановление базы бота из JSON-бэкапа")
    parser.add_argument("backup", nargs="?", help="путь к backup_*.json")
    parser.add_argument("--latest", action="store_true", help="взять самый свежий бэкап")
    parser.add_argument("--sqlite", help="восстановить в указанный SQLite-файл (безопасная проверка)")
    parser.add_argument("--pg", help="явный DATABASE_URL для PostgreSQL")
    parser.add_argument("--yes", action="store_true", help="подтвердить перезапись целевой базы")
    args = parser.parse_args()

    if args.sqlite and args.pg:
        raise SystemExit("Укажи только один target: --sqlite или --pg")

    if args.sqlite:
        os.environ["DATABASE_URL"] = ""
    elif args.pg:
        os.environ["DATABASE_URL"] = args.pg
    else:
        # Если в окружении остался пустой DATABASE_URL, даём .env шанс его заполнить.
        if not os.environ.get("DATABASE_URL"):
            os.environ.pop("DATABASE_URL", None)
        load_dotenv(ROOT / ".env")

    import db  # импорт после настройки env

    if args.sqlite:
        db.USE_PG = False
        db.DB_PATH = str(Path(args.sqlite).expanduser().resolve())

    path = Path(args.backup) if args.backup else latest_backup()
    path = path if path.is_absolute() else ROOT / path
    payload = load_payload(path)
    tables = payload["tables"]

    target = "PostgreSQL" if db.USE_PG else f"SQLite ({db.DB_PATH})"
    print(f"Бэкап: {path}")
    print(f"Создан: {payload.get('created_at_utc', 'неизвестно')}")
    print(f"Цель: {target}")
    for table, rows in tables.items():
        print(f"  {table}: {len(rows)}")

    if not args.yes:
        print("\nЭто был предпросмотр. Для записи добавь --yes.")
        return

    db.init_db()
    if db.USE_PG:
        restore_pg(db, tables)
    else:
        restore_sqlite(db, tables)

    print("\nВосстановление завершено.")
    print(f"Готово: {datetime.datetime.now(datetime.timezone.utc).isoformat()}")


if __name__ == "__main__":
    main()
