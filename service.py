"""Orchestration service: the one place tasks are executed, stopped and judged.

The worker loops (app.py, worker.py), the dashboard and the Telegram bot all go
through these functions, so none of them re-implements engine behaviour.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
from typing import Callable

import agents
import attachments
import db
import logging_config

logger = logging_config.get_logger(__name__)

CANCELLED_OUTPUT = "Cancelled by user"
INTERRUPTED_ERROR = "Interrupted: the agent process is gone (worker stopped or machine restarted)"
WORKER_HEARTBEAT_KEY = "worker_heartbeat"
WORKER_STALE_SECONDS = 20
STOP_GRACE_SECONDS = 3.0
TASK_HEARTBEAT_SECONDS = 10          # how often a worker vouches for the task it is running
STALE_TASK_SECONDS = 60              # no heartbeat for this long = no worker is on it any more
# Agents that execute their text literally (a command line / an import path).
# They never receive appended context and are never chosen implicitly.
LITERAL_AGENTS = ("shell", "python")

AGENT_PROCESS_NAMES = ("opencode", "claude", "codex")

# How a continuation actually ran.
NATIVE = "native"      # the agent resumed its own earlier conversation
CONTEXT = "context"    # a fresh agent run, with the previous task summarised in the prompt
PREVIOUS_RESULT_CHARS = 1500

# ----------------------------------------------------------------- retry policy

# Failures that are retried automatically: worker-internal errors (adapter bugs)
# and vanished agent processes (the worker or machine restarted mid-task).
# A non-zero agent exit code -- including a timeout -- is a genuine task
# failure and is NOT retried automatically (the user can retry manually).
RETRYABLE_ERROR_PREFIXES = ("Interrupted", "Worker error")


def is_transient_error(error: str | None, returncode: int) -> bool:
    """True when a failure is infrastructure-related and safe to retry.

    Deliberately narrow: only worker-internal errors and vanished agent
    processes count. A non-zero agent exit code -- including a timeout, which
    usually means the task genuinely needed more time -- is a permanent
    failure and is never automatically retried (the user can retry manually,
    possibly with a higher timeout).
    """
    if error is None:
        return False
    return any(error.startswith(prefix) for prefix in RETRYABLE_ERROR_PREFIXES)


# ----------------------------------------------------------------- state


def task_state(task: dict) -> str:
    """One word for where a task is: queued, running, completed, failed, cancelled, registered."""
    status = task.get("status")
    if status == "pending":
        return "queued"
    if status == "failed" and task.get("error") == db.CANCELLED_ERROR:
        return "cancelled"
    return status or "unknown"


def task_title(task: dict, limit: int = 110) -> str:
    """First meaningful line of what was asked."""
    line = next((text.strip() for text in (task.get("command") or "").splitlines() if text.strip()), "(empty)")
    line = line.lstrip("#").strip()
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def is_active(task: dict) -> bool:
    return task.get("status") in ("pending", "running")


def is_process_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def process_token(pid: int) -> str | None:
    """The kernel's start time for a pid. Pids are recycled; (pid, start time) is not."""
    try:
        with open(f"/proc/{pid}/stat") as handle:
            return handle.read().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def task_process_alive(task: dict) -> bool:
    """True only if the task's own agent process — not a later reuse of its pid — exists."""
    pid = task.get("pid")
    if not pid or not is_process_alive(pid):
        return False
    token = task.get("pid_token")
    return token is None or process_token(pid) == token


# --------------------------------------------------------------- running


def _exit_error(returncode: int) -> str | None:
    if returncode == 0:
        return None
    if returncode == 124:
        return "Timed out"
    return f"Exited with code {returncode}"


def previous_task(task: dict) -> dict | None:
    """The task a continuation builds on: its parent, else the one before it in the session."""
    if task.get("parent_task_id"):
        parent = db.get_task_by_id(task["parent_task_id"])
        if parent:
            return parent
    if not task.get("session_id"):
        return None
    earlier = [t for t in db.get_tasks(30, session_id=task["session_id"])
               if t["id"] < task["id"] and t["status"] != "registered"]
    return earlier[0] if earlier else None


def context_block(task: dict) -> str:
    """What a fresh agent run is told about the work it continues."""
    previous = previous_task(task)
    if not previous:
        return ""
    result = (previous.get("response") or previous.get("output") or "").strip()
    tail = result[-PREVIOUS_RESULT_CHARS:] if result else "(no output was recorded)"
    return (
        f"\n\n---\nContext — this continues the session \"{task.get('session_id')}\". "
        f"The previous task (#{previous['id']}, run by {previous.get('agent')}, {task_state(previous)}) asked:\n"
        f"{task_title(previous, 400)}\n\n"
        f"Its output ended with:\n{tail}"
    )


