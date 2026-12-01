"""Agent adapters — pluggable backends that run a task and return text output."""

from __future__ import annotations

import subprocess
import importlib.util
import os
import shlex
import json
import shutil
import signal
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Callable, Tuple

# (output, response, returncode)
TaskResult = Tuple[str, str, int]

# Called with the agent's process id as soon as it starts.
OnStart = Callable[[int], None]


@dataclass(frozen=True)
class SessionPlan:
    """How a run relates to the agent's own conversation history.

    resume_id: continue this existing native conversation.
    new_id / title: start a new one that can be found again afterwards.
    """
    resume_id: str | None = None
    new_id: str | None = None
    title: str | None = None


def kill_process_group(pid: int) -> None:
    """Terminate a process started by _run_process, and everything it spawned."""
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _run_process(cmd, *, timeout: int, cwd: str | None, env: dict, shell: bool = False,
                 on_start: OnStart | None = None) -> subprocess.CompletedProcess:
    """Run a command in its own process group and report its pid via on_start.

    The separate group is what makes a task stoppable: the agent and any
    children it spawns can be signalled together.
    """
    proc = subprocess.Popen(
        cmd, shell=shell, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        stdin=subprocess.DEVNULL,   # unattended: an agent must never sit waiting for input
        cwd=cwd, env=env, start_new_session=True,
    )
    if on_start:
        on_start(proc.pid)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_process_group(proc.pid)
        proc.communicate()
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def _combine(result: subprocess.CompletedProcess) -> str:
    """Text to show for a finished process; failures include what went to stderr."""
    output = result.stdout or ""
    if result.returncode != 0 and result.stderr:
        return (output.rstrip() + "\n" + result.stderr.strip()).strip()
    return output


class AgentAdapter(ABC):
    name: str = "base"
    supports_resume: bool = False   # can it continue its own earlier conversation?
    accepts_images: bool = False    # can a task for it come with images?

    def new_session_plan(self, title: str) -> SessionPlan | None:
        """A plan for a fresh conversation that can be resumed later. None if unsupported."""
        return None

    def can_resume(self, native_id: str, working_dir: str | None) -> bool:
        """Is this native conversation still there to be resumed?"""
        return False

    def resume_failed(self, response: str, returncode: int) -> bool:
        """Did a resume attempt fail because the conversation no longer exists?"""
        return False

    def session_id_after_run(self, plan: SessionPlan, working_dir: str | None) -> str | None:
        """The native conversation id this run used or created, if it can be determined."""
        return None

    @abstractmethod
    def run(self, command: str, working_dir: str | None = None, env: dict | None = None,
            on_start: OnStart | None = None, session: SessionPlan | None = None,
            images: list[str] | None = None) -> TaskResult:
        ...


def _build_env(extra_env: dict | None = None) -> dict:
    """Merge current environment with task-specific overrides."""
    merged = dict(os.environ)
    if extra_env:
        merged.update(extra_env)
    return merged


def _validate_working_dir(working_dir: str | None) -> tuple[bool, str | None]:
    """Return (ok, error_message)."""
    if working_dir is None:
        return True, None
    if not os.path.isdir(working_dir):
        return False, f"Working directory not found: {working_dir}"
    if not os.access(working_dir, os.R_OK | os.X_OK):
        return False, f"Working directory not accessible: {working_dir}"
    if not os.access(working_dir, os.W_OK):
        return False, f"Working directory not writable: {working_dir}"
    return True, None


def _timeout_message(agent: str, timeout: int) -> str:
    return (
        f"Timed out: {agent} was stopped after {timeout}s and its output was lost. "
        f"Raise {'TASK' if agent == 'shell' else agent.upper()}_TIMEOUT in .env for longer tasks."
    )


