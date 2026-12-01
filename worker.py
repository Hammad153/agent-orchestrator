"""Task runner and dispatcher (standalone worker).

The worker polls the queue, claims tasks atomically, runs them through
:mod:`service`, and reports results to Telegram. Only one worker may own the
queue lease at a time: if a standalone worker is already active, the dashboard's
background worker stands down instead of starting a second one.
"""

from __future__ import annotations

import html
import os
import time
import uuid

import requests

import logging_config
import service
from agents import list_adapters
from db import get_config, init_db, register_worker, worker_heartbeat, claim_queue_lease

logger = logging_config.get_logger(__name__)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "5"))

WORKER_ID = os.getenv("WORKER_ID") or uuid.uuid4().hex
WORKER_ROLE = "queue"


def send_telegram(text: str) -> None:
    """Send a fallback notification when the Telegram bot process is not running."""
    if not TELEGRAM_TOKEN:
        logger.debug("TELEGRAM_BOT_TOKEN not set; skipping notification")
        return
    chat_id = get_config("telegram_chat_id")
    if not chat_id:
        logger.debug("No telegram_chat_id configured; user must /start the bot first")
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
            timeout=10,
        )
    except Exception as exc:  # network trouble must not kill the worker
        logger.exception("Failed to send Telegram notification: %s", exc)


def notify_finished(task: dict, result: dict) -> None:
    """Fallback notification for when the Telegram bot process is not running."""
    import db

    if db.get_config("bot_notifier_heartbeat"):
        return
    status = "✅ Completed" if result["returncode"] == 0 else "❌ Failed"
    body = result["response"] or result["output"] or "(no output)"
    send_telegram(
        f"{status} Task #{task['id']} [{task.get('agent', 'shell')}]\n"
        f"<b>{html.escape(task['command'][:300])}</b>\n\n"
        f"<code>{html.escape(body[:1500])}</code>"
    )


def main() -> None:
    init_db()
    register_worker(WORKER_ID, WORKER_ROLE)
    logging_config.setup_logging()
    logger.info(
        "[Worker] Started (id=%s). Agents: %s. Polling every %ss.",
        WORKER_ID, ", ".join(list_adapters()), POLL_INTERVAL,
    )
    while True:
        try:
            if claim_queue_lease(WORKER_ID):
                # We own the queue: run due schedules first, then the next task.
                worker_heartbeat(WORKER_ID)
                service.dispatch_due_schedules()
                if not service.run_next_task(on_finished=notify_finished):
                    time.sleep(POLL_INTERVAL)
            else:
                # Standby: another worker owns the queue. Stay registered so
                # health checks can see us, but never claim a task.
                worker_heartbeat(WORKER_ID)
                time.sleep(POLL_INTERVAL)
        except Exception:  # a single failed iteration must not kill the loop
            logger.exception("Worker loop iteration failed")


if __name__ == "__main__":
    main()