def resumable_session(session_id: str | None, agent: str | None, working_dir: str | None) -> str | None:
    """The agent's own conversation id to resume for this session, if it is still usable.

    Only the same agent, in the same folder, may resume: a conversation is never
    carried into a different project.
    """
    adapter = agents.get_adapter(agent) if agent else None
    if not session_id or not agent or adapter is None or not adapter.supports_resume:
        return None
    known = db.get_agent_session(session_id, agent)
    if not known or (known.get("working_dir") or None) != (working_dir or None):
        return None
    return known["native_id"] if adapter.can_resume(known["native_id"], working_dir) else None


def _session_title(task: dict) -> str:
    return f"{task_title(task, 60)} · orchestrator #{task['id']}"


def execute_task(task: dict) -> dict:
    """Run one claimed task to completion and record what really happened.

    Returns {"recorded": bool, "returncode": int, "output": str, "response": str}.
    `recorded` is False when the task was cancelled or marked done meanwhile.
    """
    task_id = task["id"]
    agent = task.get("agent") or "shell"
    working_dir = task.get("working_dir")
    session_id = task.get("session_id")
    env_raw = task.get("env_vars")
    env = json.loads(env_raw) if env_raw else None
    adapter = agents.get_adapter(agent)
    # The adapter, when this task's conversation should be remembered for later resumes.
    keeper = adapter if (session_id and adapter is not None and adapter.supports_resume) else None

    # Images only ever go to an agent that takes them: a literal agent's text is
    # run exactly as written, so nothing about them may be appended to it.
    images = attachments.task_image_paths(task_id) if agents.accepts_images(agent) else []
    request = task["command"] + attachments.prompt_block(images)

    def run(command: str, plan):
        return agents.run_task_command(
            agent, command, working_dir=working_dir, env=env,
            on_start=lambda pid: _register_process(task_id, pid), session=plan, images=images,
        )

    stop_beating = threading.Event()

    def keep_alive():
        while not stop_beating.wait(TASK_HEARTBEAT_SECONDS):
            db.touch_task(task_id)
            beat()

    threading.Thread(target=keep_alive, daemon=True).start()
    plan = None
    try:
        mode = None
        command = request
        # Literal agents run their text as-is: nothing may ever be appended to it.
        if task.get("continues") and agent not in LITERAL_AGENTS:
            native_id = resumable_session(session_id, agent, working_dir)
            if native_id:
                plan, mode = agents.SessionPlan(resume_id=native_id), NATIVE
            else:
                command, mode = command + context_block(task), CONTEXT
        if plan is None and keeper is not None:
            plan = keeper.new_session_plan(_session_title(task))
        db.set_task_continuation(task_id, mode)

        output, response, returncode = run(command, plan)

        still_ours = (db.get_task_by_id(task_id) or {}).get("status") == "running"
        if mode == NATIVE and keeper is not None and still_ours and keeper.resume_failed(response, returncode):
            # The agent's conversation is gone. Record the real mode, and start fresh.
            plan = keeper.new_session_plan(_session_title(task))
            db.set_task_continuation(task_id, CONTEXT)
            output, response, returncode = run(request + context_block(task), plan)
    except Exception as exc:  # an adapter bug must not kill the worker loop
        stop_beating.set()
        return _record_result(task, 1, "", str(exc), f"Worker error: {exc}", keeper, session_id, working_dir, agent, plan)
    finally:
        stop_beating.set()

    return _record_result(task, returncode, output, response, _exit_error(returncode), keeper, session_id, working_dir, agent, plan)


def _record_result(task: dict, returncode: int, output: str, response: str, error: str | None,
                   keeper, session_id: str | None, working_dir: str | None, agent: str, plan) -> dict:
    """Record a task outcome, retrying transient failures with exponential backoff.

    A transient failure (timeout, lost agent process, worker error) is put back
    into the queue with an exponentially growing delay, up to max_retries. A
    permanent failure (any other non-zero exit) is recorded as failed once.
    Cancelled and completed tasks are never retried.
    """
    task_id = task["id"]
    retryable = is_transient_error(error, returncode)
    retry_count = task.get("retry_count") or 0
    max_retries = task.get("max_retries") or db.DEFAULT_MAX_RETRIES

    if error and retryable and retry_count < max_retries:
        delay = db.retry_delay_seconds(retry_count + 1)
        if db.requeue_for_retry(task_id, delay):
            db.audit_log("task_retried", "task", task_id, "system",
                         {"attempt": retry_count + 1, "delay_seconds": delay, "error": error,
                          "returncode": returncode})
            logger.info("Task %s failed (%s); retry #%d in %.0fs", task_id, error, retry_count + 1, delay)
            return {"recorded": True, "returncode": returncode, "output": output, "response": response,
                    "retry_scheduled": True, "delay_seconds": delay}

    recorded = db.finish_task(task_id, output=output, response=response, error=error)
    # Remember the agent's conversation only for a run that really happened and
    # was not cancelled — after recording, so a slow lookup never delays the result.
    if recorded and keeper is not None and session_id and plan is not None and returncode in (0, 124):
        try:
            native_id = keeper.session_id_after_run(plan, working_dir)
            if native_id:
                db.set_agent_session(session_id, agent, working_dir, native_id)
        except Exception:
            # Only costs a later native resume; the attach-context fallback still works.
            logger.exception("Could not record the agent conversation for task %s", task_id)
    return {"recorded": recorded, "returncode": returncode, "output": output, "response": response,
            "retry_scheduled": False}


