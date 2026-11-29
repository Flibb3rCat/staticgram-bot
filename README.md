# StaticGram Telegram bot

Telegram bot for StaticGram events, subscriptions and admin management. Long polling, no webhook required.

Deployment: **GitHub Actions (every 5 minutes, no card required) + Supabase PostgreSQL**. See [DEPLOY.md](DEPLOY.md) for details.

## Run locally

1. Create a virtual environment and install dependencies:

   ```powershell
   py -3.13 -m venv venv
   .\venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

2. Copy `.env.example` to `.env` and fill `BOT_TOKEN` and `DATABASE_URL`.
3. Start the bot:

   ```powershell
   .\venv\Scripts\python.exe bot.py
   ```

If `DATABASE_URL` is empty, the bot uses local `bot.db` (SQLite). If it is set, PostgreSQL is used.

Never commit `.env`, `bot.db` or backups.
