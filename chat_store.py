"""Persistence for the Telegram conversation layer.

Holds what the chat needs to remember between messages (context, button
payloads, which Telegram message tracks which task), the de-duplication log for
Telegram updates, and the project registry (name -> working directory).
"""

from __future__ import annotations

import json
import os
import re
import time
from difflib import get_close_matches

from db import transaction

REF_TTL_SECONDS = 7 * 24 * 3600
UPDATE_LOG_TTL_SECONDS = 2 * 24 * 3600
FUZZY_CUTOFF = 0.8
MIN_PARTIAL_CHARS = 4


def init() -> None:
    with transaction() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS chat_context (
                chat_id TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS telegram_updates (
                update_key TEXT PRIMARY KEY, seen_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chat_refs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL,
                payload TEXT NOT NULL, created_at REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS task_watch (
                task_id INTEGER PRIMARY KEY, state TEXT NOT NULL, chat_id TEXT,
                message_id INTEGER, updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS projects (
                name TEXT PRIMARY KEY, working_dir TEXT NOT NULL, default_agent TEXT,
                updated_at REAL NOT NULL
            );
            """
        )


# ------------------------------------------------------------------ owner


def claim_owner(key: str, chat_id: str) -> bool:
    """Make this chat the bot's owner if — and only if — it has none. Atomic."""
    with transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM config WHERE key=?", (key,)).fetchone()
        if row and row["value"]:
            return False
        conn.execute("INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)", (key, str(chat_id)))
        return True


# ---------------------------------------------------------------- context


def load_context(chat_id: str) -> dict:
    with transaction() as conn:
        row = conn.execute("SELECT data FROM chat_context WHERE chat_id=?", (str(chat_id),)).fetchone()
    if not row:
        return {}
    try:
        data = json.loads(row["data"])
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def save_context(chat_id: str, context: dict) -> None:
    with transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO chat_context (chat_id, data, updated_at) VALUES (?, ?, ?)",
            (str(chat_id), json.dumps(context), time.time()),
        )


# ----------------------------------------------------------- idempotency


def claim_update(update_key: str) -> bool:
    """Record a Telegram update. False means it was already handled (a retry)."""
    now = time.time()
    with transaction() as conn:
        conn.execute("DELETE FROM telegram_updates WHERE seen_at < ?", (now - UPDATE_LOG_TTL_SECONDS,))
        cur = conn.execute(
            "INSERT OR IGNORE INTO telegram_updates (update_key, seen_at) VALUES (?, ?)", (update_key, now)
        )
        return cur.rowcount == 1


# ------------------------------------------------------- button payloads


def put_ref(chat_id: str, payload: dict) -> str:
    """Store a button's payload server-side and return a short id for callback_data."""
    now = time.time()
    with transaction() as conn:
        conn.execute("DELETE FROM chat_refs WHERE created_at < ?", (now - REF_TTL_SECONDS,))
        cur = conn.execute(
            "INSERT INTO chat_refs (chat_id, payload, created_at) VALUES (?, ?, ?)",
            (str(chat_id), json.dumps(payload), now),
        )
        return str(cur.lastrowid)


def take_ref(chat_id: str, ref_id: str) -> dict | None:
    """Fetch a button payload. Payloads marked `once` can only be taken one time."""
    try:
        numeric_id = int(ref_id)
    except (TypeError, ValueError):
        return None
    with transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")  # a double tap must not win twice
        row = conn.execute(
            "SELECT payload, used FROM chat_refs WHERE id=? AND chat_id=?", (numeric_id, str(chat_id))
        ).fetchone()
        if not row:
            return None
        payload = json.loads(row["payload"])
        if payload.get("once"):
            if row["used"]:
                return None
            conn.execute("UPDATE chat_refs SET used=1 WHERE id=?", (numeric_id,))
        return payload


# ------------------------------------------------------------ task watch


def get_watch(task_id: int) -> dict | None:
    with transaction() as conn:
        row = conn.execute("SELECT * FROM task_watch WHERE task_id=?", (task_id,)).fetchone()
        return dict(row) if row else None


def set_watch(task_id: int, state: str, chat_id: str | None = None, message_id: int | None = None) -> None:
    """Upsert the last state we told the chat about; keeps an existing message link."""
    with transaction() as conn:
        conn.execute(
            """
            INSERT INTO task_watch (task_id, state, chat_id, message_id, updated_at) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                state=excluded.state,
                chat_id=COALESCE(excluded.chat_id, task_watch.chat_id),
                message_id=COALESCE(excluded.message_id, task_watch.message_id),
                updated_at=excluded.updated_at
            """,
            (task_id, state, str(chat_id) if chat_id is not None else None, message_id, time.time()),
        )


def link_message(task_id: int, chat_id: str, message_id: int) -> None:
    """Remember which Telegram message shows this task, so it can be edited live."""
    with transaction() as conn:
        conn.execute(
            "UPDATE task_watch SET chat_id=?, message_id=?, updated_at=? WHERE task_id=?",
            (str(chat_id), message_id, time.time(), task_id),
        )


def open_watches() -> list[dict]:
    """Watched tasks we have not yet reported a final state for."""
    with transaction() as conn:
        rows = conn.execute("SELECT * FROM task_watch WHERE state IN ('new', 'queued', 'running')").fetchall()
        return [dict(r) for r in rows]


# --------------------------------------------------------------- projects


def _normalise(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text).lower())


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-") or "session"


def exact_name(reference: str, names: list[str]) -> str | None:
    """The one name that equals the reference, ignoring case and punctuation."""
    wanted = _normalise(reference)
    hits = [name for name in names if wanted and _normalise(name) == wanted]
    return hits[0] if len(hits) == 1 else None


def match_names(reference: str, names: list[str]) -> list[str]:
    """Names a spoken reference *might* mean: the exact one, else lookalikes.

    Lookalikes are only ever offered as choices — work is never routed to a
    name that merely resembles what the user said (see exact_name).
    """
    wanted = _normalise(reference)
    if not wanted:
        return []
    by_norm = {name: _normalise(name) for name in names}
    exact = [name for name, norm in by_norm.items() if norm == wanted]
    if exact:
        return exact

    def contains(short: str, long: str) -> bool:
        return len(short) >= MIN_PARTIAL_CHARS and short in long and len(short) * 2 >= len(long)

    partial = [name for name, norm in by_norm.items() if norm and (contains(wanted, norm) or contains(norm, wanted))]
    if partial:
        return partial
    close = get_close_matches(wanted, [n for n in by_norm.values() if len(n) >= MIN_PARTIAL_CHARS], n=3, cutoff=FUZZY_CUTOFF)
    return [name for name, norm in by_norm.items() if norm in close]


def is_usable_dir(path: str | None) -> bool:
    if not path:
        return False
    return os.path.isabs(path) and os.path.isdir(path)


def save_project(name: str, working_dir: str, default_agent: str | None = None) -> None:
    with transaction() as conn:
        conn.execute(
            """
            INSERT INTO projects (name, working_dir, default_agent, updated_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                working_dir=excluded.working_dir,
                default_agent=COALESCE(excluded.default_agent, projects.default_agent),
                updated_at=excluded.updated_at
            """,
            (name, working_dir, default_agent, time.time()),
        )


def list_projects() -> list[dict]:
    """Registered projects plus ones implied by task history (a directory tasks ran in).

    Only directories that exist are returned, so a mistyped path never becomes
    a project.
    """
    with transaction() as conn:
        saved = [dict(r) for r in conn.execute("SELECT name, working_dir, default_agent FROM projects ORDER BY updated_at DESC")]
        history = conn.execute(
            """
            SELECT working_dir, agent, MAX(created_at) AS latest FROM tasks
            WHERE working_dir IS NOT NULL AND status != 'registered'
            GROUP BY working_dir ORDER BY latest DESC
            """
        ).fetchall()
    projects = [p for p in saved if is_usable_dir(p["working_dir"])]
    known_dirs = {os.path.normpath(p["working_dir"]) for p in projects}
    taken = {p["name"].lower() for p in projects}
    for row in history:
        path = row["working_dir"]
        if not is_usable_dir(path) or os.path.normpath(path) in known_dirs:
            continue
        path = os.path.normpath(path)
        name = os.path.basename(path) or path
        if name.lower() in taken:  # two folders with the same name: qualify by parent
            name = f"{os.path.basename(os.path.dirname(path))}/{name}"
        projects.append({"name": name, "working_dir": path, "default_agent": row["agent"]})
        known_dirs.add(path)
        taken.add(name.lower())
    return projects


def find_projects(reference: str) -> list[dict]:
    projects = list_projects()
    names = match_names(reference, [p["name"] for p in projects])
    return [p for p in projects if p["name"] in names]


def project_for_dir(working_dir: str | None) -> dict | None:
    if not working_dir:
        return None
    wanted = os.path.normpath(working_dir)
    return next((p for p in list_projects() if os.path.normpath(p["working_dir"]) == wanted), None)
