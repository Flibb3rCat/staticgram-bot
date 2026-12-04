#!/usr/bin/env bash
# Запуск бота на Linux-хостинге (Wispbyte, Render, VPS).
set -e
cd "$(dirname "$0")"

if [ -x "venv/bin/python" ]; then
    exec venv/bin/python bot.py
fi

exec python bot.py
