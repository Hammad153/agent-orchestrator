"""Flask web dashboard for the Agent Orchestrator.

Pages are thin server-rendered shells (templates/) that hydrate from the JSON
API below; all presentation lives in static/.
"""

from __future__ import annotations

import functools
import json
import os
import secrets
import shlex
import shutil
import time
from collections import defaultdict, deque
from datetime import timedelta
from urllib.parse import urlsplit
from werkzeug.middleware.proxy_fix import ProxyFix

import db
import logging_config
from flask import Flask, abort, jsonify, redirect, render_template, request, send_file, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

import agents as agent_registry
import app as background
import attachments
import service
from db import (
    DEPEND_ALWAYS,
    DEPEND_ON_FAILURE,
    DEPEND_ON_SUCCESS,
    PRIORITY_HIGH,
    PRIORITY_LOW,
    PRIORITY_NORMAL,
    SessionBusyError,
    TaskRunningError,
    UnknownAttachmentError,
    add_schedule,
    add_task,
    add_template,
    complete_task,
    delete_schedule,
    delete_session,
    delete_task,
    delete_template,
    execute_template,
    get_agent_stats,
    get_audit_log,
    get_attachment,
    get_children_tasks,
    get_health,
    get_metrics,
    get_schedule,
    get_session_summaries,
    get_task_attachments,
    get_task_by_id,
    get_task_counts,
    get_template,
    get_tasks,
    init_db,
    list_schedules,
    list_templates,
    reset_task_for_retry,
    set_task_dependency,
    set_task_priority,
    update_schedule,
    update_template,
    validate_cron,
)

logger = logging_config.get_logger(__name__)

init_db()
background.start_background_worker()

app = Flask(__name__)
# One upload carries at most a task's worth of images; anything bigger is refused unread.
app.config["MAX_CONTENT_LENGTH"] = attachments.MAX_IMAGES_PER_TASK * attachments.MAX_IMAGE_BYTES + 1024 * 1024

# Trusted proxy configuration — only enable when the deployment explicitly
# configures TRUSTED_PROXY_COUNT.  Without it, request.is_secure will be False
# even behind a TLS‑terminating reverse proxy, and cookies would lack the
# Secure attribute.
trusted_proxy_count = os.getenv("TRUSTED_PROXY_COUNT", "")
if trusted_proxy_count:
    try:
        trusted = int(trusted_proxy_count)
        if trusted > 0:
            app.wsgi_app = ProxyFix(app.wsgi_app, x_for=trusted, x_proto=trusted, x_host=trusted, x_port=trusted, x_prefix=trusted)
    except ValueError:
        logger.warning("TRUSTED_PROXY_COUNT must be an integer; ignoring")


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
                    value = value.strip()
                    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                        value = value[1:-1]
                    os.environ.setdefault(key.strip(), value)


load_env()

# Ensure .env file has restrictive permissions so secrets cannot be read
# by other processes or users on a shared machine.
env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if os.path.exists(env_path):
    try:
        os.chmod(env_path, 0o600)
    except OSError:
        pass

app.secret_key = os.getenv("FLASK_SECRET_KEY") or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=timedelta(hours=12))
app.config["SESSION_COOKIE_SECURE"] = os.getenv("DASHBOARD_COOKIE_SECURE", "").lower() in ("1", "true", "yes")
DASHBOARD_USERNAME = os.getenv("DASHBOARD_USERNAME", "admin").strip()
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD")
_CONFIGURED_PASSWORD_HASH = os.getenv("DASHBOARD_PASSWORD_HASH") or (
    generate_password_hash(DASHBOARD_PASSWORD, method="scrypt") if DASHBOARD_PASSWORD else None
)
_DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_urlsafe(32), method="scrypt")
_LOGIN_ATTEMPTS: defaultdict[str, deque[float]] = defaultdict(deque)
_LOGIN_WINDOW_SECONDS = 900
_LOGIN_MAX_ATTEMPTS = 10


