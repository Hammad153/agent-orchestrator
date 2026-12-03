import contextlib
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime

DB_PATH = "orchestrator.db"
CANCELLED_ERROR = "cancelled"

# Task priorities. Normal is the default to preserve existing behaviour.
PRIORITY_LOW = "low"
PRIORITY_NORMAL = "normal"
PRIORITY_HIGH = "high"
PRIORITIES = (PRIORITY_LOW, PRIORITY_NORMAL, PRIORITY_HIGH)

# Dependency conditions for a task that depends on another task.
DEPEND_ALWAYS = "always"
DEPEND_ON_SUCCESS = "on_success"
DEPEND_ON_FAILURE = "on_failure"
DEPENDENCY_CONDITIONS = (DEPEND_ALWAYS, DEPEND_ON_SUCCESS, DEPEND_ON_FAILURE)

# Queue lease: only the worker that owns it may claim tasks and dispatch schedules.
QUEUE_LEASE_KEY = "queue_worker_owner"
LEASE_TTL_SECONDS = 45

# Default retry behaviour (overridable per task and via config).
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_INITIAL_DELAY_SECONDS = 5.0
DEFAULT_RETRY_MAX_DELAY_SECONDS = 300.0


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def transaction():
    conn = get_conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_dashboard_auth_session(session_id: str, expires_at: int) -> None:
    with transaction() as conn:
        conn.execute("DELETE FROM dashboard_auth_sessions WHERE expires_at <= ?", (int(time.time()),))
        conn.execute("INSERT INTO dashboard_auth_sessions (session_id, expires_at) VALUES (?, ?)", (session_id, expires_at))


def dashboard_auth_session_is_valid(session_id: str) -> bool:
    with transaction() as conn:
        row = conn.execute(
            "SELECT 1 FROM dashboard_auth_sessions WHERE session_id = ? AND expires_at > ?",
            (session_id, int(time.time())),
        ).fetchone()
    return row is not None


def delete_dashboard_auth_session(session_id: str) -> None:
    with transaction() as conn:
        conn.execute("DELETE FROM dashboard_auth_sessions WHERE session_id = ?", (session_id,))


