import logging
import os

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

from db import (
    init_db,
    add_task,
    get_config,
    set_config,
    get_recent_tasks,
    complete_task,
    get_session_status,
    is_session_busy,
    transaction,
    register_session,
    get_all_sessions,
)
from agents import list_adapters

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

AGENTS = list_adapters()
DEFAULT_AGENT = "shell"


def _parse_task(text: str):
    """Return (agent, command, session_id, working_dir).
    Format: /task <agent> [--session <session_id>] [--dir <working_dir>] <command>
    """
    parts = text.strip().split(None, 1)
    if not parts:
        return DEFAULT_AGENT, "", None, None
    first = parts[0]
    rest = parts[1] if len(parts) > 1 else ""

    if first not in AGENTS:
        return DEFAULT_AGENT, text.strip(), None, None

    agent = first
    session_id = None
    working_dir = None
    command = rest

    # Optional --session flag
    if rest.startswith("--session "):
        flag_rest = rest[len("--session "):]
        subparts = flag_rest.split(None, 1)
        session_id = subparts[0]
        command = subparts[1] if len(subparts) > 1 else ""
        rest = command

    # Optional --dir flag
    if rest.startswith("--dir "):
        flag_rest = rest[len("--dir "):]
        subparts = flag_rest.split(None, 1)
        working_dir = subparts[0]
        command = subparts[1] if len(subparts) > 1 else ""

    return agent, command, session_id, working_dir


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    set_config("telegram_chat_id", chat_id)
    agents_list = ", ".join(AGENTS)
    await update.message.reply_text(
        "🤖 <b>Agent Orchestrator connected!</b>\n\n"
        "Send me tasks like:\n"
        "<code>/task shell ls -la</code>\n"
        "<code>/task claude write a python script</code>\n"
        "<code>/task codex explain this code</code>\n"
        "<code>/task opencode --session my-session check if refactor is done</code>\n"
        "<code>/task claude --session zerp --dir /home/devahmad/Desktop/zerp check uncommitted files</code>\n"
        "<code>/task python:my_module.my_func</code>\n\n"
        f"Available agents: {agents_list}\n\n"
        "Commands:\n"
        "/task &lt;agent&gt; [--session &lt;session_id&gt;] [--dir &lt;working_dir&gt;] &lt;command&gt; — Queue a new task\n"
        "/agents — List available agents\n"
        "/sessions — List all sessions\n"
        "/sessions &lt;agent&gt; — Filter sessions by agent (e.g. opencode, claude, codex)\n"
        "/sessions &lt;agent&gt; &lt;keyword&gt; — Filter sessions by agent + keyword\n"
        "/sessions &lt;session_id&gt; — Detail view for a specific session\n"
        "/processes — Show running agent processes on this machine\n"
        "/register &lt;session_id&gt; [agent] — Register an existing session\n"
        "/check [agent] — Probe agent capabilities (file writes, package managers, git, network)\n"
        "/status — Show recent tasks\n"
        "/done &lt;id&gt; — Mark a task complete",
        parse_mode="HTML",
    )


async def agents_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Available agents:\n" + "\n".join(f"• {a}" for a in AGENTS)
    )