def _is_authorized() -> bool:
    session_id = session.get("auth_session_id")
    return bool(session.get("authenticated") is True and session_id and db.dashboard_auth_session_is_valid(session_id))


def _unauthorized():
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "authentication required"}), 401
    return redirect(url_for("login", next=request.full_path if request.query_string else request.path))


def _safe_next(value: str | None) -> str:
    if not value:
        return url_for("index")
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc or "\\" in value or not value.startswith("/") or value.startswith("//"):
        return url_for("index")
    return value


def _login_limited() -> bool:
    now = time.monotonic()
    attempts = _LOGIN_ATTEMPTS[request.remote_addr or "unknown"]
    while attempts and attempts[0] <= now - _LOGIN_WINDOW_SECONDS:
        attempts.popleft()
    return len(attempts) >= _LOGIN_MAX_ATTEMPTS


@app.before_request
def _configure_session_cookie_secure():
    # If the user explicitly configured DASHBOARD_COOKIE_SECURE in .env,
    # honor that choice and do not overwrite it based on the current request.
    # This preserves the operator's intentional production setting.
    if os.getenv("DASHBOARD_COOKIE_SECURE") is not None:
        return
    # Not explicitly configured — derive from the current request.
    # With ProxyFix configured (via TRUSTED_PROXY_COUNT), request.is_secure
    # correctly reflects HTTPS even behind a TLS‑terminating reverse proxy.
    app.config["SESSION_COOKIE_SECURE"] = bool(request.is_secure)


@app.route("/login", methods=["GET", "POST"])
def login():
    if _is_authorized() and request.method == "GET":
        return redirect(_safe_next(request.args.get("next")))
    error = None
    if not session.get("csrf_token"):
        session["csrf_token"] = secrets.token_urlsafe(32)
    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        # Coerce to string and strip; reject bare bytes or non-string types
        # that could cause downstream 500 errors with non-ASCII payloads.
        if not isinstance(username, str):
            username = str(username)
        username = username.strip()
        if not isinstance(password, str):
            password = str(password)
        if not secrets.compare_digest(request.form.get("csrf_token", ""), session.get("csrf_token", "")):
            error = "The sign-in form expired. Refresh the page and try again."
        elif _login_limited():
            error = "Too many sign-in attempts. Please wait a few minutes and try again."
        else:
            _LOGIN_ATTEMPTS[request.remote_addr or "unknown"].append(time.monotonic())
            configured_hash = _CONFIGURED_PASSWORD_HASH or _DUMMY_PASSWORD_HASH
            try:
                password_ok = check_password_hash(configured_hash, password) if password else False
            except (TypeError, ValueError):
                password_ok = False
            if _CONFIGURED_PASSWORD_HASH and secrets.compare_digest(username.strip(), DASHBOARD_USERNAME) and password_ok:
                session.clear()
                session.permanent = True
                session["authenticated"] = True
                session_id = secrets.token_urlsafe(32)
                db.create_dashboard_auth_session(session_id, int(time.time() + app.permanent_session_lifetime.total_seconds()))
                session["auth_session_id"] = session_id
                session["csrf_token"] = secrets.token_urlsafe(32)
                return redirect(_safe_next(request.form.get("next")))
            error = "Username or password is incorrect."
    return render_template("login.html", error=error, next_url=_safe_next(request.args.get("next") or request.form.get("next")))


@app.post("/logout")
def logout():
    if not _is_authorized():
        return _unauthorized()
    if not secrets.compare_digest(request.form.get("csrf_token", ""), session.get("csrf_token", "")):
        abort(400)
    db.delete_dashboard_auth_session(session["auth_session_id"])
    session.clear()
    return redirect(url_for("login"))


