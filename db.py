import sqlite3
import json
from contextlib import contextmanager

DB_PATH = "orchestrator.db"
CANCELLED_ERROR = "cancelled"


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
            CREATE TABLE IF NOT EXISTS config (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )


def add_task(command: str, agent: str = "shell", session_id: str | None = None, working_dir: str | None = None, env_vars: dict | None = None, parent_task_id: int | None = None, continues: bool = False) -> int:
    env_json = json.dumps(env_vars) if env_vars else None
    with transaction() as conn:
        cur = conn.execute(
            "INSERT INTO tasks (command, agent, session_id, working_dir, env_vars, parent_task_id, continues, status) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')",
            (command, agent, session_id, working_dir, env_json, parent_task_id, 1 if continues else 0),
        )
        return cur.lastrowid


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
            "SELECT * FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
        return dict(row) if row else None


def get_children_tasks(parent_id: int):
    with transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE parent_task_id=? ORDER BY created_at DESC", (parent_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def get_pending_task():
    """Claim the oldest queued task and mark it running. Safe across workers."""
    with transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")  # two workers must never claim the same task
        # One task at a time per session and per folder: two agents must never
        # edit the same project concurrently, however many workers are running.
        row = conn.execute(
            """
            SELECT * FROM tasks AS t WHERE status='pending'
              AND NOT EXISTS (
                SELECT 1 FROM tasks AS r WHERE r.status='running'
                  AND ((t.session_id IS NOT NULL AND r.session_id = t.session_id)
                    OR (t.working_dir IS NOT NULL AND r.working_dir = t.working_dir)))
            ORDER BY created_at, id LIMIT 1
            """
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE tasks SET status='running', started_at=CURRENT_TIMESTAMP, heartbeat_at=CURRENT_TIMESTAMP, "
                "pid=NULL, pid_token=NULL WHERE id=?",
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
    query = "SELECT * FROM tasks"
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
    deleted parent, so no task is left pointing at a row that is gone.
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
        return conn.execute("DELETE FROM tasks WHERE session_id=?", (session_id,)).rowcount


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
        conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        return True