async def sessions_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args

    if not args:
        # List all sessions
        sessions = get_all_sessions()
        if not sessions:
            await update.message.reply_text("No sessions found yet.")
            return
        lines = ["📋 <b>All sessions:</b>"]
        for s in sessions:
            busy = is_session_busy(s["session_id"])
            emoji = "🔄" if busy else "✅"
            lines.append(
                f"{emoji} <b>{s['session_id']}</b> [{s['agent']}] [{s['status']}] ({s['task_count']} tasks)"
            )
        lines.append("\nUsage:")
        lines.append("• <code>/sessions</code> — list all")
        lines.append("• <code>/sessions &lt;agent&gt;</code> — filter by agent (e.g. opencode, claude, codex)")
        lines.append("• <code>/sessions &lt;agent&gt; &lt;keyword&gt;</code> — filter by agent + keyword in session id")
        lines.append("• <code>/sessions &lt;session_id&gt;</code> — detail view for a specific session")
        await update.message.reply_text("\n".join(lines), parse_mode="HTML")
        return

    # Determine if first arg is an agent filter
    first = args[0]
    agent_filter = first if first in AGENTS else None
    keyword = args[1] if len(args) > 1 else None

    if agent_filter and not keyword:
        # /sessions opencode  -> list all opencode sessions
        sessions = [s for s in get_all_sessions() if s["agent"] == agent_filter]
        if not sessions:
            await update.message.reply_text(f"No {agent_filter} sessions found.")
            return
        lines = [f"📋 <b>{agent_filter} sessions:</b>"]
        for s in sessions:
            busy = is_session_busy(s["session_id"])
            emoji = "🔄" if busy else "✅"
            lines.append(
                f"{emoji} <b>{s['session_id']}</b> [{s['status']}] ({s['task_count']} tasks)"
            )
        lines.append("\nUse <code>/sessions &lt;session_id&gt;</code> for details.")
        await update.message.reply_text("\n".join(lines), parse_mode="HTML")
        return

    if agent_filter and keyword:
        # /sessions opencode preserve -> opencode sessions matching keyword
        sessions = [
            s for s in get_all_sessions()
            if s["agent"] == agent_filter and keyword.lower() in s["session_id"].lower()
        ]
        if not sessions:
            await update.message.reply_text(f"No {agent_filter} sessions matching '{keyword}' found.")
            return
        lines = [f"📋 <b>{agent_filter} sessions matching '{keyword}':</b>"]
        for s in sessions:
            busy = is_session_busy(s["session_id"])
            emoji = "🔄" if busy else "✅"
            lines.append(
                f"{emoji} <b>{s['session_id']}</b> [{s['status']}] ({s['task_count']} tasks)"
            )
        await update.message.reply_text("\n".join(lines), parse_mode="HTML")
        return

    # Single arg that's not an agent -> detail view for exact session_id
    session_id = first
    tasks = get_session_status(session_id)
    if not tasks:
        await update.message.reply_text(f"No tasks found for session <b>{session_id}</b>.", parse_mode="HTML")
        return
    busy = is_session_busy(session_id)
    status_emoji = {"pending": "⏳", "running": "🔄", "completed": "✅", "failed": "❌", "registered": "📌"}
    lines = [f"📋 <b>Session:</b> {session_id}", f"🔄 <b>Busy:</b> {'Yes' if busy else 'No'}\n"]
    for t in tasks:
        emoji = status_emoji.get(t["status"], "❓")
        lines.append(f"{emoji} #{t['id']} [{t['agent']}] [{t['status']}] {t['command'][:60]}")
        if t.get("response"):
            lines.append(f"   → {t['response'][:120]}")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def processes_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """List running agent processes on the system (opencode, claude, codex) with working dirs."""
    import subprocess
    import os

    agents_to_check = ["opencode", "claude", "codex"]
    found = []

    for agent_name in agents_to_check:
        try:
            result = subprocess.run(
                ["pgrep", "-a", agent_name],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.stdout.strip():
                for line in result.stdout.strip().split("\n"):
                    # Extract PID (first field)
                    parts = line.split(None, 1)
                    if parts:
                        pid = parts[0]
                        # Try to get working directory
                        try:
                            cwd = os.readlink(f"/proc/{pid}/cwd")
                        except Exception:
                            cwd = "?"
                        found.append(f"• {agent_name} (PID {pid}): {cwd}")
        except Exception:
            pass

    if not found:
        await update.message.reply_text("No agent processes found running on the system.")
        return

    lines = ["🖥️ <b>Running agent processes:</b>\n"] + found
    lines.append("\n💡 Use <code>/register &lt;session_id&gt; &lt;agent&gt;</code> to register one.")
    lines.append("Example: <code>/register preserve opencode</code>")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def register_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /register <session_id> [agent]")
        return
    session_id = context.args[0]
    agent = context.args[1] if len(context.args) > 1 else "opencode"
    register_session(session_id, agent=agent, note="Manually registered")
    await update.message.reply_text(
        f"📌 Registered session <b>{session_id}</b> as agent <b>{agent}</b>.", parse_mode="HTML"
    )


async def check_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Probe whether agents can perform common actions (file writes, package managers, git, network)."""
    import subprocess
    import tempfile
    import os as _os

    agent_name = (context.args[0] if context.args else "shell")

    if agent_name not in AGENTS:
        await update.message.reply_text(f"Unknown agent: {agent_name}. Available: {', '.join(AGENTS)}")
        return

    lines = [f"🔧 <b>Agent capability check: {agent_name}</b>"]

    # Test 1: File write
    try:
        with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".txt") as f:
            f.write("orchestrator capability check")
            tmp_path = f.name
        _os.unlink(tmp_path)
        lines.append("✅ File write: OK")
    except Exception as exc:
        lines.append(f"❌ File write: FAILED ({exc})")

    # Test 2: Package manager
    for pkg in ("pnpm", "npm", "yarn"):
        try:
            result = subprocess.run(["which", pkg], capture_output=True, text=True, timeout=5)
            if result.returncode == 0:
                lines.append(f"✅ {pkg}: found at {result.stdout.strip()}")
            else:
                lines.append(f"⚠️ {pkg}: not found")
        except Exception:
            lines.append(f"⚠️ {pkg}: not found")

    # Test 3: Git
    try:
        result = subprocess.run(["git", "--version"], capture_output=True, text=True, timeout=5)
        if result.returncode == 0:
            lines.append(f"✅ Git: {result.stdout.strip()}")
        else:
            lines.append("⚠️ Git: not found")
    except Exception:
        lines.append("⚠️ Git: not found")

    # Test 4: Agent binary
    from shutil import which
    if agent_name == "opencode":
        binary = which("opencode")
    elif agent_name == "claude":
        binary = which("claude")
    elif agent_name == "codex":
        binary = which("codex")
    else:
        binary = None

    if binary:
        lines.append(f"✅ {agent_name} binary: found at {binary}")
    else:
        lines.append(f"❌ {agent_name} binary: not found on PATH")

    # Test 5: Network (quick DNS check)
    try:
        result = subprocess.run(["python3", "-c", "import socket; socket.gethostbyname('registry.npmjs.org')"], capture_output=True, text=True, timeout=5)
        if result.returncode == 0:
            lines.append("✅ Network: DNS resolution OK")
        else:
            lines.append("⚠️ Network: DNS resolution failed")
    except Exception:
        lines.append("⚠️ Network: unable to test")

    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def task_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /task <agent> [--session <session_id>] [--dir <working_dir>] <command>")
        return
    text = " ".join(context.args)
    agent, command, session_id, working_dir = _parse_task(text)
    if not command:
        await update.message.reply_text("Please provide a command.")
        return
    task_id = add_task(command, agent=agent, session_id=session_id, working_dir=working_dir)
    session_info = f" (session: {session_id})" if session_id else ""
    dir_info = f" (dir: {working_dir})" if working_dir else ""
    await update.message.reply_text(f"➕ Task #{task_id} queued on [{agent}]{session_info}{dir_info}: {command}")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tasks = get_recent_tasks(5)
    if not tasks:
        await update.message.reply_text("No tasks yet.")
        return
    lines = ["📋 <b>Recent tasks:</b>"]
    for t in tasks:
        session_info = f" [{t['session_id']}]" if t.get("session_id") else ""
        lines.append(f"#{t['id']} [{t['agent']}] [{t['status']}]{session_info} {t['command'][:50]}")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def done_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /done &lt;id&gt;")
        return
    try:
        task_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Invalid task id.")
        return
    complete_task(task_id, output="Marked done by user")
    await update.message.reply_text(f"✅ Task #{task_id} marked complete.")


def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN environment variable is required")
    init_db()
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("agents", agents_cmd))
    app.add_handler(CommandHandler("sessions", sessions_cmd))
    app.add_handler(CommandHandler("processes", processes_cmd))
    app.add_handler(CommandHandler("register", register_cmd))
    app.add_handler(CommandHandler("check", check_cmd))
    app.add_handler(CommandHandler("task", task_cmd))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("done", done_cmd))
    print("[Bot] Started. Listening for commands...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
