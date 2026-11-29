"""Flask web dashboard for the Agent Orchestrator.

Pages are thin server-rendered shells (templates/) that hydrate from the JSON
API below; all presentation lives in static/.
"""

from __future__ import annotations

import functools
import os
import shlex
import shutil

from flask import Flask, abort, jsonify, render_template, request

import agents as agent_registry
import app as background
import service
from db import (
    SessionBusyError,
    TaskRunningError,
    add_task,
    complete_task,
    delete_session,
    delete_task,
    get_agent_stats,
    get_children_tasks,
    get_session_summaries,
    get_task_by_id,
    get_task_counts,
    get_tasks,
    init_db,
)

init_db()
background.start_background_worker()

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "dev-secret-change-me")


def load_env():
    """Manually load .env file into environment."""
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    key, value = line.split("=", 1)
                    os.environ.setdefault(key.strip(), value.strip())


load_env()

DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD")
if not DASHBOARD_PASSWORD:
    print("WARNING: DASHBOARD_PASSWORD not set. Dashboard is unprotected!")


def _is_authorized() -> bool:
    auth = request.authorization
    return auth is not None and auth.password == DASHBOARD_PASSWORD


def _unauthorized():
    return (
        "Unauthorized",
        401,
        {"WWW-Authenticate": 'Basic realm="Agent Orchestrator"'},
    )


def require_auth(view_func):
    @functools.wraps(view_func)
    def decorated(*args, **kwargs):
        if not _is_authorized():
            return _unauthorized()
        return view_func(*args, **kwargs)
    return decorated


AGENTS = sorted(agent_registry.list_adapters())

DEFAULT_TASK_LIMIT = 50
MAX_TASK_LIMIT = 500
PREVIEW_CHARS = 280
COMMAND_PREVIEW_CHARS = 600

# CLIs that agents.py registers only when the binary is on PATH.
OPTIONAL_CLI_AGENTS = ("claude", "codex")


def worker_running() -> bool:
    return background.worker_running()


# ---------------------------------------------------------------- helpers


def _describe_adapter(name: str) -> dict:
    """Describe a registered adapter from its real configuration."""
    adapter = agent_registry.get_adapter(name)
    binary = None
    if isinstance(adapter, agent_registry.CliAgent):
        binary = adapter.binary
        invocation = shlex.join([adapter.binary, *adapter.args_template, "--"]) + " <prompt>"
        summary = f"Sends your prompt to the {adapter.binary} CLI."
        kind = "cli"
    elif isinstance(adapter, agent_registry.OpencodeAgent):
        binary = "opencode"
        invocation = shlex.join(["opencode", "run", *adapter.args, "--"]) + " <prompt>"
        summary = "Sends your prompt to the OpenCode CLI."
        kind = "cli"
    elif isinstance(adapter, agent_registry.PythonAgent):
        invocation = "python:<module>:<function>"
        summary = "Imports a module and calls a function; its return value is the result."
        kind = "python"
    else:
        invocation = "sh -c <command>"
        summary = "Runs any shell command on this machine."
        kind = "shell"
    return {
        "name": name,
        "kind": kind,
        "summary": summary,
        "invocation": invocation,
        "binary": binary,
        "available": binary is None or shutil.which(binary) is not None,
        "timeout": getattr(adapter, "timeout", None),
    }


def describe_agents() -> list[dict]:
    return [_describe_adapter(name) for name in AGENTS]


def _trim(value: str | None, limit: int) -> str | None:
    if value is None or len(value) <= limit:
        return value
    return value[:limit] + "…"


def _compact_task(task: dict) -> dict:
    """List-friendly task: long text trimmed, env values never included."""
    compact = dict(task)
    compact["command"] = _trim(task.get("command"), COMMAND_PREVIEW_CHARS)
    for field in ("output", "response", "error"):
        compact[field] = _trim(task.get(field), PREVIEW_CHARS)
    compact["has_env"] = bool(compact.pop("env_vars", None))
    return compact


def _status_payload() -> dict:
    counts = get_task_counts()
    return {
        "counts": counts,
        "total": sum(counts.values()),
        "worker_running": worker_running(),
    }


def _page(template: str, page: str, **boot):
    boot_data = {"page": page, "agents": describe_agents(), **boot}
    return render_template(template, page=page, boot=boot_data)


# ------------------------------------------------------------------ pages


@app.route("/")
@require_auth
def index():
    return _page("overview.html", "overview")


@app.route("/tasks")
@require_auth
def tasks_page():
    return _page("tasks.html", "tasks")


@app.route("/task/<int:task_id>")
@require_auth
def task_detail(task_id):
    if not get_task_by_id(task_id):
        abort(404)
    return _page("task.html", "task", task_id=task_id)


@app.route("/sessions")
@require_auth
def sessions_page():
    return _page("sessions.html", "sessions")


@app.route("/sessions/<path:session_id>")
@require_auth
def session_detail(session_id):
    if not get_tasks(1, session_id=session_id):
        abort(404)
    return _page("session.html", "session", session_id=session_id)