def require_auth(view_func):
    @functools.wraps(view_func)
    def decorated(*args, **kwargs):
        if not _is_authorized():
            return _unauthorized()
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            expected = session.get("csrf_token", "")
            supplied = request.headers.get("X-CSRF-Token", "")
            if not expected or not secrets.compare_digest(expected, supplied):
                return jsonify({"ok": False, "error": "invalid CSRF token"}), 400
        return view_func(*args, **kwargs)
    return decorated


AGENTS = sorted(agent_registry.list_adapters())

DEFAULT_TASK_LIMIT = 50
MAX_TASK_LIMIT = 500
PREVIEW_CHARS = 280
COMMAND_PREVIEW_CHARS = 600

# CLIs that agents.py registers only when the binary is on PATH.
OPTIONAL_CLI_AGENTS = ("claude", "codex")

# Uploads must carry this header. A form on another site cannot set it, so it
# cannot make a signed-in browser upload files here.
UPLOAD_HEADER = ("X-Requested-With", "orchestrator")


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
        "accepts_images": bool(adapter and adapter.accepts_images),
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


def _boot(page: str, **extra) -> dict:
    """What every page's scripts start from."""
    limits = {"max_count": attachments.MAX_IMAGES_PER_TASK, "max_bytes": attachments.MAX_IMAGE_BYTES,
              "types": list(attachments.ACCEPTED_MIME_TYPES)}
    return {"page": page, "agents": describe_agents(), "images": limits, **extra}


def _page(template: str, page: str, **boot):
    return render_template(template, page=page, boot=_boot(page, **boot))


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


@app.route("/templates")
@require_auth
def templates_page():
    return _page("templates.html", "templates")


@app.route("/schedules")
@require_auth
def schedules_page():
    return _page("schedules.html", "schedules")


@app.route("/audit")
@require_auth
def audit_page():
    return _page("audit.html", "audit")


@app.errorhandler(404)
def not_found(_error):
    if not _is_authorized():
        return _unauthorized()  # unknown paths reveal nothing to unauthenticated users
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "not found"}), 404
    return render_template("404.html", page="404", boot=_boot("404")), 404


@app.errorhandler(413)
def too_large(_error):
    return jsonify({"ok": False, "error": "That upload is too large."}), 413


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
    attachment_ids = data.get("attachment_ids") or []
    if not isinstance(attachment_ids, list) or not all(isinstance(item, str) for item in attachment_ids):
        return jsonify({"ok": False, "error": "attachment_ids must be a list of strings"}), 400
    if len(attachment_ids) > attachments.MAX_IMAGES_PER_TASK:
        return jsonify({"ok": False, "error": f"A task takes at most {attachments.MAX_IMAGES_PER_TASK} images."}), 400
    if attachment_ids and not agent_registry.accepts_images(agent):
        return jsonify({"ok": False, "error": f"The {agent} agent can’t take images. Remove them or pick another agent."}), 400
    try:
        task_id = add_task(
            command,
            agent=agent,
            session_id=session_id,
            working_dir=working_dir,
            env_vars=env_vars,
            parent_task_id=parent_task_id,
            attachment_ids=attachment_ids,
        )
    except UnknownAttachmentError:
        return jsonify({"ok": False, "error": "An attached image is no longer available. Attach it again."}), 400
    return jsonify({"ok": True, "task_id": task_id, "agent": agent, "session_id": session_id, "working_dir": working_dir})


@app.route("/api/attachments", methods=["POST"])
@require_auth
def api_upload_attachments():
    """Store images for a task that is about to be queued. Nothing is kept unless all are valid."""
    if request.headers.get(UPLOAD_HEADER[0]) != UPLOAD_HEADER[1]:
        return jsonify({"ok": False, "error": "uploads must come from the dashboard"}), 400
    files = request.files.getlist("files")
    if not files:
        return jsonify({"ok": False, "error": "no images were sent"}), 400
    if len(files) > attachments.MAX_IMAGES_PER_TASK:
        return jsonify({"ok": False, "error": f"A task takes at most {attachments.MAX_IMAGES_PER_TASK} images."}), 400
    blobs = []
    for upload in files:
        data = upload.read(attachments.MAX_IMAGE_BYTES + 1)
        try:
            attachments.check_image(data)
        except attachments.AttachmentError as error:
            return jsonify({"ok": False, "error": f"{upload.filename or 'An image'} can’t be attached: {error}."}), 400
        blobs.append((data, upload.filename))
    return jsonify({"ok": True, "attachments": [attachments.save_image(data, name) for data, name in blobs]})


