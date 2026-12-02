"""Telegram message text. Pure functions: task/session data in, HTML out.

Everything that came from a user or an agent is escaped. Every statement about
state is derived from the stored task, never assumed.
"""

from __future__ import annotations

import html
from datetime import datetime, timezone

import service

AGENT_NAMES = {"claude": "Claude", "opencode": "OpenCode", "codex": "Codex", "shell": "Shell", "python": "Python"}
STATE_ICONS = {
    "queued": "📥", "running": "⚡", "completed": "✅", "failed": "❌",
    "cancelled": "⏹", "registered": "📌", "unknown": "❔",
}
STATE_WORDS = {
    "queued": "queued", "running": "running", "completed": "completed", "failed": "failed",
    "cancelled": "stopped", "registered": "registered",
}

TITLE_CHARS = 110
EXCERPT_CHARS = 900
RESULT_PAGE_CHARS = 3000


def esc(value) -> str:
    return html.escape(str(value), quote=False)


def agent_name(agent: str | None) -> str:
    return AGENT_NAMES.get(agent or "", agent or "Agent")


def title(task: dict, limit: int = TITLE_CHARS) -> str:
    """First meaningful line of what the user asked for."""
    return service.task_title(task, limit)


def continuation_note(task: dict) -> str | None:
    """How this task relates to earlier work — as it actually ran, never as intended."""
    who = agent_name(task.get("agent"))
    if task.get("continuation") == service.NATIVE:
        return f"↩️ {who} resumed its own earlier conversation."
    if task.get("continuation") == service.CONTEXT:
        return f"🆕 Fresh {who} run — the previous task’s request and result were attached as context."
    return None


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def ago(value: str | None, now: datetime | None = None) -> str:
    stamp = parse_ts(value)
    if not stamp:
        return "—"
    seconds = ((now or datetime.now(timezone.utc)) - stamp).total_seconds()
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)}m ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h ago"
    return f"{int(seconds // 86400)}d ago"


def run_time(task: dict, now: datetime | None = None) -> str | None:
    """How long the task ran (or has been running). None if it never started."""
    started = parse_ts(task.get("started_at"))
    if not started:
        return None
    ended = parse_ts(task.get("completed_at")) or now or datetime.now(timezone.utc)
    return duration((ended - started).total_seconds())


def image_count(count: int) -> str:
    return f"{count} image{'' if count == 1 else 's'}"


def _where(task: dict, project: str | None) -> list[str]:
    lines = [f"<b>Task:</b> {esc(title(task))}"]
    if task.get("attachment_count"):
        lines.append(f"📎 {image_count(task['attachment_count'])} attached")
    if project:
        lines.append(f"<b>Project:</b> {esc(project)}")
    if task.get("session_id"):
        lines.append(f"<b>Session:</b> {esc(task['session_id'])}")
    if task.get("working_dir"):
        lines.append(f"<code>{esc(task['working_dir'])}</code>")
    return lines


def failure_advice(task: dict) -> str:
    """What the user can do about a failed task, based on how it failed."""
    error = task.get("error") or ""
    if error.startswith("Timed out"):
        return "It ran out of time and was stopped. You can retry it, continue the session to pick up where it got to, or raise the agent’s timeout in .env."
    if error.startswith("Interrupted"):
        return "The agent process disappeared — usually the worker or the machine was restarted. Nothing is wrong with the task itself; retry it."
    if error.startswith("Worker error"):
        return "This was a problem inside the orchestrator, not the agent. Retry it; if it repeats, check the worker’s terminal output."
    output = (task.get("response") or "").lower()
    if "not found" in output and ("cli" in output or "working directory" in output):
        return "The machine couldn’t start it: check that the agent is installed and the folder exists, then retry."
    return "The agent exited with an error; the end of its output is below. You can retry it as it was, or continue the session and tell the agent what to fix."


def task_card(task: dict, project: str | None = None, ahead: int = 0, worker_alive: bool = True,
              plan_note: str | None = None) -> str:
    """The live status message for one task. Re-rendered as the task changes state.

    plan_note is shown only while queued (what is expected to happen); once the
    task has started, the note reflects how it actually ran.
    """
    state = service.task_state(task)
    who = esc(agent_name(task.get("agent")))
    ref = f"#{task['id']}"
    took = run_time(task)
    if state == "queued":
        head = f"📥 <b>Queued for {who}</b> · {ref}"
        if not worker_alive:
            tail = "⚠️ No worker seems to be running on the machine, so this will wait until one starts."
        elif ahead:
            tail = f"{ahead} task{'s' if ahead != 1 else ''} ahead of it. I’ll update this message when it starts."
        else:
            tail = "Starting shortly. I’ll update this message when it does."
    elif state == "running":
        head = f"⚡ <b>{who} is working</b> · {ref}"
        tail = (f"Running for {took}. " if took else "") + "I’ll message you when it finishes."
    elif state == "completed":
        head = f"✅ <b>{who} finished</b> · {ref}"
        tail = f"Ran for {took}." if took else "Completed."
    elif state == "failed":
        head = f"❌ <b>{who} failed</b> · {ref}"
        tail = esc(task.get("error") or "Failed") + (f" after {took}." if took else ".")
    elif state == "cancelled":
        head = f"⏹ <b>Stopped</b> · {ref}"
        tail = "This task was cancelled."
    else:
        head = f"{STATE_ICONS.get(state, '❔')} <b>{esc(state.capitalize())}</b> · {ref}"
        tail = ""
    note = plan_note if state == "queued" else continuation_note(task)
    return "\n".join([head, "", *_where(task, project), *(["", tail] if tail else []), *([note] if note else [])])