def init_db():
    with transaction() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                command TEXT NOT NULL,
                agent TEXT DEFAULT 'shell',
                session_id TEXT,
                working_dir TEXT,
                env_vars TEXT,
                parent_task_id INTEGER,
                status TEXT DEFAULT 'pending',
                output TEXT,
                response TEXT,
                error TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                completed_at TIMESTAMP
            )
            """
        )
        # migrations for existing databases
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()]
        if "agent" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN agent TEXT DEFAULT 'shell'")
        if "response" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN response TEXT")
        if "session_id" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN session_id TEXT")
        if "working_dir" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN working_dir TEXT")
        # Set restrictive file permissions after ensuring the DB exists.
        # SQLite creates the database file; we lock it down so unprivileged
        # processes cannot read/write the data or the WAL/SHM files.
        db_path = DB_PATH
        try:
            os.chmod(db_path, 0o600)
        except OSError:
            pass
        # Also set permissions on WAL and SHM files if they exist.
        for suffix in ("-wal", "-shm"):
            w_path = db_path + suffix
            try:
                os.chmod(w_path, 0o600)
            except OSError:
                pass
        if "env_vars" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN env_vars TEXT")
        if "parent_task_id" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN parent_task_id INTEGER")
        if "pid" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN pid INTEGER")
        if "started_at" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN started_at TIMESTAMP")
        if "pid_token" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN pid_token TEXT")
        if "heartbeat_at" not in cols:
            # refreshed by the worker while it is running the task
            conn.execute("ALTER TABLE tasks ADD COLUMN heartbeat_at TIMESTAMP")
        if "continues" not in cols:
            # 1 = the user asked to carry on from earlier work in the session
            conn.execute("ALTER TABLE tasks ADD COLUMN continues INTEGER DEFAULT 0")
        if "continuation" not in cols:
            # how it actually ran: 'native' (agent's own session resumed) or 'context' (fresh run + summary)
            conn.execute("ALTER TABLE tasks ADD COLUMN continuation TEXT")
        if "priority" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN priority TEXT DEFAULT 'normal'")
        if "retry_count" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN retry_count INTEGER DEFAULT 0")
        if "max_retries" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN max_retries INTEGER DEFAULT 3")
        if "next_retry_at" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN next_retry_at TIMESTAMP")
        if "depends_on_task_id" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN depends_on_task_id INTEGER")
        if "dependency_condition" not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN dependency_condition TEXT DEFAULT 'always'")
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS tasks_status_idx ON tasks (status)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS tasks_priority_idx ON tasks (priority)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS tasks_next_retry_idx ON tasks (next_retry_at)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS tasks_depends_on_idx ON tasks (depends_on_task_id)
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agent_sessions (
                session_id TEXT NOT NULL,
                agent TEXT NOT NULL,
                working_dir TEXT,
                native_id TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (session_id, agent)
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dashboard_auth_sessions (
                session_id TEXT PRIMARY KEY,
                expires_at INTEGER NOT NULL
            )
            """
        )

        # ------------------------------------------------------------ workers
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS workers (
                id TEXT PRIMARY KEY,
                worker_id TEXT NOT NULL UNIQUE,
                role TEXT NOT NULL,
                started_at REAL NOT NULL,
                heartbeat_at REAL NOT NULL,
                last_seen_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS workers_worker_id_idx ON workers (worker_id)
            """
        )

        # ------------------------------------------------------------ audit log
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                resource_type TEXT NOT NULL,
                resource_id TEXT NOT NULL,
                actor TEXT,
                metadata TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS audit_log_created_idx ON audit_log (created_at)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS audit_log_resource_idx ON audit_log (resource_type, resource_id)
            """
        )

        # ------------------------------------------------------------ task templates
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS task_templates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT,
                command TEXT NOT NULL,
                agent TEXT NOT NULL DEFAULT 'shell',
                working_dir TEXT,
                session_id TEXT,
                env_vars TEXT,
                max_retries INTEGER DEFAULT 3,
                priority TEXT DEFAULT 'normal',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS task_templates_name_idx ON task_templates (name)
            """
        )

        # ------------------------------------------------------------ schedules
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS task_schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                cron_expr TEXT NOT NULL,
                timezone TEXT NOT NULL DEFAULT 'UTC',
                command TEXT NOT NULL,
                agent TEXT NOT NULL DEFAULT 'shell',
                session_id TEXT,
                working_dir TEXT,
                env_vars TEXT,
                max_retries INTEGER DEFAULT 3,
                priority TEXT DEFAULT 'normal',
                enabled INTEGER NOT NULL DEFAULT 1,
                last_run_at TIMESTAMP,
                next_run_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS task_schedules_next_run_idx ON task_schedules (next_run_at)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS task_schedules_enabled_idx ON task_schedules (enabled)
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agent_sessions (
                session_id TEXT NOT NULL,
                agent TEXT NOT NULL,
                working_dir TEXT,
                native_id TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (session_id, agent)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS attachments (
                id TEXT PRIMARY KEY,
                task_id INTEGER,
                name TEXT NOT NULL,
                path TEXT NOT NULL,
                mime TEXT NOT NULL,
                size INTEGER NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS attachments_task ON attachments (task_id)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS config (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )


# Every task row, plus how many images came with it.
_TASK_COLUMNS = "tasks.*, (SELECT COUNT(*) FROM attachments WHERE attachments.task_id = tasks.id) AS attachment_count"

def add_task(command: str, agent: str = "shell", session_id: str | None = None, working_dir: str | None = None,
             env_vars: dict | None = None, parent_task_id: int | None = None, continues: bool = False,
             attachment_ids: list[str] | None = None, max_retries: int | None = None,
             priority: str = PRIORITY_NORMAL, actor: str | None = None,
             depends_on_task_id: int | None = None,
             dependency_condition: str = DEPEND_ALWAYS) -> int:
    """Queue a task. Raises UnknownAttachmentError (queueing nothing) if an attachment id is not known."""
    if max_retries is None:
        max_retries = default_max_retries()
    if priority not in PRIORITIES:
        priority = PRIORITY_NORMAL
    if dependency_condition not in DEPENDENCY_CONDITIONS:
        dependency_condition = DEPEND_ALWAYS
    # A dependency must reference an existing task. (A brand-new task cannot yet
    # be part of a cycle; cycles are prevented when a dependency is set via
    # set_task_dependency.)
    if depends_on_task_id is not None:
        if not get_task_by_id(depends_on_task_id):
            raise ValueError(f"Dependency task #{depends_on_task_id} not found")
    env_json = json.dumps(env_vars) if env_vars else None
    with transaction() as conn:
        cur = conn.execute(
            """
            INSERT INTO tasks
              (command, agent, session_id, working_dir, env_vars, parent_task_id, continues,
               max_retries, priority, depends_on_task_id, dependency_condition, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
            """,
            (command, agent, session_id, working_dir, env_json, parent_task_id,
             1 if continues else 0, max_retries, priority, depends_on_task_id, dependency_condition),
        )
        task_id = cur.lastrowid
        if task_id is None:
            raise RuntimeError("the task was not stored")
        _attach(conn, task_id, attachment_ids or [])
        _audit(conn, "task_created", "task", task_id, actor,
               {"agent": agent, "session_id": session_id, "priority": priority,
                "parent_task_id": parent_task_id, "depends_on_task_id": depends_on_task_id})
        return task_id


# ------------------------------------------------------------ attachments


class UnknownAttachmentError(Exception):
    """Raised when a task names an attachment that does not exist (any more)."""


def add_attachment(attachment_id: str, name: str, path: str, mime: str, size: int) -> None:
    """Record a stored image that is not linked to a task yet."""
    with transaction() as conn:
        conn.execute(
            "INSERT INTO attachments (id, task_id, name, path, mime, size, created_at) VALUES (?, NULL, ?, ?, ?, ?, ?)",
            (attachment_id, name, path, mime, size, time.time()),
        )


def get_attachment(attachment_id: str) -> dict | None:
    with transaction() as conn:
        row = conn.execute("SELECT * FROM attachments WHERE id=?", (attachment_id,)).fetchone()
        return dict(row) if row else None


def get_task_attachments(task_id: int) -> list[dict]:
    """A task's images, in the order they were attached."""
    with transaction() as conn:
        rows = conn.execute("SELECT * FROM attachments WHERE task_id=? ORDER BY rowid", (task_id,)).fetchall()
        return [dict(r) for r in rows]


def _attach(conn, task_id: int, attachment_ids: list[str]) -> None:
    """Give a task these images.

    A fresh upload is linked as it is. One that already belongs to another task
    (a retry, "run again") is shared: the new task gets its own row for the same
    file, so deleting either task never takes the image away from the other.
    """
    for attachment_id in attachment_ids:
        row = conn.execute("SELECT * FROM attachments WHERE id=?", (attachment_id,)).fetchone()
        if row is None:
            raise UnknownAttachmentError(attachment_id)
        if row["task_id"] is None:
            conn.execute("UPDATE attachments SET task_id=? WHERE id=?", (task_id, attachment_id))
        else:
            conn.execute(
                "INSERT INTO attachments (id, task_id, name, path, mime, size, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (uuid.uuid4().hex, task_id, row["name"], row["path"], row["mime"], row["size"], time.time()),
            )


def _detach(conn, where: str, params: tuple) -> list[str]:
    """Delete attachment rows and return the files that nothing refers to any more."""
    paths = [r["path"] for r in conn.execute(f"SELECT DISTINCT path FROM attachments WHERE {where}", params)]  # noqa: S608 - built from constants
    conn.execute(f"DELETE FROM attachments WHERE {where}", params)  # noqa: S608 - built from constants
    return [p for p in paths if conn.execute("SELECT 1 FROM attachments WHERE path=? LIMIT 1", (p,)).fetchone() is None]


def _remove_files(paths: list[str]) -> None:
    for path in paths:
        with contextlib.suppress(OSError):
            os.remove(path)


def prune_orphan_attachments(seconds: int) -> int:
    """Remove images uploaded more than `seconds` ago that never went with a task."""
    with transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        paths = _detach(conn, "task_id IS NULL AND created_at < ?", (time.time() - seconds,))
    _remove_files(paths)
    return len(paths)


def touch_task(task_id: int) -> None:
    """The worker is still on this task."""
    with transaction() as conn:
        conn.execute("UPDATE tasks SET heartbeat_at=CURRENT_TIMESTAMP WHERE id=? AND status='running'", (task_id,))


def get_stale_running_tasks(seconds: int) -> list[dict]:
    """Running tasks no worker has vouched for in `seconds`. Compared in SQL, so always in UTC."""
    with transaction() as conn:
        rows = conn.execute(
            """
            SELECT * FROM tasks WHERE status='running'
              AND COALESCE(heartbeat_at, started_at, created_at) < datetime('now', ?)
            """,
            (f"-{int(seconds)} seconds",),
        ).fetchall()
        return [dict(r) for r in rows]


def set_task_continuation(task_id: int, mode: str | None) -> None:
    with transaction() as conn:
        conn.execute("UPDATE tasks SET continuation=? WHERE id=?", (mode, task_id))


def get_agent_session(session_id: str, agent: str) -> dict | None:
    """The agent's own conversation id for an orchestrator session, if one was recorded."""
    with transaction() as conn:
        row = conn.execute(
            "SELECT * FROM agent_sessions WHERE session_id=? AND agent=?", (session_id, agent)
        ).fetchone()
        return dict(row) if row else None


def set_agent_session(session_id: str, agent: str, working_dir: str | None, native_id: str) -> None:
    with transaction() as conn:
        conn.execute(
            """
            INSERT INTO agent_sessions (session_id, agent, working_dir, native_id, updated_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(session_id, agent) DO UPDATE SET
                working_dir=excluded.working_dir, native_id=excluded.native_id, updated_at=CURRENT_TIMESTAMP
            """,
            (session_id, agent, working_dir, native_id),
        )


def get_task_by_id(task_id: int):
    with transaction() as conn:
        row = conn.execute(
            f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id=?", (task_id,)  # noqa: S608 - built from a constant
        ).fetchone()
        return dict(row) if row else None


def get_children_tasks(parent_id: int):
    with transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE parent_task_id=? ORDER BY created_at DESC", (parent_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def get_pending_task():
    """Claim the oldest executable queued task and mark it running. Safe across workers.

    Selection is transactional (BEGIN IMMEDIATE) so two workers never claim the
    same task. A task is executable when:

    * it is pending,
    * any scheduled retry time has passed,
    * its dependency (if any) is satisfied,
    * no other task is running for the same session or working directory.

    Tasks are ordered by priority (high before normal before low) and then
    FIFO (created_at, id) within the same priority. Session- and folder-level
    serialization, dependency constraints and retry scheduling are all preserved.
    """
    with transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")  # two workers must never claim the same task
        # One task at a time per session and per folder: two agents must never
        # edit the same project concurrently, however many workers are running.
        row = conn.execute(
            """
            SELECT * FROM tasks AS t WHERE status='pending'
              AND (next_retry_at IS NULL OR next_retry_at <= datetime('now'))
              AND NOT EXISTS (
                SELECT 1 FROM tasks AS r WHERE r.status='running'
                  AND ((t.session_id IS NOT NULL AND r.session_id = t.session_id)
                    OR (t.working_dir IS NOT NULL AND r.working_dir = t.working_dir)))
              AND (
                t.depends_on_task_id IS NULL OR
                COALESCE((
                  SELECT CASE
                    WHEN d.id IS NULL THEN 1                       -- deleted parent: do not block forever
                    WHEN t.dependency_condition = 'on_success' AND d.status = 'completed' THEN 1
                    WHEN t.dependency_condition = 'on_failure' AND d.status = 'failed' THEN 1
                    WHEN t.dependency_condition = 'always' AND d.status IN ('completed', 'failed') THEN 1
                    ELSE 0
                  END
                  FROM tasks AS d WHERE d.id = t.depends_on_task_id
                ), 1) = 1
              )
            ORDER BY
              CASE t.priority
                WHEN 'high' THEN 3
                WHEN 'normal' THEN 2
                WHEN 'low' THEN 1
                ELSE 2
              END DESC,
              t.created_at, t.id
            LIMIT 1
            """
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE tasks SET status='running', started_at=CURRENT_TIMESTAMP, heartbeat_at=CURRENT_TIMESTAMP, "
                "next_retry_at=NULL, pid=NULL, pid_token=NULL WHERE id=?",
                (row["id"],),
            )
            return {**dict(row), "status": "running"}
        return None


def set_task_pid(task_id: int, pid: int, pid_token: str | None = None) -> bool:
    """Record the agent process of a running task so it can be stopped.

    Returns False if the task is no longer running (it was cancelled between
    being claimed and its process starting) — the caller must then kill it.
    """
    with transaction() as conn:
        cur = conn.execute(
            "UPDATE tasks SET pid=?, pid_token=? WHERE id=? AND status='running'", (pid, pid_token, task_id)
        )
        return cur.rowcount == 1


def cancel_task(task_id: int, output: str) -> dict | None:
    """Atomically cancel a queued or running task.

    Returns the task as it was just before (status, pid, pid_token), or None if
    it was not active — so a task that finished a moment ago is never overwritten.
    """
    with transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM tasks WHERE id=? AND status IN ('pending', 'running')", (task_id,)
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE tasks SET status='failed', output=?, error=?, completed_at=CURRENT_TIMESTAMP WHERE id=?",
            (output, CANCELLED_ERROR, task_id),
        )
        _audit(conn, "task_cancelled", "task", task_id, None, {"output": output})
        return dict(row)