@app.route("/api/attachments/<attachment_id>")
@require_auth
def api_get_attachment(attachment_id):
    row = get_attachment(attachment_id)
    if not row or not os.path.isfile(row["path"]):
        return jsonify({"ok": False, "error": "image not found"}), 404
    # The type was verified from the file's own bytes when it was stored.
    response = send_file(row["path"], mimetype=row["mime"], download_name=row["name"], max_age=3600)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, max-age=3600"
    return response


@app.route("/api/task/<int:task_id>")
@require_auth
def api_get_task(task_id):
    task = get_task_by_id(task_id)
    if not task:
        return jsonify({"ok": False, "error": "task not found"}), 404
    children = get_children_tasks(task_id)
    images = [attachments.public(row) for row in get_task_attachments(task_id)]
    # Redact env_var values — return only safe metadata (names/flag), never
    # expose secret values through the API.
    if task.get("env_vars"):
        try:
            parsed = json.loads(task["env_vars"])
            if isinstance(parsed, dict):
                for key in parsed:
                    parsed[key] = "<redacted>"
                task["env_vars"] = json.dumps(parsed)
        except (json.JSONDecodeError, TypeError):
            task["env_vars"] = json.dumps({})
    return jsonify({"ok": True, "task": task, "children": children, "attachments": images})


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


@app.route("/api/health")
@require_auth
def api_health():
    """Operational health: distinguishes the dashboard being up from the worker
    actually being able to run tasks."""
    return jsonify({"ok": True, **get_health()})


@app.route("/api/metrics")
@require_auth
def api_metrics():
    """Operational metrics: task counts, durations, retries, workers, schedules."""
    return jsonify({"ok": True, **get_metrics()})


@app.route("/api/audit")
@require_auth
def api_audit():
    """Recent audit trail events."""
    limit = request.args.get("limit", 100, type=int)
    limit = max(1, min(limit, 500))
    return jsonify({"ok": True, "events": get_audit_log(limit)})


# ---------------------------------------------------------------- task templates


def _compact_template(template: dict) -> dict:
    """Template safe for listings: env values are never echoed back."""
    compact = dict(template)
    if compact.get("env_vars"):
        try:
            env = json.loads(compact["env_vars"])
            compact["env_vars"] = {k: "••••••••" for k in env}
            compact["has_env"] = True
        except (ValueError, TypeError):
            compact["has_env"] = True
    else:
        compact["has_env"] = False
        compact.pop("env_vars", None)
    return compact


@app.route("/api/templates", methods=["GET"])
@require_auth
def api_list_templates():
    return jsonify({"ok": True, "templates": [_compact_template(t) for t in list_templates()]})