def _register_process(task_id: int, pid: int) -> None:
    if not db.set_task_pid(task_id, pid, process_token(pid)):
        # Cancelled between being claimed and starting: it must not run at all.
        agents.kill_process_group(pid)


def beat() -> None:
    """Tell everyone a worker loop is alive."""
    db.set_config(WORKER_HEARTBEAT_KEY, str(time.time()))


def run_next_task(on_finished: Callable[[dict, dict], None] | None = None) -> bool:
    """Claim and run the next queued task. Returns False when the queue is empty."""
    beat()
    task = db.get_pending_task()
    if not task:
        reconcile_interrupted()   # e.g. tasks left "running" by a worker that was restarted
        return False
    result = execute_task(task)
    if on_finished and result["recorded"]:
        on_finished(task, result)
    return True


def dispatch_due_schedules() -> list[int]:
    """Create tasks for every schedule that is due right now.

    Safe to call from any worker; dispatch itself is atomic in the database so
    two workers never enqueue the same schedule execution. Returns created task ids.
    """
    created = db.dispatch_due_schedules()
    for task_id in created:
        logger.info("Schedule dispatched task #%s", task_id)
    return created


def worker_seems_alive() -> bool:
    """True if a worker loop reported in recently, or a task's agent process is alive."""
    raw = db.get_config(WORKER_HEARTBEAT_KEY)
    try:
        if raw and time.time() - float(raw) < WORKER_STALE_SECONDS:
            return True
    except ValueError:
        pass
    return any(task_process_alive(t) for t in db.get_tasks(50, active_only=True))


# -------------------------------------------------------------- stopping


def _terminate_group(pid: int) -> bool:
    """SIGTERM the task's process group, then SIGKILL whatever is left. True if it is gone."""
    try:
        if os.getpgid(pid) != pid:  # we only ever start group leaders; never signal anything else
            return False
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    deadline = time.time() + STOP_GRACE_SECONDS
    while time.time() < deadline and is_process_alive(pid):
        time.sleep(0.1)
    agents.kill_process_group(pid)   # also reaps children that ignored SIGTERM
    time.sleep(0.2)
    return not is_process_alive(pid)


def stop_task(task_id: int) -> str:
    """Stop or dequeue a task.

    Returns: "not_found", "not_active", "dequeued" (was queued, will never run),
    "stopped" (agent process terminated), or "marked" (marked cancelled, but
    there was no tracked process to terminate).
    """
    if not db.get_task_by_id(task_id):
        return "not_found"
    # Cancel first and atomically: the worker's late result is then ignored by
    # finish_task, and a process that has not started yet is killed on start.
    before = db.cancel_task(task_id, CANCELLED_OUTPUT)
    if before is None:
        return "not_active"
    if before["status"] != "running":
        return "dequeued"
    if task_process_alive(before) and _terminate_group(before["pid"]):
        return "stopped"
    return "marked"


def reconcile_interrupted() -> list[int]:
    """Fail running tasks that nothing is running any more. Returns their ids.

    A task is only given up on when no worker has vouched for it for a while
    *and* its agent process is gone — so neither a slow worker nor a long
    in-process task is ever cut short. Safe to call from any process.
    """
    interrupted = []
    for task in db.get_stale_running_tasks(STALE_TASK_SECONDS):
        if task_process_alive(task):
            continue
        if db.finish_task(task["id"], output=task.get("output"), error=INTERRUPTED_ERROR):
            interrupted.append(task["id"])
    return interrupted


# ------------------------------------------------------------- processes


def scan_agent_processes() -> list[dict]:
    """Agent CLIs running on this machine right now: [{agent, pid, cwd}]."""
    found = []
    for name in AGENT_PROCESS_NAMES:
        try:
            result = subprocess.run(["pgrep", "-x", name], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            continue
        for line in result.stdout.split():
            try:
                cwd = os.readlink(f"/proc/{line}/cwd")
            except OSError:
                cwd = None
            found.append({"agent": name, "pid": int(line), "cwd": cwd})
    return found
