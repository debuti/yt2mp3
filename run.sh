#!/usr/bin/env bash
# Starts the bot detached unless it is already running. Safe to call every few minutes.
cd "$(dirname "$0")"
mkdir -p data
PID=data/bot.pid
if [ -f "$PID" ] && kill -0 "$(cat "$PID")" 2>/dev/null; then exit 0; fi
grep -qE '^TELEGRAM_TOKEN=.+' .env 2>/dev/null || { echo "no TELEGRAM_TOKEN in .env"; exit 0; }
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt || exit 1
fi
[ -f data/bot.log ] && [ "$(stat -c %s data/bot.log)" -gt 10000000 ] && mv data/bot.log data/bot.log.1
export PATH="$HOME/.local/bin:$PATH"
setsid nohup .venv/bin/python -m yt2mp3 >> data/bot.log 2>&1 < /dev/null &
echo $! > "$PID"
