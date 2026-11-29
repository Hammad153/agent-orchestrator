import os
import threading
import time
import json

from db import init_db, add_task, get_recent_tasks, complete_task, get_pending_task
from agents import list_adapters, run_task_command

init_db()

_worker_thread = None
_worker_stop = False


def _worker_loop():
    print("[Dashboard] Background worker started")
    while not _worker_stop:
        task = get_pending_task()
        if task:
            agent = task.get("agent", "shell")
            working_dir = task.get("working_dir")
            env_raw = task.get("env_vars")
            env = json.loads(env_raw) if env_raw else None
            output, response, returncode = run_task_command(agent, task["command"], working_dir=working_dir, env=env)
            complete_task(task["id"], output=output, response=response)
        else:
            time.sleep(3)


def start_background_worker():
    global _worker_thread, _worker_stop
    _worker_stop = False
    if _worker_thread is None or not _worker_thread.is_alive():
        _worker_thread = threading.Thread(target=_worker_loop, daemon=True)
        _worker_thread.start()


def stop_background_worker():
    global _worker_stop
    _worker_stop = True


def worker_running():
    return _worker_thread is not None and _worker_thread.is_alive()
