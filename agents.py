"""Agent adapters — pluggable backends that run a task and return text output."""

from __future__ import annotations

import subprocess
import importlib.util
import os
import shlex
import shutil
from abc import ABC, abstractmethod
from typing import Tuple

# (output, response, returncode)
TaskResult = Tuple[str, str, int]


class AgentAdapter(ABC):
    name: str = "base"

    @abstractmethod
    def run(self, command: str, working_dir: str = None, env: dict | None = None) -> TaskResult:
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
        f"Raise {agent.upper()}_TIMEOUT in .env for longer tasks."
    )


class ShellAgent(AgentAdapter):
    name = "shell"

    def __init__(self, timeout: int = 300):
        self.timeout = timeout

    def run(self, command: str, working_dir: str = None, env: dict | None = None) -> TaskResult:
        ok, err = _validate_working_dir(working_dir)
        if not ok:
            return "", err, 1
        try:
            result = subprocess.run(
                command,
                shell=True,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                cwd=working_dir,
                env=_build_env(env),
            )
            output = result.stdout or ""
            error = result.stderr if result.returncode != 0 else None
            return output, output, result.returncode
        except subprocess.TimeoutExpired:
            return "", "", 124
        except Exception as exc:
            return "", str(exc), 1


class PythonAgent(AgentAdapter):
    name = "python"

    def run(self, command: str, working_dir: str = None, env: dict | None = None) -> TaskResult:
        ok, err = _validate_working_dir(working_dir)
        if not ok:
            return "", err, 1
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

    def __init__(self, name: str, binary: str, args_template: list[str] | None = None, timeout: int = 600):
        self.name = name
        self.binary = binary
        self.args_template = args_template or []
        self.timeout = timeout

    def run(self, command: str, working_dir: str = None, env: dict | None = None) -> TaskResult:
        ok, err = _validate_working_dir(working_dir)
        if not ok:
            return "", err, 1
        if not shutil.which(self.binary):
            return "", f"CLI not found: {self.binary}", 1
        try:
            # "--" ends option parsing, so list-valued flags never swallow the prompt.
            cmd = [self.binary, *self.args_template, "--", command]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout, cwd=working_dir, env=_build_env(env))
            output = result.stdout or ""
            return output, output, result.returncode
        except subprocess.TimeoutExpired:
            return "", _timeout_message(self.name, self.timeout), 124
        except Exception as exc:
            return "", str(exc), 1


class OpencodeAgent(AgentAdapter):
    """OpenCode adapter.

    Receives the prompt directly (session_id is tracked separately in the DB
    by the bot/dashboard). Runs `opencode run <prompt>`.
    """

    name = "opencode"

    def __init__(self, timeout: int = 600, args: list[str] | None = None):
        self.timeout = timeout
        self.args = list(args or [])

    def run(self, command: str, working_dir: str = None, env: dict | None = None) -> TaskResult:
        ok, err = _validate_working_dir(working_dir)
        if not ok:
            return "", err, 1
        if not shutil.which("opencode"):
            return "", "CLI not found: opencode", 1

        prompt = command.strip()
        if not prompt:
            return "", "No prompt provided", 1

        try:
            cmd = ["opencode", "run", *self.args, "--", prompt]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout, cwd=working_dir, env=_build_env(env))
            output = result.stdout or ""
            return output, output, result.returncode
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


def run_task_command(agent: str, command: str, working_dir: str = None, env: dict | None = None) -> TaskResult:
    adapter = get_adapter(agent)
    if adapter is None:
        return "", f"Unknown agent: {agent}", 1
    return adapter.run(command, working_dir=working_dir, env=env)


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
    register(CliAgent(
        "claude", "claude",
        _args_from_env("CLAUDE_ARGS", DEFAULT_CLAUDE_ARGS),
        timeout=_timeout_from_env("CLAUDE_TIMEOUT"),
    ))

if shutil.which("codex"):
    register(CliAgent(
        "codex", "codex",
        _args_from_env("CODEX_ARGS", DEFAULT_CODEX_ARGS),
        timeout=_timeout_from_env("CODEX_TIMEOUT"),
    ))