@app.route("/api/templates", methods=["POST"])
@require_auth
def api_create_template():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "request body must be a JSON object"}), 400
    name = str(data.get("name") or "").strip()
    command = str(data.get("command") or "").strip()
    agent = data.get("agent", "shell")
    if not name:
        return jsonify({"ok": False, "error": "name required"}), 400
    if not command:
        return jsonify({"ok": False, "error": "command required"}), 400
    # Validate agent — reject unknown/malformed identifiers.
    if not agent_registry.validate_agent(agent):
        return jsonify({"ok": False, "error": f"agent must be one of {', '.join(agent_registry.list_adapters())}"}), 400
    session_id = str(data.get("session_id") or "").strip() or None
    working_dir = str(data.get("working_dir") or "").strip() or None
    env_vars = data.get("env_vars")
    if env_vars is not None and not isinstance(env_vars, dict):
        return jsonify({"ok": False, "error": "env_vars must be an object"}), 400
    max_retries = data.get("max_retries")
    if max_retries is not None:
        try:
            max_retries = max(0, int(max_retries))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "max_retries must be an integer"}), 400
    priority = data.get("priority", PRIORITY_NORMAL)
    if priority not in (PRIORITY_LOW, PRIORITY_NORMAL, PRIORITY_HIGH):
        priority = PRIORITY_NORMAL
    try:
        template_id = add_template(
            name, command, agent=agent, working_dir=working_dir, session_id=session_id,
            env_vars=env_vars, max_retries=max_retries, priority=priority,
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.exception("template creation failed")
        return jsonify({"ok": False, "error": f"could not create template: {exc}"}), 400
    return jsonify({"ok": True, "template_id": template_id}), 201


@app.route("/api/templates/<int:template_id>")
@require_auth
def api_get_template(template_id):
    template = get_template(template_id)
    if not template:
        return jsonify({"ok": False, "error": "template not found"}), 404
    return jsonify({"ok": True, "template": _compact_template(template)})


@app.route("/api/templates/<int:template_id>", methods=["PATCH"])
@require_auth
def api_update_template(template_id):
    if not get_template(template_id):
        return jsonify({"ok": False, "error": "template not found"}), 404
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "request body must be a JSON object"}), 400
    fields = {}
    for key in ("name", "description", "command", "agent", "working_dir", "session_id",
                "max_retries", "priority"):
        if key in data:
            fields[key] = data[key]
    if "env_vars" in data:
        env_vars = data["env_vars"]
        if env_vars is not None and not isinstance(env_vars, dict):
            return jsonify({"ok": False, "error": "env_vars must be an object"}), 400
        fields["env_vars"] = env_vars
    # Validate agent — reject unknown/malformed identifiers.
    if not agent_registry.validate_agent(fields["agent"]):
        return jsonify({"ok": False, "error": f"agent must be one of {', '.join(agent_registry.list_adapters())}"}), 400
        return jsonify({"ok": False, "error": "invalid agent"}), 400
    if "priority" in fields and fields["priority"] not in (PRIORITY_LOW, PRIORITY_NORMAL, PRIORITY_HIGH):
        return jsonify({"ok": False, "error": "invalid priority"}), 400
    if not update_template(template_id, **fields):
        return jsonify({"ok": False, "error": "nothing to update"}), 400
    db.audit_log("template_updated", "task_template", template_id, None, {"fields": list(fields)})
    return jsonify({"ok": True})


@app.route("/api/templates/<int:template_id>", methods=["DELETE"])
@require_auth
def api_delete_template(template_id):
    if not get_template(template_id):
        return jsonify({"ok": False, "error": "template not found"}), 404
    delete_template(template_id)
    db.audit_log("template_deleted", "task_template", template_id, None)
    return jsonify({"ok": True})


@app.route("/api/templates/<int:template_id>/execute", methods=["POST"])
@require_auth
def api_execute_template(template_id):
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "request body must be a JSON object"}), 400
    overrides = data.get("overrides") or {}
    if not isinstance(overrides, dict):
        return jsonify({"ok": False, "error": "overrides must be an object"}), 400
    try:
        task_id = execute_template(template_id, overrides)
    except ValueError as exc:
        return jsonify({"ok": False, "error": "template not found"}), 404
    except db.UnknownAttachmentError:
        return jsonify({"ok": False, "error": "An attached image is no longer available. Attach it again."}), 400
    return jsonify({"ok": True, "task_id": task_id})


# -------------------------------------------------------------------- schedules