@app.route("/agents")
@require_auth
def agents_page():
    return _page("agents.html", "agents")


@app.errorhandler(404)
def not_found(_error):
    if not _is_authorized():
        return _unauthorized()  # unknown paths reveal nothing without the password
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "not found"}), 404
    return render_template("404.html", page="404", boot={"page": "404", "agents": describe_agents()}), 404


# -------------------------------------------------------------------- api


@app.route("/api/status")
@require_auth
def api_status():
    return jsonify({"ok": True, **_status_payload()})


@app.route("/api/tasks")
@require_auth
def api_tasks():
    limit = request.args.get("limit", DEFAULT_TASK_LIMIT, type=int) or DEFAULT_TASK_LIMIT
    limit = max(1, min(limit, MAX_TASK_LIMIT))
    session_id = request.args.get("session") or None
    active_only = request.args.get("status") == "active"
    tasks = get_tasks(limit, session_id=session_id, active_only=active_only)
    if request.args.get("compact"):
        tasks = [_compact_task(t) for t in tasks]
    return jsonify({"tasks": tasks, "agents": AGENTS, **_status_payload()})


@app.route("/api/task", methods=["POST"])
@require_auth
def api_add_task():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "request body must be a JSON object"}), 400
    command = str(data.get("command") or "").strip()
    agent = data.get("agent", "shell")
    if not isinstance(agent, str) or not agent.strip():
        return jsonify({"ok": False, "error": "agent must be a non-empty string"}), 400
    session_id = str(data.get("session_id") or "").strip() or None
    working_dir = str(data.get("working_dir") or "").strip() or None
    env_vars = data.get("env_vars")
    parent_task_id = data.get("parent_task_id")
    if not command:
        return jsonify({"ok": False, "error": "command required"}), 400
    if env_vars is not None and not isinstance(env_vars, dict):
        return jsonify({"ok": False, "error": "env_vars must be an object"}), 400
    if parent_task_id is not None:
        if isinstance(parent_task_id, bool) or not isinstance(parent_task_id, int):
            return jsonify({"ok": False, "error": "parent_task_id must be an integer"}), 400
        if not get_task_by_id(parent_task_id):
            return jsonify({"ok": False, "error": "parent task not found"}), 404
    task_id = add_task(
        command,
        agent=agent,
        session_id=session_id,
        working_dir=working_dir,
        env_vars=env_vars,
        parent_task_id=parent_task_id,
    )
    return jsonify({"ok": True, "task_id": task_id, "agent": agent, "session_id": session_id, "working_dir": working_dir})


@app.route("/api/task/<int:task_id>")
@require_auth
def api_get_task(task_id):
    task = get_task_by_id(task_id)
    if not task:
        return jsonify({"ok": False, "error": "task not found"}), 404
    children = get_children_tasks(task_id)
    return jsonify({"ok": True, "task": task, "children": children})


@app.route("/api/task/<int:task_id>", methods=["DELETE"])
@require_auth
def api_delete_task(task_id):
    try:
        deleted = delete_task(task_id)
    except TaskRunningError:
        return jsonify({"ok": False, "error": "This task is still running. Wait for it to finish, or cancel it, then try again."}), 409
    if not deleted:
        return jsonify({"ok": False, "error": "task not found"}), 404
    return jsonify({"ok": True})


@app.route("/api/task/<int:task_id>/done", methods=["POST"])
@require_auth
def api_mark_done(task_id):
    complete_task(task_id, output="Marked done via dashboard")
    return jsonify({"ok": True})


@app.route("/api/task/<int:task_id>/cancel", methods=["POST"])
@require_auth
def api_cancel(task_id):
    outcome = service.stop_task(task_id)
    return jsonify({"ok": True, "outcome": outcome})


@app.route("/api/sessions")
@require_auth
def api_sessions():
    return jsonify({"ok": True, "sessions": get_session_summaries()})


@app.route("/api/sessions/<path:session_id>", methods=["DELETE"])
@require_auth
def api_delete_session(session_id):
    try:
        deleted = delete_session(session_id)
    except SessionBusyError:
        return jsonify({"ok": False, "error": "A task in this session is still running. Wait for it to finish, or cancel it, then try again."}), 409
    if deleted == 0:
        return jsonify({"ok": False, "error": "session not found"}), 404
    return jsonify({"ok": True, "deleted": deleted})


@app.route("/api/agents")
@require_auth
def api_agents():
    stats = get_agent_stats()
    agents = [{**agent, "stats": stats.get(agent["name"])} for agent in describe_agents()]
    missing = [name for name in OPTIONAL_CLI_AGENTS if name not in AGENTS]
    return jsonify({"ok": True, "agents": agents, "not_installed": missing})


if __name__ == "__main__":
    # Listens on every interface on purpose: the dashboard is opened from a phone
    # over the LAN / Tailscale, and every route requires the dashboard password.
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=False)  # noqa: S104