def _excerpt(text: str, limit: int, from_end: bool) -> tuple[str, bool]:
    text = text.strip()
    if len(text) <= limit:
        return text, False
    return (("…" + text[-limit:]) if from_end else (text[:limit] + "…")), True


def finished_notice(task: dict, project: str | None = None) -> str:
    """The message sent when a task ends: its final card plus the start (or, for a failure, the end) of its output."""
    state = service.task_state(task)
    body = (task.get("response") or task.get("output") or "").strip()
    parts = [task_card(task, project)]
    if state == "failed":
        parts += ["", failure_advice(task)]
    if body and state in ("completed", "failed"):
        excerpt, cut = _excerpt(body, EXCERPT_CHARS, from_end=state == "failed")
        label = "Output (end)" if state == "failed" else "Result"
        parts += ["", f"<b>{label}:</b>", f"<pre>{esc(excerpt)}</pre>"]
        if cut:
            parts.append("<i>Shortened — tap Full result to read it all.</i>")
    elif state == "completed":
        parts += ["", "<i>The agent produced no output.</i>"]
    return "\n".join(parts)


def result_pages(task: dict) -> int:
    body = (task.get("response") or task.get("output") or "").strip()
    return max(1, -(-len(body) // RESULT_PAGE_CHARS))


def result_message(task: dict, page: int = 1) -> str:
    """One page of a task's full output. Long results are read page by page."""
    state = service.task_state(task)
    body = (task.get("response") or task.get("output") or "").strip()
    head = f"{STATE_ICONS.get(state, '❔')} <b>#{task['id']}</b> · {esc(agent_name(task.get('agent')))} · {STATE_WORDS.get(state, state)}"
    lines = [head, f"<b>Task:</b> {esc(title(task))}"]
    if state in ("queued", "running"):
        lines += ["", "No result yet — output is only available once the agent finishes."]
        return "\n".join(lines)
    if task.get("error") and state == "failed":
        lines.append(f"<b>Error:</b> {esc(task['error'])}")
    if not body:
        lines += ["", "<i>No output was recorded.</i>"]
        return "\n".join(lines)
    pages = result_pages(task)
    page = min(max(page, 1), pages)
    chunk = body[(page - 1) * RESULT_PAGE_CHARS: page * RESULT_PAGE_CHARS]
    lines += ["", f"<pre>{esc(chunk)}</pre>"]
    if pages > 1:
        lines.append(f"<i>Part {page} of {pages}</i>")
    return "\n".join(lines)


def task_line(task: dict, index: int | None = None) -> str:
    state = service.task_state(task)
    prefix = f"{index}. " if index else ""
    where = f" · {esc(task['session_id'])}" if task.get("session_id") else ""
    when = ago(task.get("completed_at") or task.get("created_at"))
    return (f"{prefix}{STATE_ICONS.get(state, '❔')} <b>#{task['id']}</b> {esc(title(task, 70))}\n"
            f"     {esc(agent_name(task.get('agent')))}{where} · {when}")


def session_state(session: dict) -> tuple[str, str]:
    if session.get("running"):
        return "⚡", "busy"
    if session.get("pending"):
        return "📥", "queued"
    return "💤", "idle"


def session_line(session: dict, index: int) -> str:
    icon, word = session_state(session)
    count = session["task_count"]
    return (f"{index}. {icon} <b>{esc(session['session_id'])}</b> — {word}\n"
            f"     {esc(agent_name(session.get('agent')))} · {count} task{'s' if count != 1 else ''} · {ago(session.get('latest'))}")


def session_card(session: dict, latest_task: dict | None, project: str | None) -> str:
    icon, word = session_state(session)
    lines = [f"{icon} <b>{esc(session['session_id'])}</b> — {word}", ""]
    if project:
        lines.append(f"<b>Project:</b> {esc(project)}")
    lines.append(f"<b>Agent:</b> {esc(agent_name(session.get('agent')))} (most recent)")
    if session.get("working_dir"):
        lines.append(f"<code>{esc(session['working_dir'])}</code>")
    lines.append(f"<b>Tasks:</b> {session['task_count']} · last activity {ago(session.get('latest'))}")
    if latest_task:
        state = service.task_state(latest_task)
        lines += ["", f"<b>Latest:</b> {STATE_ICONS.get(state, '❔')} #{latest_task['id']} {esc(title(latest_task, 80))} — {STATE_WORDS.get(state, state)}"]
    return "\n".join(lines)


HELP_TEXT = (
    "<b>Just tell me what you need.</b> For example:\n\n"
    "• <i>Ask Claude to review the API in Zerp</i>\n"
    "• <i>Continue where we stopped</i>\n"
    "• <i>What’s running?</i>\n"
    "• <i>Show my sessions</i> — then <i>continue the second one</i>\n"
    "• <i>What did it say?</i>\n"
    "• <i>Stop the current task</i>\n"
    "• <i>What are my templates / schedules?</i>\n"
    "• <i>Retry the failed tasks.</i>\n"
    "• <i>Add a project called IngestLMS at /home/me/ingestlms</i>\n\n"
    "📎 Send one or more images with your request as the caption (or send them first, then say what to do) "
    "and the agent gets them too.\n\n"
    "I remember the project, session and agent we’re working with, and I’ll ask when something is unclear.\n\n"
    "The original commands still work: /task /sessions /status /processes /register /check /done /stop /agents /templates /schedules"
)