@app.route("/api/schedules", methods=["GET"])
@require_auth
def api_list_schedules():
    return jsonify({"ok": True, "schedules": list_schedules()})


@app.route("/api/schedules", methods=["POST"])
@require_auth
def api_create_schedule():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "request body must be a JSON object"}), 400
    name = str(data.get("name") or "").strip()
    cron_expr = str(data.get("cron_expr") or "").strip()
    command = str(data.get("command") or "").strip()
    agent = data.get("agent", "shell")
    if not name:
        return jsonify({"ok": False, "error": "name required"}), 400
    if not validate_cron(cron_expr):
        return jsonify({"ok": False, "error": "invalid cron expression"}), 400
    if not command:
        return jsonify({"ok": False, "error": "command required"}), 400
    # Validate agent — reject unknown/malformed identifiers.
    if not agent_registry.validate_agent(agent):
        return jsonify({"ok": False, "error": f"agent must be one of {', '.join(agent_registry.list_adapters())}"}), 400
        return jsonify({"ok": False, "error": "invalid agent"}), 400
    timezone = str(data.get("timezone") or "UTC").strip() or "UTC"
    session_id = str(data.get("session_id") or "").strip() or None
    working_dir = str(data.get("working_dir") or "").strip() or None
    env_vars = data.get("env_vars")
    if env_vars is not None and not isinstance(env_vars, dict):
        return jsonify({"ok": False, "error": "env_vars must be an object"}), 400
    max_retries = data.get("max_retries")
    if max_retries is not None:
        try:
            max_retries = max(0, int(max_retries))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "max_retries must be an integer"}), 400
    priority = data.get("priority", PRIORITY_NORMAL)
    if priority not in (PRIORITY_LOW, PRIORITY_NORMAL, PRIORITY_HIGH):
        priority = PRIORITY_NORMAL
    enabled = bool(data.get("enabled", True))
    try:
        schedule_id = add_schedule(
            name, cron_expr, command, agent=agent, session_id=session_id, working_dir=working_dir,
            env_vars=env_vars, max_retries=max_retries, priority=priority, enabled=enabled,
            timezone=timezone,
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.exception("schedule creation failed")
        return jsonify({"ok": False, "error": "could not create schedule"}), 400
    return jsonify({"ok": True, "schedule_id": schedule_id}), 201


@app.route("/api/schedules/<int:schedule_id>")
@require_auth
def api_get_schedule(schedule_id):
    schedule = get_schedule(schedule_id)
    if not schedule:
        return jsonify({"ok": False, "error": "schedule not found"}), 404
    return jsonify({"ok": True, "schedule": schedule})


@app.route("/api/schedules/<int:schedule_id>", methods=["PATCH"])
@require_auth
def api_update_schedule(schedule_id):
    if not get_schedule(schedule_id):
        return jsonify({"ok": False, "error": "schedule not found"}), 404
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "request body must be a JSON object"}), 400
    fields = {}
    for key in ("name", "cron_expr", "timezone", "command", "agent", "session_id",
                "working_dir", "max_retries", "priority", "enabled"):
        if key in data:
            fields[key] = data[key]
    if "cron_expr" in fields and not validate_cron(fields["cron_expr"]):
        return jsonify({"ok": False, "error": "invalid cron expression"}), 400
    # Validate agent — reject unknown/malformed identifiers.
    if not agent_registry.validate_agent(fields["agent"]):
        return jsonify({"ok": False, "error": f"agent must be one of {', '.join(agent_registry.list_adapters())}"}), 400
        return jsonify({"ok": False, "error": "invalid agent"}), 400
    if "priority" in fields and fields["priority"] not in (PRIORITY_LOW, PRIORITY_NORMAL, PRIORITY_HIGH):
        return jsonify({"ok": False, "error": "invalid priority"}), 400
    if "env_vars" in fields:
        env_vars = fields["env_vars"]
        if env_vars is not None and not isinstance(env_vars, dict):
            return jsonify({"ok": False, "error": "env_vars must be an object"}), 400
    if not update_schedule(schedule_id, **fields):
        return jsonify({"ok": False, "error": "nothing to update"}), 400
    db.audit_log("schedule_updated", "task_schedule", schedule_id, None, {"fields": list(fields)})
    return jsonify({"ok": True})


