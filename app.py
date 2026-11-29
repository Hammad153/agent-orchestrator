import threading
import time

import service
from db import init_db

init_db()

IDLE_SECONDS = 3

_worker_thread = None
_worker_stop = False


def _worker_loop():
    print("[Dashboard] Background worker started")
    while not _worker_stop:
        if not service.run_next_task():
            time.sleep(IDLE_SECONDS)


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