class ShellAgent(AgentAdapter):
    name = "shell"

    def __init__(self, timeout: int = 300):
        self.timeout = timeout

    def run(self, command: str, working_dir: str | None = None, env: dict | None = None,
            on_start: OnStart | None = None, session: SessionPlan | None = None,
            images: list[str] | None = None) -> TaskResult:
        ok, err = _validate_working_dir(working_dir)
        if not ok:
            return "", err or "", 1
        try:
            result = _run_process(  # noqa: S604 - running a shell command is this agent's job
                command, shell=True, timeout=self.timeout, cwd=working_dir,
                env=_build_env(env), on_start=on_start,
            )
            return result.stdout or "", _combine(result), result.returncode
        except subprocess.TimeoutExpired:
            return "", _timeout_message(self.name, self.timeout), 124
        except Exception as exc:
            return "", str(exc), 1


class PythonAgent(AgentAdapter):
    name = "python"

    def run(self, command: str, working_dir: str | None = None, env: dict | None = None,
            on_start: OnStart | None = None, session: SessionPlan | None = None,
            images: list[str] | None = None) -> TaskResult:
        ok, err = _validate_working_dir(working_dir)
        if not ok:
            return "", err or "", 1
        payload = command
        if payload.startswith("python:"):
            payload = payload[len("python:"):]

        if ":" in payload:
            mod_or_file, func_name = payload.split(":", 1)
        else:
            mod_or_file, func_name = payload, "run"

        try:
            if mod_or_file.endswith(".py"):
                spec = importlib.util.spec_from_file_location("user_task_module", mod_or_file)
                if spec is None or spec.loader is None:
                    return "", f"Cannot load Python file: {mod_or_file}", 1
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                func = getattr(module, func_name)
            else:
                module = importlib.import_module(mod_or_file)
                func = getattr(module, func_name)

            result = func()
            text = str(result) if result is not None else ""
            return text, text, 0
        except Exception as exc:
            return "", str(exc), 1


class CliAgent(AgentAdapter):
    """Generic adapter that calls an external CLI binary with a prompt."""

    accepts_images = True
    # The CLI's own option for attaching an image file. Without one, the agent
    # is told the files' paths in its prompt (service.py) and opens them itself.
    image_flag: str | None = None

    def __init__(self, name: str, binary: str, args_template: list[str] | None = None, timeout: int = 600):
        self.name = name
        self.binary = binary
        self.args_template = args_template or []
        self.timeout = timeout

    def _session_args(self, session: SessionPlan | None) -> list[str]:
        return []

    def _image_args(self, images: list[str] | None) -> list[str]:
        if not self.image_flag:
            return []
        return [arg for path in images or [] for arg in (self.image_flag, path)]

    def run(self, command: str, working_dir: str | None = None, env: dict | None = None,
            on_start: OnStart | None = None, session: SessionPlan | None = None,
            images: list[str] | None = None) -> TaskResult:
        ok, err = _validate_working_dir(working_dir)
        if not ok:
            return "", err or "", 1
        if not shutil.which(self.binary):
            return "", f"CLI not found: {self.binary}", 1
        try:
            # "--" ends option parsing, so list-valued flags never swallow the prompt.
            cmd = [self.binary, *self.args_template, *self._session_args(session), *self._image_args(images), "--", command]
            result = _run_process(cmd, timeout=self.timeout, cwd=working_dir, env=_build_env(env), on_start=on_start)
            return result.stdout or "", _combine(result), result.returncode
        except subprocess.TimeoutExpired:
            return "", _timeout_message(self.name, self.timeout), 124
        except Exception as exc:
            return "", str(exc), 1