def finish_task(task_id: int, output: str | None = None, response: str | None = None, error: str | None = None) -> bool:
    """Record a worker's result — only if the task is still running.

    Returns False when the task was cancelled or marked done in the meantime,
    so a late result never overwrites what the user decided.
    """
    status = "failed" if error else "completed"
    with transaction() as conn:
        cur = conn.execute(
            "UPDATE tasks SET status=?, output=?, response=?, error=?, completed_at=CURRENT_TIMESTAMP "
            "WHERE id=? AND status='running'",
            (status, output, response, error, task_id),
        )
        return cur.rowcount == 1


def complete_task(task_id: int, output: str | None = None, response: str | None = None, error: str | None = None):
    status = "failed" if error else "completed"
    with transaction() as conn:
        conn.execute(
            "UPDATE tasks SET status=?, output=?, response=?, error=?, completed_at=CURRENT_TIMESTAMP WHERE id=?",
            (status, output, response, error, task_id),
        )


def set_config(key: str, value: str):
    with transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)", (key, value)
        )


def get_config(key: str):
    with transaction() as conn:
        row = conn.execute("SELECT value FROM config WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None


def get_recent_tasks(limit: int = 10):
    with transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]


def get_session_status(session_id: str):
    """Return all tasks for a given session_id, newest first."""
    with transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE session_id=? ORDER BY created_at DESC",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def is_session_busy(session_id: str) -> bool:
    """Return True if any task for this session is currently running."""
    with transaction() as conn:
        row = conn.execute(
            "SELECT 1 FROM tasks WHERE session_id=? AND status='running' LIMIT 1",
            (session_id,),
        ).fetchone()
        return row is not None


