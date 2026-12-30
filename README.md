# Jarvis Telegram Bot Cloud Runner

Runs `jarvis_telegram_bot.py` 24/7 on Render Free web service.
All tokens & `config.json` are supplied via `BOT_CONFIG_JSON` and `GEMINI_API_KEY` environment variables.
Runtime state (`state.json`, `convo.log`, `bot.log`) is backed up to a private repository.
