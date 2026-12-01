"""Background task worker that runs inside the dashboard process.

It competes for the same queue lease as the standalone :mod:`worker`, so the
dashboard never starts a second worker while a standalone worker is active. If
the dashboard owns the lease it polls the queue (and dispatches due schedules);
otherwise it stands down.
"""

from __future__ import annotations

import logging_config
import os
import threading
import time

import service
from db import claim_queue_lease, init_db, register_worker, worker_heartbeat

logger = logging_config.get_logger(__name__)

init_db()

WORKER_ID = f"dashboard-{os.getpid()}"
WORKER_ROLE = "dashboard"

IDLE_SECONDS = 3

_worker_thread = None
_worker_stop = False
_lease_owner = False


def _worker_loop() -> None:
    logger.info("[Dashboard] Background worker started (id=%s)", WORKER_ID)
    register_worker(WORKER_ID, WORKER_ROLE)
    logging_config.setup_logging()
    while not _worker_stop:
        try:
            if claim_queue_lease(WORKER_ID):
                global _lease_owner
                _lease_owner = True
                worker_heartbeat(WORKER_ID)
                service.dispatch_due_schedules()
                if not service.run_next_task():
                    time.sleep(IDLE_SECONDS)
            else:
                _lease_owner = False
                worker_heartbeat(WORKER_ID)
                time.sleep(IDLE_SECONDS)
        except Exception:  # a failed iteration must not kill the background thread
            logger.exception("Dashboard worker loop iteration failed")
            time.sleep(IDLE_SECONDS)


def start_background_worker() -> None:
    global _worker_thread, _worker_stop
    _worker_stop = False
    if _worker_thread is None or not _worker_thread.is_alive():
        _worker_thread = threading.Thread(target=_worker_loop, daemon=True)
        _worker_thread.start()


def stop_background_worker() -> None:
    global _worker_stop
    _worker_stop = True


def worker_running() -> bool:
    return _worker_thread is not None and _worker_thread.is_alive()


def lease_owner() -> bool:
    """True when this dashboard process currently owns the queue lease."""
    return _lease_owner
