"""Обновляет токен GitHub CLI в Supabase для pg_cron-задания.

Токен берётся из `gh auth token`, строка БД — из .env. Секреты не выводятся.
"""

import os
import subprocess
import time

import psycopg
from dotenv import load_dotenv

load_dotenv()
database_url = os.getenv("DATABASE_URL")
if not database_url:
    raise SystemExit("DATABASE_URL не задан в .env")

token = subprocess.check_output(
    ["gh", "auth", "token"], text=True, shell=True
).strip()

sql = (
    "insert into public.bot_dispatch_secret (id, token) values (true, %s) "
    "on conflict (id) do update set token = excluded.token"
)

last_error = None
for attempt in range(6):
    conn = None
    try:
        conn = psycopg.connect(
            database_url,
            autocommit=True,
            prepare_threshold=None,
            connect_timeout=15,
        )
        with conn.cursor() as cur:
            cur.execute(sql, (token,))
        print("Токен для pg_cron обновлён")
        break
    except Exception as exc:
        last_error = exc
        time.sleep(2 + attempt * 2)
    finally:
        if conn is not None:
            conn.close()
else:
    raise last_error