@app.route("/api/schedules/<int:schedule_id>", methods=["DELETE"])
@require_auth
def api_delete_schedule(schedule_id):
    if not get_schedule(schedule_id):
        return jsonify({"ok": False, "error": "schedule not found"}), 404
    delete_schedule(schedule_id)
    db.audit_log("schedule_deleted", "task_schedule", schedule_id, None)
    return jsonify({"ok": True})


@app.route("/api/schedules/<int:schedule_id>/run", methods=["POST"])
@require_auth
def api_run_schedule(schedule_id):
    """Manually trigger one execution of a schedule right away."""
    schedule = get_schedule(schedule_id)
    if not schedule:
        return jsonify({"ok": False, "error": "schedule not found"}), 404
    env_vars = json.loads(schedule["env_vars"]) if schedule["env_vars"] else None
    try:
        task_id = add_task(
            schedule["command"], agent=schedule["agent"],
            session_id=schedule["session_id"], working_dir=schedule["working_dir"],
            env_vars=env_vars, max_retries=schedule["max_retries"],
            priority=schedule["priority"], actor="scheduler",
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.exception("manual schedule run failed")
        return jsonify({"ok": False, "error": "could not run schedule"}), 400
    db.mark_schedule_run(schedule_id, succeeded=True)
    db.audit_log("schedule_manually_run", "task_schedule", schedule_id, None, {"task_id": task_id})
    return jsonify({"ok": True, "task_id": task_id})


# ----------------------------------------------------------------- task priority


@app.route("/api/task/<int:task_id>/priority", methods=["PATCH"])
@require_auth
def api_set_task_priority(task_id):
    if not get_task_by_id(task_id):
        return jsonify({"ok": False, "error": "task not found"}), 404
    data = request.get_json(silent=True) or {}
    priority = data.get("priority")
    if priority not in (PRIORITY_LOW, PRIORITY_NORMAL, PRIORITY_HIGH):
        return jsonify({"ok": False, "error": "priority must be low, normal or high"}), 400
    if not set_task_priority(task_id, priority):
        return jsonify({"ok": False, "error": "only queued tasks can be re-prioritised"}), 409
    db.audit_log("task_priority_changed", "task", task_id, None, {"priority": priority})
    return jsonify({"ok": True})


# ------------------------------------------------------------- task dependency


@app.route("/api/task/<int:task_id>/dependency", methods=["PATCH"])
@require_auth
def api_set_task_dependency(task_id):
    if not get_task_by_id(task_id):
        return jsonify({"ok": False, "error": "task not found"}), 404
    data = request.get_json(silent=True) or {}
    depends_on = data.get("depends_on_task_id")
    if depends_on is not None:
        try:
            depends_on = int(depends_on)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "depends_on_task_id must be an integer"}), 400
    condition = data.get("dependency_condition", DEPEND_ALWAYS)
    if condition not in (DEPEND_ALWAYS, DEPEND_ON_SUCCESS, DEPEND_ON_FAILURE):
        return jsonify({"ok": False, "error": "invalid dependency condition"}), 400
    if not set_task_dependency(task_id, depends_on, condition):
        return jsonify({"ok": False, "error": "cannot set dependency (self-reference, cycle, or missing task)"}), 409
    return jsonify({"ok": True})


# ------------------------------------------------------------------ bulk ops