class ClaudeAgent(CliAgent):
    """Claude Code, with its own conversations kept so a session can truly be resumed."""

    supports_resume = True
    MISSING_SESSION_TEXT = "No conversation found"

    def _session_args(self, session: SessionPlan | None) -> list[str]:
        if session is None:
            return []
        if session.resume_id:
            return ["--resume", session.resume_id]
        return ["--session-id", session.new_id] if session.new_id else []

    def new_session_plan(self, title: str) -> SessionPlan:
        return SessionPlan(new_id=str(uuid.uuid4()), title=title)

    def can_resume(self, native_id: str, working_dir: str | None) -> bool:
        return bool(native_id)   # verified by trying: a missing conversation fails fast and cleanly

    def resume_failed(self, response: str, returncode: int) -> bool:
        # Only the CLI's own immediate refusal counts — never a run that did real
        # work and merely printed these words, which must not be repeated.
        text = (response or "").strip()
        return returncode != 0 and text.startswith(self.MISSING_SESSION_TEXT) and len(text) < 300

    def session_id_after_run(self, plan: SessionPlan, working_dir: str | None) -> str | None:
        return plan.resume_id or plan.new_id


class CodexAgent(CliAgent):
    """Codex, which takes images as real attachments to the prompt."""

    image_flag = "--image"


