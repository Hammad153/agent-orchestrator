"""Structured logging for the Agent Orchestrator.

Replaces scattered ``print()`` calls with Python's standard ``logging``.

Configuration (all via environment variables):
  ORCHESTRATOR_LOG_LEVEL  - DEBUG | INFO | WARNING | ERROR (default INFO)
  ORCHESTRATOR_LOG_FORMAT - text (human friendly) | json (machine readable)

A per-task logging context (task id, agent, worker id, duration) is carried in
a :class:`contextvars.ContextVar` so lifecycle logs for one task are easy to
correlate without threading arguments through every function.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import sys
import time

LOG_LEVEL = os.getenv("ORCHESTRATOR_LOG_LEVEL", "INFO").upper()
LOG_FORMAT = os.getenv("ORCHESTRATOR_LOG_FORMAT", "text").lower()

# Contextual fields carried across a single task execution.
task_context: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "task_context", default=None
)


class StructuredFormatter(logging.Formatter):
    """Formats a record as a single line: text for humans, JSON for machines."""

    def format(self, record: logging.LogRecord) -> str:
        if LOG_FORMAT == "json":
            payload: dict = {
                "ts": self.formatTime(record, datefmt="%Y-%m-%dT%H:%M:%S"),
                "level": record.levelname,
                "logger": record.name,
                "msg": record.getMessage(),
            }
            ctx = task_context.get({})
            if ctx:
                payload["ctx"] = ctx
            if record.exc_info:
                payload["exc"] = self.formatException(record.exc_info)
            return json.dumps(payload, ensure_ascii=False)

        parts = [self.formatTime(record, datefmt="%H:%M:%S"), record.levelname, record.name]
        ctx = task_context.get({})
        if ctx:
            parts.append("[" + ", ".join(f"{k}={v}" for k, v in ctx.items()) + "]")
        parts.append(record.getMessage())
        if record.exc_info:
            parts.append("\n" + self.formatException(record.exc_info))
        return " ".join(parts)


def setup_logging(level: str | None = None) -> None:
    """Configure the root logger once per process."""
    level = (level or LOG_LEVEL)
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        stream=sys.stderr,
        format="%(message)s",
    )
    # Third-party loggers are noisy; keep them quiet unless debugging.
    for name in ("httpx", "telegram", "werkzeug"):
        logging.getLogger(name).setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


    def bind(**fields) -> None:
        """Merge fields into the current task logging context."""
        ctx = dict(task_context.get({}) or {})
        ctx.update(fields)
        task_context.set(ctx)


def clear() -> None:
    task_context.set({})


def log_duration(
    task_id: int | None = None,
    agent: str | None = None,
    worker_id: str | None = None,
    start: float | None = None,
) -> dict:
    """Refresh the task context and return it (for callers that want to log)."""
    ctx = dict(task_context.get({}) or {})
    if task_id is not None:
        ctx["task_id"] = task_id
    if agent is not None:
        ctx["agent"] = agent
    if worker_id is not None:
        ctx["worker_id"] = worker_id
    if start is not None:
        ctx["duration_ms"] = int((time.time() - start) * 1000)
    task_context.set(ctx)
    return ctx