@app.route("/api/tasks/bulk", methods=["POST"])
@require_auth
def api_bulk_tasks():
    """Cancel / retry / delete / mark-done for a selection of tasks.

    Operations are processed independently; partial failures are reported per
    task. Destructive actions require ``confirm: true``. Running tasks are
    stopped before deletion.
    """
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "request body must be a JSON object"}), 400
    task_ids = data.get("task_ids") or []
    action = data.get("action")
    confirm = bool(data.get("confirm"))
    if not isinstance(task_ids, list) or not all(isinstance(i, int) for i in task_ids):
        return jsonify({"ok": False, "error": "task_ids must be a list of integers"}), 400
    if action not in ("cancel", "retry", "delete", "done"):
        return jsonify({"ok": False, "error": "action must be cancel, retry, delete or done"}), 400
    if action in ("delete", "done") and not confirm:
        return jsonify({"ok": False, "error": "confirmation required for this action"}), 400

    results = []
    for task_id in task_ids:
        task = get_task_by_id(task_id)
        if not task:
            results.append({"task_id": task_id, "ok": False, "error": "not found"})
            continue
        state = service.task_state(task)
        try:
            if action == "cancel":
                outcome = service.stop_task(task_id)
                results.append({"task_id": task_id, "ok": True, "outcome": outcome})
                db.audit_log("task_cancelled", "task", task_id, None, {"outcome": outcome})
            elif action == "retry":
                if state not in ("failed", "cancelled"):
                    results.append({"task_id": task_id, "ok": False, "error": "only failed or cancelled tasks can be retried"})
                    continue
                if not reset_task_for_retry(task_id):
                    results.append({"task_id": task_id, "ok": False, "error": "could not retry"})
                    continue
                db.audit_log("task_retried", "task", task_id, None, {"manual": True})
                results.append({"task_id": task_id, "ok": True, "outcome": "requeued"})
            elif action == "delete":
                if state == "running":
                    service.stop_task(task_id)
                try:
                    delete_task(task_id)
                    results.append({"task_id": task_id, "ok": True})
                    db.audit_log("task_deleted", "task", task_id, None)
                except TaskRunningError:
                    results.append({"task_id": task_id, "ok": False, "error": "still running"})
            elif action == "done":
                if state == "running":
                    results.append({"task_id": task_id, "ok": False, "error": "running tasks cannot be marked done"})
                    continue
                complete_task(task_id, output="Marked done via dashboard bulk action")
                results.append({"task_id": task_id, "ok": True})
                db.audit_log("task_marked_done", "task", task_id, None)
        except Exception as exc:  # process independently, report partial failures
            logger.exception("bulk %s on task %s failed", action, task_id)
            results.append({"task_id": task_id, "ok": False, "error": str(exc)})
    all_ok = all(r["ok"] for r in results)
    return jsonify({"ok": all_ok, "results": results})


@app.after_request
def _secure_headers(response):
    # Content-Security-Policy: restrict sources; allow inline scripts only for
    # the embedded boot JSON and inline event handlers that can't be moved to
    # static files yet.  The bulk of inline JS has been moved to static/ to
    # enable a stricter policy.
    response.headers["Content-Security-Policy"] = (
        "default-src 'self';"
        " script-src 'self';"
        " style-src 'self' 'unsafe-inline';  # dynamic skeleton widths"
        " img-src 'self' data: https:;"
        " connect-src 'self' https://api.example.com;"
        " font-src 'self';"
        " object-src 'none';"
        " frame-ancestors 'none';"
    )
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if (
        os.getenv("DASHBOARD_COOKIE_SECURE", "").lower() in ("1", "true", "yes")
        or os.getenv("FLASK_ENV") == "production"
    ):
        if response.headers.get("X-Forwarded-Proto") == "https" or request.is_secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains; preload"
    return response


if __name__ == "__main__":
    # Listens on every interface on purpose: the dashboard is opened from a phone
    # over the LAN / Tailscale, and every route requires the dashboard password.
    app.run(host="127.0.0.1", port=int(os.getenv("PORT", "5000")), debug=False)  # noqa: S104
