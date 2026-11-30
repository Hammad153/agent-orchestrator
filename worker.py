import html
import os
import time

import requests

import service
from agents import list_adapters
from db import get_config, init_db

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "5"))


def send_telegram(text: str):
    if not TELEGRAM_TOKEN:
        print("TELEGRAM_BOT_TOKEN not set; skipping notification")
        return
    chat_id = get_config("telegram_chat_id")
    if not chat_id:
        print("No telegram_chat_id configured; user must /start the bot first")
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=10,
        )
    except Exception as exc:
        print(f"Failed to send Telegram notification: {exc}")


BOT_HEARTBEAT_KEY = "bot_notifier_heartbeat"
BOT_STALE_SECONDS = 30


def bot_is_notifying() -> bool:
    """True while bot.py is running: it then sends richer, deduplicated updates itself."""
    raw = get_config(BOT_HEARTBEAT_KEY)
    try:
        return bool(raw) and time.time() - float(raw) < BOT_STALE_SECONDS
    except ValueError:
        return False


def notify_finished(task: dict, result: dict):
    """Fallback notification for when the Telegram bot process is not running."""
    if bot_is_notifying():
        return
    status = "✅ Completed" if result["returncode"] == 0 else "❌ Failed"
    body = result["response"] or result["output"] or "(no output)"
    send_telegram(
        f"{status} Task #{task['id']} [{task.get('agent', 'shell')}]\n"
        f"<b>{html.escape(task['command'][:300])}</b>\n\n"
        f"<code>{html.escape(body[:1500])}</code>"
    )


def main():
    init_db()
    print(f"[Worker] Started. Agents: {', '.join(list_adapters())}. Polling every {POLL_INTERVAL}s...")
    while True:
        if not service.run_next_task(on_finished=notify_finished):
            time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
