import time
import os
import requests

from db import get_pending_task, complete_task, get_config
from agents import run_task_command, list_adapters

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


import json


def run_task(task: dict):
    task_id = task["id"]
    command = task["command"]
    agent = task.get("agent", "shell")
    working_dir = task.get("working_dir")
    env_raw = task.get("env_vars")
    env = json.loads(env_raw) if env_raw else None
    print(f"[Worker] Running task #{task_id} [{agent}]: {command}")
    try:
        output, response, returncode = run_task_command(agent, command, working_dir=working_dir, env=env)
        complete_task(task_id, output=output, response=response)

        status = "✅ Completed" if returncode == 0 else "❌ Failed"
        body = response or output or "(no output)"
        send_telegram(
            f"{status} Task #{task_id} [{agent}]\n"
            f"<b>{command}</b>\n\n"
            f"<code>{body[:1500]}</code>"
        )
    except Exception as exc:
        complete_task(task_id, error=str(exc))
        send_telegram(f"💥 Task #{task_id} [{agent}] error: {exc}")


def main():
    print(f"[Worker] Started. Agents: {', '.join(list_adapters())}. Polling every {POLL_INTERVAL}s...")
    while True:
        task = get_pending_task()
        if task:
            run_task(task)
        else:
            time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