def register_session(session_id: str, agent: str = "opencode", note: str | None = None):
    """Manually register an existing session that was started outside this orchestrator."""
    with transaction() as conn:
        conn.execute(
            """
            INSERT INTO tasks (command, agent, session_id, status, output)
            VALUES (?, ?, ?, 'registered', ?)
            """,
            (f"Registered session: {agent}", agent, session_id, note or ""),
        )


def get_all_sessions():
    """Return all distinct sessions with their latest task status."""
    with transaction() as conn:
        rows = conn.execute(
            """
            SELECT session_id, agent, status, MAX(created_at) as latest,
                   COUNT(*) as task_count
            FROM tasks
            WHERE session_id IS NOT NULL
            GROUP BY session_id
            ORDER BY latest DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]



# A cancelled task is stored as status='failed' with error='cancelled'.
_STATE_SQL = (
    "CASE WHEN status='failed' AND error='" + CANCELLED_ERROR + "' "
    "THEN 'cancelled' ELSE status END"
)


def get_tasks(limit: int = 50, session_id: str | None = None, active_only: bool = False) -> list[dict]:
    """Return the newest tasks, optionally one session's or only queued/running ones."""
    clauses: list[str] = []
    params: tuple = ()
    if session_id is not None:
        clauses.append("session_id=?")
        params = (session_id,)
    if active_only:
        clauses.append("status IN ('pending', 'running')")
    query = f"SELECT {_TASK_COLUMNS} FROM tasks"  # noqa: S608 - built from constants
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY created_at DESC, id DESC LIMIT ?"
    with transaction() as conn:
        rows = conn.execute(query, (*params, limit)).fetchall()
        return [dict(r) for r in rows]


def get_task_counts() -> dict[str, int]:
    """Return {state: count} across every task (cancelled split out of failed)."""
    with transaction() as conn:
        rows = conn.execute(
            f"SELECT {_STATE_SQL} AS state, COUNT(*) AS n FROM tasks GROUP BY state"  # noqa: S608 - built from a constant
        ).fetchall()
        return {r["state"]: r["n"] for r in rows}


def get_session_summaries() -> list[dict]:
    """Return one row per session: latest task fields plus activity counts."""
    with transaction() as conn:
        rows = conn.execute(
            """
            SELECT session_id, agent, status, error, working_dir,
                   MAX(created_at) AS latest,
                   COUNT(*) AS task_count,
                   SUM(status='running') AS running,
                   SUM(status='pending') AS pending
            FROM tasks
            WHERE session_id IS NOT NULL
            GROUP BY session_id
            ORDER BY latest DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]


def get_agent_stats() -> dict[str, dict]:
    """Return {agent: usage counts}, ignoring registered-session placeholders."""
    with transaction() as conn:
        rows = conn.execute(
            f"""
            SELECT agent,
                   COUNT(*) AS total,
                   SUM(status='running') AS running,
                   SUM(status='pending') AS pending,
                   SUM({_STATE_SQL}='failed') AS failed,
                   MAX(created_at) AS last_used
            FROM tasks
            WHERE status != 'registered'
            GROUP BY agent
            """  # noqa: S608 - built from a constant
        ).fetchall()
        return {r["agent"]: dict(r) for r in rows}


class SessionBusyError(Exception):
    """Raised when a session cannot be deleted because a task in it is running."""


def delete_session(session_id: str) -> int:
    """Delete every task in a session and return how many were removed.

    Refuses while a task is running (the agent process cannot be stopped from
    here). Follow-ups in other sessions keep existing but lose their link to a
    deleted parent, so no task is left pointing at a row that is gone. Images
    attached to the deleted tasks are removed from disk.
    """
    with transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")  # no task may start running mid-delete
        running = conn.execute(
            "SELECT 1 FROM tasks WHERE session_id=? AND status='running' LIMIT 1", (session_id,)
        ).fetchone()
        if running:
            raise SessionBusyError(session_id)
        conn.execute(
            """
            UPDATE tasks SET parent_task_id=NULL
            WHERE parent_task_id IN (SELECT id FROM tasks WHERE session_id=?)
              AND (session_id IS NULL OR session_id != ?)
            """,
            (session_id, session_id),
        )
        conn.execute("DELETE FROM agent_sessions WHERE session_id=?", (session_id,))
        orphaned = _detach(conn, "task_id IN (SELECT id FROM tasks WHERE session_id=?)", (session_id,))
        deleted = conn.execute("DELETE FROM tasks WHERE session_id=?", (session_id,)).rowcount
    _remove_files(orphaned)     # only once the delete is committed
    return deleted


class TaskRunningError(Exception):
    """Raised when a task cannot be deleted because it is running."""


def delete_task(task_id: int) -> bool:
    """Delete one task. Returns False if it does not exist.

    Refuses while the task is running. Its follow-ups are kept and re-attached
    to the deleted task's own parent, so the rest of the chain stays connected.
    """
    with transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")  # the worker must not start it mid-delete
        row = conn.execute("SELECT status, parent_task_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            return False
        if row["status"] == "running":
            raise TaskRunningError(task_id)
        conn.execute("UPDATE tasks SET parent_task_id=? WHERE parent_task_id=?", (row["parent_task_id"], task_id))
        orphaned = _detach(conn, "task_id=?", (task_id,))
        conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
    _remove_files(orphaned)     # only once the delete is committed
    return True


# ------------------------------------------------------------------- audit log


def _audit(conn, action: str, resource_type: str, resource_id, actor: str | None, metadata: dict | None) -> None:
    """Record an audit event inside an open transaction."""
    conn.execute(
        """
        INSERT INTO audit_log (action, resource_type, resource_id, actor, metadata, created_at)
        VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """,
        (action, resource_type, str(resource_id), actor, json.dumps(metadata) if metadata is not None else None),
    )


def audit_log(action: str, resource_type: str, resource_id, actor: str | None = None,
              metadata: dict | None = None) -> None:
    """Persist an audit event for an important operation.

    Sensitive values (secrets, private task content) must never be passed in
    ``metadata`` — record ids and outcome flags instead.
    """
    with transaction() as conn:
        _audit(conn, action, resource_type, resource_id, actor, metadata)


def get_audit_log(limit: int = 100) -> list[dict]:
    """Return the most recent audit events, newest first."""
    with transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------- worker registry


def register_worker(worker_id: str, role: str) -> None:
    """Record (or refresh) a worker process. Heartbeats come through worker_heartbeat."""
    now = time.time()
    with transaction() as conn:
        conn.execute(
            """
            INSERT INTO workers (id, worker_id, role, started_at, heartbeat_at, last_seen_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                heartbeat_at=excluded.heartbeat_at,
                last_seen_at=excluded.last_seen_at,
                role=excluded.role
            """,
            (worker_id, worker_id, role, now, now, now),
        )


def worker_heartbeat(worker_id: str) -> None:
    """Vouch that a worker process is still alive."""
    now = time.time()
    with transaction() as conn:
        conn.execute(
            "UPDATE workers SET heartbeat_at=?, last_seen_at=? WHERE worker_id=?", (now, now, worker_id)
        )


def list_workers() -> list[dict]:
    """Every registered worker, with whether its heartbeat is fresh."""
    with transaction() as conn:
        rows = conn.execute(
            """
            SELECT *,
                   CASE WHEN heartbeat_at > datetime('now', '-60 seconds') THEN 1 ELSE 0 END AS alive
            FROM workers ORDER BY started_at DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]


# ----------------------------------------------------------------------- queue lease


def claim_queue_lease(worker_id: str, ttl_seconds: int = LEASE_TTL_SECONDS) -> bool:
    """Atomically become (or remain) the owner of the queue lease.

    Only the lease owner may claim tasks and dispatch schedules. Returns True
    when this worker owns the lease (renewing its expiry), False when another
    worker holds a live lease.
    """
    with transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM config WHERE key=?", (QUEUE_LEASE_KEY,)).fetchone()
        now = time.time()
        if row:
            try:
                owner, expires = row["value"].split("|")
                expires = float(expires)
            except (ValueError, AttributeError, TypeError):
                owner, expires = None, 0.0
            if owner == worker_id and expires > now:
                conn.execute(
                    "UPDATE config SET value=? WHERE key=?",
                    (f"{worker_id}|{now + ttl_seconds}", QUEUE_LEASE_KEY),
                )
                return True
            if expires > now:
                return False  # someone else holds a live lease
        conn.execute(
            "INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)",
            (QUEUE_LEASE_KEY, f"{worker_id}|{now + ttl_seconds}"),
        )
        return True


def release_queue_lease(worker_id: str) -> None:
    """Give up the queue lease if this worker owns it."""
    with transaction() as conn:
        row = conn.execute("SELECT value FROM config WHERE key=?", (QUEUE_LEASE_KEY,)).fetchone()
        if row and row["value"].startswith(f"{worker_id}|"):
            conn.execute("DELETE FROM config WHERE key=?", (QUEUE_LEASE_KEY,))


def queue_lease_owner() -> str | None:
    """The worker_id that currently owns the queue lease, or None if expired/free."""
    with transaction() as conn:
        row = conn.execute("SELECT value FROM config WHERE key=?", (QUEUE_LEASE_KEY,)).fetchone()
    if not row:
        return None
    try:
        owner, expires = row["value"].split("|")
    except (ValueError, AttributeError, TypeError):
        return None
    if float(expires) > time.time():
        return owner
    return None


# ------------------------------------------------------------------------ retry


def default_max_retries() -> int:
    """Configured default maximum retry attempts for newly created tasks."""
    raw = get_config("default_max_retries")
    try:
        return max(0, int(raw)) if raw is not None else DEFAULT_MAX_RETRIES
    except (ValueError, TypeError):
        return DEFAULT_MAX_RETRIES


def requeue_for_retry(task_id: int, delay_seconds: float) -> bool:
    """Put a failed task back into the queue for an automatic retry.

    Clears the terminal fields so the task can be claimed again once
    ``next_retry_at`` arrives. Returns False if the task is no longer failed.
    """
    with transaction() as conn:
        cur = conn.execute(
            """
            UPDATE tasks
            SET status='pending', retry_count=retry_count+1,
                next_retry_at=datetime('now', ? || ' seconds'),
                error=NULL, output=NULL, response=NULL,
                started_at=NULL, completed_at=NULL, pid=NULL, pid_token=NULL, heartbeat_at=NULL
            WHERE id=? AND status IN ('running', 'failed')
            """,
            (f"+{int(delay_seconds)}", task_id),
        )
        return cur.rowcount == 1


def retry_delay_seconds(retry_count: int, initial: float = DEFAULT_RETRY_INITIAL_DELAY_SECONDS,
                        maximum: float = DEFAULT_RETRY_MAX_DELAY_SECONDS) -> float:
    """Exponential backoff: initial * 2^(retry_count-1), capped at maximum."""
    return min(initial * (2.0 ** (retry_count - 1)), maximum)


# ----------------------------------------------------------------- task fields


def set_task_priority(task_id: int, priority: str) -> bool:
    """Change a task's priority. Only queued tasks may be re-prioritised."""
    if priority not in PRIORITIES:
        return False
    with transaction() as conn:
        cur = conn.execute(
            "UPDATE tasks SET priority=? WHERE id=? AND status='pending'", (priority, task_id)
        )
        return cur.rowcount == 1


def set_task_max_retries(task_id: int, max_retries: int) -> bool:
    with transaction() as conn:
        cur = conn.execute(
            "UPDATE tasks SET max_retries=? WHERE id=?", (max_retries, task_id)
        )
        return cur.rowcount == 1


def _dependency_cycle(depends_on_task_id: int, root_task_id: int | None) -> bool:
    """Walk the dependency chain from ``depends_on_task_id``.

    Returns True if following ``depends_on_task_id`` links reaches ``root_task_id``
    (a cycle would be formed), or hits a deleted task (no cycle, just a dead end).
    """
    seen = set()
    current = depends_on_task_id
    while current is not None and current not in seen:
        seen.add(current)
        if root_task_id is not None and current == root_task_id:
            return True
        row = get_task_by_id(current)
        if row is None:
            return False  # deleted dependency: dead end, not a cycle
        current = row.get("depends_on_task_id")
    return False


def set_task_dependency(task_id: int, depends_on_task_id: int | None,
                        dependency_condition: str = DEPEND_ALWAYS) -> bool:
    """Set (or clear) a task's execution dependency.

    Refuses self-dependencies and cycles. Returns False if the task does not
    exist. The condition defaults to 'always' (run once the dependency reaches
    any final state).
    """
    if dependency_condition not in DEPENDENCY_CONDITIONS:
        dependency_condition = DEPEND_ALWAYS
    with transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id, depends_on_task_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            return False
        if depends_on_task_id is not None:
            if depends_on_task_id == task_id:
                return False  # self-dependency
            if _dependency_cycle(depends_on_task_id, task_id):
                return False  # would form a cycle
            if not get_task_by_id(depends_on_task_id):
                return False
        conn.execute(
            "UPDATE tasks SET depends_on_task_id=?, dependency_condition=? WHERE id=?",
            (depends_on_task_id, dependency_condition, task_id),
        )
        _audit(conn, "task_dependency_changed", "task", task_id, None,
               {"depends_on_task_id": depends_on_task_id, "dependency_condition": dependency_condition})
        return True


def reset_task_for_retry(task_id: int) -> bool:
    """Manually retry a failed task: put it back in the queue to run immediately.

    Unlike automatic retries this does not apply backoff or consume the retry
    budget. Returns False if the task is not in a retryable terminal state.
    """
    with transaction() as conn:
        cur = conn.execute(
            """
            UPDATE tasks
            SET status='pending', next_retry_at=NULL,
                error=NULL, output=NULL, response=NULL,
                started_at=NULL, completed_at=NULL, pid=NULL, pid_token=NULL, heartbeat_at=NULL
            WHERE id=? AND status='failed'
            """,
            (task_id,),
        )
        return cur.rowcount == 1


# ------------------------------------------------------------- task templates


def add_template(name: str, command: str, agent: str = "shell", working_dir: str | None = None,
                 session_id: str | None = None, env_vars: dict | None = None,
                 max_retries: int | None = None, priority: str = PRIORITY_NORMAL) -> int:
    """Save a reusable task template. Returns the new template id."""
    if max_retries is None:
        max_retries = default_max_retries()
    env_json = json.dumps(env_vars) if env_vars else None
    with transaction() as conn:
        cur = conn.execute(
            """
            INSERT INTO task_templates
              (name, description, command, agent, working_dir, session_id, env_vars, max_retries, priority)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (name, None, command, agent, working_dir, session_id, env_json, max_retries, priority),
        )
        template_id = cur.lastrowid
        if template_id is None:
            raise RuntimeError("the template was not stored")
        _audit(conn, "template_created", "task_template", template_id, None,
               {"name": name, "agent": agent})
        return template_id


def get_template(template_id: int) -> dict | None:
    with transaction() as conn:
        row = conn.execute("SELECT * FROM task_templates WHERE id=?", (template_id,)).fetchone()
        return dict(row) if row else None


def list_templates() -> list[dict]:
    """All templates, with secret env values masked for safe listing."""
    with transaction() as conn:
        rows = conn.execute(
            "SELECT id, name, description, command, agent, working_dir, session_id, env_vars, max_retries, priority, created_at, updated_at FROM task_templates ORDER BY name"
        ).fetchall()
    return [_redact_template_env(dict(r)) for r in rows]


def _redact_template_env(template: dict) -> dict:
    """Mask env var *values* so listings never expose stored secrets."""
    template = dict(template)
    env_raw = template.get("env_vars")
    if env_raw:
        try:
            env = json.loads(env_raw)
            if isinstance(env, dict):
                template["env_vars"] = {key: "••••••••" for key in env}
                template["has_env"] = True
                return template
        except (ValueError, TypeError):
            pass
        template["has_env"] = True
    else:
        template["has_env"] = False
        template.pop("env_vars", None)
    return template


def update_template(template_id: int, **fields) -> bool:
    allowed = {"name", "description", "command", "agent", "working_dir", "session_id", "env_vars",
               "max_retries", "priority"}
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not updates:
        return False
    if "env_vars" in updates and isinstance(updates["env_vars"], dict):
        updates["env_vars"] = json.dumps(updates["env_vars"])
    if "priority" in updates and updates["priority"] not in PRIORITIES:
        return False
    sets = ", ".join(f"{k}=?" for k in updates)
    with transaction() as conn:
        cur = conn.execute(
            f"UPDATE task_templates SET {sets}, updated_at=CURRENT_TIMESTAMP WHERE id=?",  # noqa: S608 - keys are whitelisted
            (*updates.values(), template_id),
        )
        return cur.rowcount == 1


def delete_template(template_id: int) -> bool:
    with transaction() as conn:
        cur = conn.execute("DELETE FROM task_templates WHERE id=?", (template_id,))
        return cur.rowcount == 1


def execute_template(template_id: int, overrides: dict | None = None) -> int:
    """Create a task from a template, applying optional overrides.

    ``overrides`` may include command, agent, working_dir, session_id, env_vars,
    max_retries, priority. Stored secret-like env values are never logged.
    """
    template = get_template(template_id)
    if template is None:
        raise ValueError(f"Template #{template_id} not found")
    env_vars = {}
    if template["env_vars"]:
        try:
            env_vars = json.loads(template["env_vars"])
            if not isinstance(env_vars, dict):
                env_vars = {}
        except (ValueError, TypeError):
            env_vars = {}
    if overrides and isinstance(overrides.get("env_vars"), dict):
        env_vars.update(overrides["env_vars"])
    task_id = add_task(
        overrides.get("command") or template["command"],  # type: ignore[union-attr]
        agent=overrides.get("agent") or template["agent"],  # type: ignore[union-attr]
        session_id=overrides.get("session_id") or template["session_id"],  # type: ignore[union-attr]
        working_dir=overrides.get("working_dir") or template["working_dir"],  # type: ignore[union-attr]
        env_vars=env_vars or None,
        max_retries=overrides.get("max_retries") if overrides and overrides.get("max_retries") is not None else template["max_retries"],
        priority=overrides.get("priority") or template["priority"],  # type: ignore[union-attr]
    )
    _audit_op("template_executed", "task_template", template_id, None,
              {"task_id": task_id, "agent": template["agent"]})
    return task_id


def _audit_op(action: str, resource_type: str, resource_id, actor: str | None, metadata: dict | None) -> None:
    with transaction() as conn:
        _audit(conn, action, resource_type, resource_id, actor, metadata)


# -------------------------------------------------------------------- schedules


def add_schedule(name: str, cron_expr: str, command: str, agent: str = "shell",
                 session_id: str | None = None, working_dir: str | None = None,
                 env_vars: dict | None = None, max_retries: int | None = None,
                 priority: str = PRIORITY_NORMAL, enabled: bool = True,
                 timezone: str = "UTC") -> int:
    """Persist a recurring schedule. The cron expression is validated by the caller."""
    if max_retries is None:
        max_retries = default_max_retries()
    env_json = json.dumps(env_vars) if env_vars else None
    next_run = _next_run_time(cron_expr, timezone)
    with transaction() as conn:
        cur = conn.execute(
            """
            INSERT INTO task_schedules
              (name, cron_expr, timezone, command, agent, session_id, working_dir, env_vars,
               max_retries, priority, enabled, next_run_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (name, cron_expr, timezone, command, agent, session_id, working_dir, env_json,
             max_retries, priority, 1 if enabled else 0, next_run),
        )
        schedule_id = cur.lastrowid
        if schedule_id is None:
            raise RuntimeError("the schedule was not stored")
        _audit(conn, "schedule_created", "task_schedule", schedule_id, None,
               {"name": name, "cron_expr": cron_expr, "enabled": enabled})
        return schedule_id


def get_schedule(schedule_id: int) -> dict | None:
    with transaction() as conn:
        row = conn.execute("SELECT * FROM task_schedules WHERE id=?", (schedule_id,)).fetchone()
        return dict(row) if row else None


def list_schedules(enabled_only: bool = False) -> list[dict]:
    with transaction() as conn:
        if enabled_only:
            rows = conn.execute(
                "SELECT * FROM task_schedules WHERE enabled=1 ORDER BY next_run_at"
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM task_schedules ORDER BY next_run_at").fetchall()
        return [dict(r) for r in rows]


def update_schedule(schedule_id: int, **fields) -> bool:
    allowed = {"name", "cron_expr", "timezone", "command", "agent", "session_id", "working_dir",
               "env_vars", "max_retries", "priority", "enabled"}
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not updates:
        return False
    if "env_vars" in updates and isinstance(updates["env_vars"], dict):
        updates["env_vars"] = json.dumps(updates["env_vars"])
    if "priority" in updates and updates["priority"] not in PRIORITIES:
        return False
    if "enabled" in updates:
        updates["enabled"] = 1 if updates["enabled"] else 0
    sets = ", ".join(f"{k}=?" for k in updates)
    with transaction() as conn:
        cur = conn.execute(
            f"UPDATE task_schedules SET {sets}, updated_at=CURRENT_TIMESTAMP WHERE id=?",  # noqa: S608 - keys whitelisted
            (*updates.values(), schedule_id),
        )
        return cur.rowcount == 1


def delete_schedule(schedule_id: int) -> bool:
    with transaction() as conn:
        cur = conn.execute("DELETE FROM task_schedules WHERE id=?", (schedule_id,))
        return cur.rowcount == 1


def mark_schedule_run(schedule_id: int, succeeded: bool, error: str | None = None) -> None:
    """Record that a schedule fired and compute its next run time."""
    with transaction() as conn:
        row = conn.execute("SELECT cron_expr, timezone FROM task_schedules WHERE id=?", (schedule_id,)).fetchone()
        if not row:
            return
        next_run = _next_run_time(row["cron_expr"], row["timezone"])
        conn.execute(
            """
            UPDATE task_schedules
            SET last_run_at=CURRENT_TIMESTAMP, next_run_at=?, updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (next_run, schedule_id),
        )
    _audit_op("schedule_executed", "task_schedule", schedule_id, None,
              {"succeeded": succeeded, "error": error})


def get_due_schedules() -> list[dict]:
    """Schedules that are enabled and due to run right now."""
    with transaction() as conn:
        rows = conn.execute(
            """
            SELECT * FROM task_schedules
            WHERE enabled=1 AND (next_run_at IS NULL OR next_run_at <= datetime('now'))
            ORDER BY next_run_at
            """
        ).fetchall()
        return [dict(r) for r in rows]


def dispatch_due_schedules() -> list[int]:
    """Atomically create tasks for all due schedules and advance their next_run_at.

    Each schedule is claimed inside its own BEGIN IMMEDIATE transaction and
    re-checked, so two workers never dispatch the same schedule twice. Returns
    the ids of the created tasks.
    """
    created: list[int] = []
    for schedule in list(get_due_schedules()):
        with transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT * FROM task_schedules
                WHERE id=? AND enabled=1
                  AND (next_run_at IS NULL OR next_run_at <= datetime('now'))
                """,
                (schedule["id"],),
            ).fetchone()
            if not row:
                continue
            next_run = _next_run_time(row["cron_expr"], row["timezone"])
            cur = conn.execute(
                """
                INSERT INTO tasks
                  (command, agent, session_id, working_dir, env_vars, max_retries, priority, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')
                """,
                (row["command"], row["agent"], row["session_id"], row["working_dir"], row["env_vars"],
                 row["max_retries"], row["priority"]),
            )
            task_id = cur.lastrowid
            if task_id is None:
                continue
            conn.execute(
                """
                UPDATE task_schedules
                SET last_run_at=CURRENT_TIMESTAMP, next_run_at=?, updated_at=CURRENT_TIMESTAMP
                WHERE id=?
                """,
                (next_run, row["id"]),
            )
            _audit(conn, "schedule_dispatched", "task_schedule", row["id"], "scheduler",
                   {"task_id": task_id})
        created.append(task_id)
    return created


def _next_run_time(cron_expr: str, timezone: str):
    """Compute the next run time for a cron expression in the given timezone.

    Returns a SQLite-compatible timestamp string (UTC), or None if the
    expression is invalid.
    """
    from zoneinfo import ZoneInfo
    import croniter  # type: ignore[import-untyped]

    try:
        tz = ZoneInfo(timezone)
    except Exception:
        tz = ZoneInfo("UTC")
    try:
        base = datetime.now(tz)
        cron = croniter.croniter(cron_expr, base)
        nxt = cron.get_next(datetime)
        if nxt.tzinfo is None:
            nxt = nxt.replace(tzinfo=tz)
        return nxt.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def validate_cron(cron_expr: str, timezone: str = "UTC") -> bool:
    """True if the cron expression is parseable."""
    try:
        import croniter
        croniter.croniter(cron_expr)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- metrics / health


def _state_case() -> str:
    return _STATE_SQL


def get_metrics() -> dict:
    """Operational metrics: task counts, durations, retries, workers, schedules."""
    with transaction() as conn:
        counts = {r["state"]: r["n"] for r in conn.execute(
            f"SELECT {_STATE_SQL} AS state, COUNT(*) AS n FROM tasks GROUP BY state"  # noqa: S608
        ).fetchall()}

        total_retries = conn.execute("SELECT COALESCE(SUM(retry_count), 0) AS s FROM tasks").fetchone()["s"]

        avg_duration = conn.execute(
            """
            SELECT AVG((julianday(completed_at) - julianday(started_at)) * 86400.0) AS s
            FROM tasks WHERE status='completed' AND started_at IS NOT NULL AND completed_at IS NOT NULL
            """
        ).fetchone()["s"]

        avg_wait = conn.execute(
            """
            SELECT AVG((julianday(started_at) - julianday(created_at)) * 86400.0) AS s
            FROM tasks WHERE started_at IS NOT NULL
            """
        ).fetchone()["s"]

        agent_rows = conn.execute(
            f"""
            SELECT agent,
                   COUNT(*) AS total,
                   SUM({_STATE_SQL}='failed') AS failed,
                   SUM(status='completed') AS completed,
                    SUM(retry_count) AS retries
            FROM tasks WHERE status != 'registered'
            GROUP BY agent
            """  # noqa: S608 - _STATE_SQL is built from a constant
        ).fetchall()

        running = conn.execute("SELECT COUNT(*) AS n FROM tasks WHERE status='running'").fetchone()["n"]
        pending = conn.execute("SELECT COUNT(*) AS n FROM tasks WHERE status='pending'").fetchone()["n"]

    workers = list_workers()
    schedules = list_schedules()
    enabled_schedules = [s for s in schedules if s["enabled"]]

    # Scheduler stats: last/next run across schedules.
    next_runs = [s["next_run_at"] for s in enabled_schedules if s["next_run_at"]]
    next_runs.sort()

    return {
        "tasks_by_status": counts,
        "total_tasks": sum(counts.values()),
        "pending": pending,
        "running": running,
        "failed": counts.get("failed", 0),
        "completed": counts.get("completed", 0),
        "cancelled": counts.get("cancelled", 0),
        "total_retries": total_retries,
        "avg_execution_duration_seconds": round(avg_duration, 3) if avg_duration is not None else None,
        "avg_queue_wait_seconds": round(avg_wait, 3) if avg_wait is not None else None,
        "agents": {r["agent"]: {
            "total": r["total"], "failed": r["failed"], "completed": r["completed"], "retries": r["retries"],
        } for r in agent_rows},
        "workers": [
            {"worker_id": w["worker_id"], "role": w["role"], "alive": bool(w["alive"])}
            for w in workers
        ],
        "scheduler": {
            "schedules": len(schedules),
            "enabled": len(enabled_schedules),
            "next_run_at": next_runs[0] if next_runs else None,
        },
    }


def get_health() -> dict:
    """A point-in-time health report.

    Distinguishes the dashboard being reachable (this endpoint answers) from the
    worker actually being operational (a registered worker with a fresh heartbeat,
    or the legacy global heartbeat).
    """
    metrics = get_metrics()
    owner = queue_lease_owner()
    workers = metrics["workers"]
    now = time.time()

    # A worker is operational when it registered itself and its heartbeat is fresh.
    worker_heartbeats = []
    worker_alive = False
    for w in workers:
        hb = w.get("heartbeat_at")
        if hb is not None:
            try:
                worker_heartbeats.append(float(hb))
            except (TypeError, ValueError):
                pass
        if w.get("alive"):
            worker_alive = True

    last_worker_heartbeat = None
    if worker_heartbeats:
        stamp = max(worker_heartbeats)
        last_worker_heartbeat = stamp
        if now - stamp <= 60:
            worker_alive = True

    enabled_schedules = [s for s in list_schedules() if s["enabled"]]
    next_runs = sorted(s["next_run_at"] for s in enabled_schedules if s["next_run_at"])

    return {
        "status": "ok" if worker_alive else "degraded",
        "dashboard_available": True,
        "worker_operational": bool(worker_alive),
        "queue_lease_owner": owner,
        "workers": workers,
        "last_worker_heartbeat": last_worker_heartbeat,
        "queue_depth": metrics["pending"],
        "running_tasks": metrics["running"],
        "failed_tasks": metrics["failed"],
        "registered_agents": len(metrics["agents"]),
        "scheduler": {
            "enabled_schedules": len(enabled_schedules),
            "next_run_at": next_runs[0] if next_runs else None,
        },
    }


