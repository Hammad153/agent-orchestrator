"""Turns task state changes into Telegram updates.

Polls the database — the single source of truth — so a message is only ever
sent for a state the engine actually recorded, whichever worker ran the task
and wherever it was queued from (Telegram or the dashboard).
"""

from __future__ import annotations

import time
import logging
from dataclasses import dataclass, field
from typing import Callable

import bot_views as views
import chat_store
import db
import service
from conversation import Button, Conversation

HEARTBEAT_KEY = "bot_notifier_heartbeat"
LAST_SEEN_KEY = "bot_last_seen_task_id"
RUNNING_REFRESH_SECONDS = 60
FINAL_STATES = ("completed", "failed", "cancelled")

logger = logging.getLogger(__name__)


@dataclass
class Outgoing:
    chat_id: str
    text: str
    buttons: list[list[Button]] = field(default_factory=list)
    edit_message_id: int | None = None   # edit this message instead of sending a new one
    delivered: Callable[[], None] | None = None   # call once this has reached Telegram


class TaskWatcher:
    def __init__(self, conversation: Conversation, owner_chat: Callable[[], str | None]):
        self.conversation = conversation
        self.owner_chat = owner_chat
        self._last_refresh: dict[int, float] = {}

    def poll(self) -> list[Outgoing]:
        db.set_config(HEARTBEAT_KEY, str(time.time()))
        service.reconcile_interrupted()
        self._adopt_new_tasks()
        outgoing: list[Outgoing] = []
        for watch in chat_store.open_watches():
            try:
                outgoing += self._check(watch)
            except Exception:   # one bad row must not silence every other task
                logger.exception("Could not check task %s", watch.get("task_id"))
        return outgoing

    def _adopt_new_tasks(self) -> None:
        """Start watching tasks queued outside Telegram (e.g. from the dashboard)."""
        raw = db.get_config(LAST_SEEN_KEY)
        newest = db.get_tasks(1)
        newest_id = newest[0]["id"] if newest else 0
        if raw is None:
            # First run: don't announce history, only follow what is active now.
            for task in db.get_tasks(100, active_only=True):
                if not chat_store.get_watch(task["id"]):
                    chat_store.set_watch(task["id"], service.task_state(task))
            db.set_config(LAST_SEEN_KEY, str(newest_id))
            return
        last_seen = int(raw)
        if newest_id <= last_seen:
            return
        for task in db.get_tasks(min(newest_id - last_seen, 200)):
            if task["id"] > last_seen and task["status"] != "registered" and not chat_store.get_watch(task["id"]):
                chat_store.set_watch(task["id"], "new")
        db.set_config(LAST_SEEN_KEY, str(newest_id))

    def _check(self, watch: dict) -> list[Outgoing]:
        task = db.get_task_by_id(watch["task_id"])
        if not task:
            chat_store.set_watch(watch["task_id"], "gone")
            return []
        state = service.task_state(task)
        chat_id = watch.get("chat_id") or self.owner_chat()
        message_id = watch.get("message_id")
        project = chat_store.project_for_dir(task.get("working_dir"))
        project_name = project["name"] if project else None

        if state == watch["state"]:
            if state == "running" and chat_id and message_id and self._refresh_due(task["id"]):
                return [self._card(chat_id, task, project_name, message_id)]
            return []

        def advance():
            chat_store.set_watch(task["id"], state)

        if not chat_id:
            advance()
            return []
        outgoing: list[Outgoing] = []
        if message_id:
            outgoing.append(self._card(chat_id, task, project_name, message_id))
            self._last_refresh[task["id"]] = time.time()
        if state in ("completed", "failed"):
            outgoing.append(Outgoing(chat_id, views.finished_notice(task, project_name),
                                     self.conversation.finished_buttons(chat_id, task)))
        if state in FINAL_STATES:
            self._last_refresh.pop(task["id"], None)
        if outgoing:
            # Record the new state only once the user has actually been told;
            # if sending fails, the next poll tries again.
            outgoing[-1].delivered = advance
        else:
            advance()
        return outgoing

    def _card(self, chat_id: str, task: dict, project_name: str | None, message_id: int) -> Outgoing:
        # While active: a way to stop it. Once over: nothing — the finish notice carries the next steps.
        buttons = self.conversation.finished_buttons(chat_id, task) if service.is_active(task) else []
        ahead = sum(1 for t in db.get_tasks(200, active_only=True) if t["id"] < task["id"]) if task["status"] == "pending" else 0
        text = views.task_card(task, project_name, ahead=ahead, worker_alive=service.worker_seems_alive())
        return Outgoing(chat_id, text, buttons, edit_message_id=message_id)

    def _refresh_due(self, task_id: int) -> bool:
        now = time.time()
        if now - self._last_refresh.get(task_id, 0) < RUNNING_REFRESH_SECONDS:
            return False
        self._last_refresh[task_id] = now
        return True