class OpencodeAgent(AgentAdapter):
    """OpenCode adapter.

    Receives the prompt directly (session_id is tracked separately in the DB
    by the bot/dashboard). Runs `opencode run <prompt>`.
    """

    name = "opencode"
    supports_resume = True
    accepts_images = True
    LIST_TIMEOUT = 20
    LIST_DEPTH = 50

    def new_session_plan(self, title: str) -> SessionPlan:
        return SessionPlan(title=title)   # OpenCode picks the id; the title lets us find it afterwards

    def _sessions(self) -> list[dict]:
        try:
            result = subprocess.run(
                ["opencode", "session", "list", "--format", "json", "-n", str(self.LIST_DEPTH)],
                capture_output=True, text=True, timeout=self.LIST_TIMEOUT,
            )
            rows = json.loads(result.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            return []
        return rows if isinstance(rows, list) else []

    def can_resume(self, native_id: str, working_dir: str | None) -> bool:
        # Must be checked up front: `opencode run -s <missing id>` hangs instead of failing.
        return any(row.get("id") == native_id for row in self._sessions())

    def session_id_after_run(self, plan: SessionPlan, working_dir: str | None) -> str | None:
        if plan.resume_id:
            return plan.resume_id
        if not plan.title:
            return None
        wanted_dir = os.path.realpath(working_dir or os.getcwd())
        matches = [row for row in self._sessions()
                   if row.get("title") == plan.title and os.path.realpath(row.get("directory") or "") == wanted_dir]
        return matches[0].get("id") if len(matches) == 1 else None   # ambiguous → do not guess

    def __init__(self, timeout: int = 600, args: list[str] | None = None):
        self.timeout = timeout
        self.args = list(args or [])

    def run(self, command: str, working_dir: str | None = None, env: dict | None = None,
            on_start: OnStart | None = None, session: SessionPlan | None = None,
            images: list[str] | None = None) -> TaskResult:
        ok, err = _validate_working_dir(working_dir)
        if not ok:
            return "", err or "", 1
        if not shutil.which("opencode"):
            return "", "CLI not found: opencode", 1

        prompt = command.strip()
        if not prompt:
            return "", "No prompt provided", 1

        try:
            session_args = []
            if session and session.resume_id:
                session_args = ["--session", session.resume_id]
            elif session and session.title:
                session_args = ["--title", session.title]
            image_args = [arg for path in images or [] for arg in ("--file", path)]
            cmd = ["opencode", "run", *self.args, *session_args, *image_args, "--", prompt]
            result = _run_process(cmd, timeout=self.timeout, cwd=working_dir, env=_build_env(env), on_start=on_start)
            return result.stdout or "", _combine(result), result.returncode
        except subprocess.TimeoutExpired:
            return "", _timeout_message(self.name, self.timeout), 124
        except Exception as exc:
            return "", str(exc), 1


# Registry
ADAPTERS: dict[str, AgentAdapter] = {}

_TIMEOUT = int(os.getenv("TASK_TIMEOUT", "300"))


def register(adapter: AgentAdapter):
    ADAPTERS[adapter.name] = adapter


def get_adapter(name: str) -> AgentAdapter | None:
    return ADAPTERS.get(name)


def list_adapters() -> list[str]:
    return sorted(ADAPTERS.keys())


def accepts_images(agent: str | None) -> bool:
    """Can a task for this agent come with images? False for unknown agents."""
    adapter = get_adapter(agent) if agent else None
    return adapter is not None and adapter.accepts_images


def run_task_command(agent: str, command: str, working_dir: str | None = None, env: dict | None = None,
                     on_start: OnStart | None = None, session: SessionPlan | None = None,
                     images: list[str] | None = None) -> TaskResult:
    adapter = get_adapter(agent)
    if adapter is None:
        return "", f"Unknown agent: {agent}", 1
    return adapter.run(command, working_dir=working_dir, env=env, on_start=on_start, session=session, images=images)


# ---------------------------------------------------------------------------
# Unattended permissions
#
# Tasks run headless: nobody is there to answer a permission prompt, so anything
# an agent would normally ask about is denied. These defaults let agents edit
# files and run commands in their working directory without asking, while
# keeping secrets off limits. Override any of them from .env (CLAUDE_ARGS,
# CODEX_ARGS, OPENCODE_ARGS) — the value replaces the default arguments.
# ---------------------------------------------------------------------------

CLAUDE_ALLOWED_TOOLS = ("Bash", "Edit", "Write", "Read", "Glob", "Grep", "NotebookEdit", "WebFetch", "WebSearch")

# Deny rules win over allow rules. They cover Claude's file tools and sudo.
CLAUDE_DENIED_TOOLS = (
    "Read(**/.env)", "Read(**/.env.local)", "Read(**/.env.*.local)", "Read(**/.env.production)",
    "Edit(**/.env)", "Edit(**/.env.local)", "Edit(**/.env.*.local)", "Edit(**/.env.production)",
    "Read(~/.ssh/**)", "Read(~/.aws/**)", "Read(~/.gnupg/**)",
    "Bash(sudo *)",
)

DEFAULT_CLAUDE_ARGS = [
    "-p",
    "--permission-mode", "acceptEdits",
    "--allowedTools", ",".join(CLAUDE_ALLOWED_TOOLS),
    "--disallowedTools", ",".join(CLAUDE_DENIED_TOOLS),
]

# workspace-write: Codex may write inside the working directory only; network
# access is switched on so installs (pnpm, npx, pip) work.
DEFAULT_CODEX_ARGS = [
    "exec",
    "--sandbox", "workspace-write",
    "--skip-git-repo-check",
    "-c", "sandbox_workspace_write.network_access=true",
]

# --auto approves everything not explicitly denied in your opencode config.
DEFAULT_OPENCODE_ARGS = ["--auto"]

DEFAULT_AGENT_TIMEOUT = 3600  # real coding tasks routinely outlast ten minutes


def _args_from_env(name: str, default: list[str]) -> list[str]:
    """Return shell-split arguments from the environment, or the default."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return list(default)
    return shlex.split(raw)


def _timeout_from_env(name: str) -> int:
    return int(os.getenv(name, str(DEFAULT_AGENT_TIMEOUT)))


# Built-in adapters
register(ShellAgent(timeout=_TIMEOUT))
register(PythonAgent())
register(OpencodeAgent(
    timeout=_timeout_from_env("OPENCODE_TIMEOUT"),
    args=_args_from_env("OPENCODE_ARGS", DEFAULT_OPENCODE_ARGS),
))

# Optional CLI adapters — enabled only if the binary exists
if shutil.which("claude"):
    register(ClaudeAgent(
        "claude", "claude",
        _args_from_env("CLAUDE_ARGS", DEFAULT_CLAUDE_ARGS),
        timeout=_timeout_from_env("CLAUDE_TIMEOUT"),
    ))

if shutil.which("codex"):
    register(CodexAgent(
        "codex", "codex",
        _args_from_env("CODEX_ARGS", DEFAULT_CODEX_ARGS),
        timeout=_timeout_from_env("CODEX_TIMEOUT"),
    ))
