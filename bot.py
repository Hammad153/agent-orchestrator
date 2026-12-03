"""Telegram transport for the Orchestrator.

This file only moves messages: it checks who is talking, drops duplicate
deliveries, hands text and button presses to conversation.py, and sends back
whatever it returns. All decisions live in conversation.py / service.py.
"""

import asyncio
import contextlib
import logging
import os
import re
import subprocess
import tempfile
from collections import defaultdict
from shutil import which

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import attachments
import bot_views as views
import chat_store
from agents import list_adapters, validate_agent, validate_agent_or_none
from conversation import Conversation, Reply
import service
from db import complete_task, get_all_sessions, get_config, get_task_by_id, init_db, is_session_busy
from intents import ClaudeCliResolver, Intent, RuleResolver
from task_watcher import Outgoing, TaskWatcher

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
OWNER_KEY = "telegram_chat_id"
WATCH_INTERVAL_SECONDS = 2
TYPING_INTERVAL_SECONDS = 4
MAX_RATE_LIMIT_WAIT_SECONDS = 30
TELEGRAM_TEXT_LIMIT = 4096
# Telegram delivers an album as separate messages; this long after the last one, it is complete.
ALBUM_SETTLE_SECONDS = 1.5
TASK_COMMAND = "/task"

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

AGENTS = list_adapters()
DEFAULT_AGENT = "shell"

_chat_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
# Albums still arriving: (chat id, media group id) -> {"ids", "caption", "flush"}.
_albums: dict[tuple[str, str], dict] = {}


def build_conversation() -> Conversation:
    """Natural language via the local claude CLI when present; rules otherwise."""
    use_llm = os.getenv("INTENT_RESOLVER", "claude").lower() != "rules" and ClaudeCliResolver.available()
    resolver = ClaudeCliResolver(AGENTS) if use_llm else None
    logger.info("Intent resolver: %s", "claude CLI" if use_llm else "rules only")
    return Conversation(resolver, RuleResolver(AGENTS), AGENTS)


conversation = build_conversation()


# ----------------------------------------------------------------- updates


def _chat_id(update: Update) -> str:
    """The chat an update belongs to. Every handler here is only registered for chat updates."""
    chat = update.effective_chat
    if chat is None:
        raise RuntimeError("update without a chat")
    return str(chat.id)


async def _reply(update: Update, text: str, **kwargs) -> None:
    """Answer in the chat the update came from."""
    message = update.effective_message
    if message is not None:
        await message.reply_text(text, **kwargs)


# ------------------------------------------------------------------ access


def _allowed_chats() -> set[str]:
    allowed = {c.strip() for c in os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").split(",") if c.strip()}
    owner = get_config(OWNER_KEY)
    if owner:
        allowed.add(str(owner))
    return allowed


def _is_allowed(chat_id: str, chat_type: str | None = "private") -> bool:
    """Only an allowed one-to-one chat: in a group, every member would get control."""
    return chat_type == "private" and chat_id in _allowed_chats()


def guarded(handler):
    """Owner-only, exactly-once, one-at-a-time-per-chat wrapper for every handler."""

    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat = update.effective_chat
        if chat is None:
            return
        chat_id = str(chat.id)
        if not _is_allowed(chat_id, getattr(chat, "type", None)):
            logger.warning("Ignored update from unauthorised chat %s", chat_id)
            if update.callback_query:
                await update.callback_query.answer("This bot is private.", show_alert=True)
            else:
                await _reply(update, "This bot is private.")
            return
        if not chat_store.claim_update(f"u:{update.update_id}"):
            logger.info("Skipped duplicate update %s", update.update_id)
            return
        async with _chat_locks[chat_id]:
            try:
                await handler(update, context)
            except TelegramError:
                logger.exception("Telegram error while handling update %s", update.update_id)
            except Exception:
                logger.exception("Unhandled error in update %s", update.update_id)
                with contextlib.suppress(TelegramError):
                    await context.bot.send_message(chat_id, "Something went wrong on my side handling that. Nothing was changed — please try again.")

    return wrapper


# ----------------------------------------------------------------- sending


def _markup(buttons) -> InlineKeyboardMarkup | None:
    if not buttons:
        return None
    def build(button):
        if button.url:
            return InlineKeyboardButton(button.label, url=button.url)
        return InlineKeyboardButton(button.label, callback_data=button.data)

    return InlineKeyboardMarkup([[build(b) for b in row] for row in buttons])


def _without_links(buttons):
    """The same keyboard minus link buttons — used if Telegram rejects a dashboard URL."""
    rows = [[b for b in row if not b.url] for row in buttons or []]
    return [row for row in rows if row]


async def _patiently(call):
    """Run a Telegram call, waiting out one rate-limit pause if Telegram asks for it."""
    try:
        return await call()
    except RetryAfter as limited:
        delay = getattr(limited, "retry_after", 1)
        delay = delay.total_seconds() if hasattr(delay, "total_seconds") else float(delay)
        if delay > MAX_RATE_LIMIT_WAIT_SECONDS:
            raise
        logger.warning("Telegram rate limit: waiting %.0fs", delay)
        await asyncio.sleep(delay + 0.5)
        return await call()


def _plain(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


async def _send(bot, chat_id: str, reply: Reply) -> None:
    try:
        message = await _patiently(lambda: bot.send_message(
            chat_id, reply.text, parse_mode=ParseMode.HTML,
            reply_markup=_markup(reply.buttons), disable_web_page_preview=True))
    except BadRequest as error:
        # Bad markup or a rejected link must never cost the user the message itself.
        logger.warning("Telegram rejected a message (%s); resending as plain text", error)
        message = await _patiently(lambda: bot.send_message(
            chat_id, _plain(reply.text)[:TELEGRAM_TEXT_LIMIT], reply_markup=_markup(_without_links(reply.buttons))))
    if reply.track_task is not None:
        chat_store.link_message(reply.track_task, chat_id, message.message_id)


async def _send_all(bot, chat_id: str, replies: list[Reply]) -> None:
    for reply in replies:
        await _send(bot, chat_id, reply)


async def _deliver(bot, item: Outgoing) -> None:
    """Send or edit. Raises only for failures worth retrying (network trouble)."""
    if item.edit_message_id is None:
        try:
            await _send(bot, item.chat_id, Reply(item.text, item.buttons))
        except (BadRequest, Forbidden) as error:   # permanent: retrying would loop forever
            logger.warning("Dropped a task update Telegram refused: %s", error)
        return
    try:
        await _patiently(lambda: bot.edit_message_text(
            item.text, chat_id=item.chat_id, message_id=item.edit_message_id,
            parse_mode=ParseMode.HTML, reply_markup=_markup(item.buttons), disable_web_page_preview=True))
    except BadRequest as error:
        if "not modified" not in str(error).lower():
            logger.info("Could not edit message %s: %s", item.edit_message_id, error)


async def _thinking(bot, chat_id: str, work):
    """Run blocking work off the event loop, showing 'typing…' for as long as it takes."""

    async def typing():
        while True:
            with contextlib.suppress(TelegramError):
                await bot.send_chat_action(chat_id, ChatAction.TYPING)
            await asyncio.sleep(TYPING_INTERVAL_SECONDS)

    indicator = asyncio.create_task(typing())
    try:
        return await asyncio.to_thread(work)
    finally:
        indicator.cancel()


async def _run(update: Update, context: ContextTypes.DEFAULT_TYPE, work) -> None:
    chat_id = _chat_id(update)
    replies = await _thinking(context.bot, chat_id, work)
    await _send_all(context.bot, chat_id, replies)


# ------------------------------------------------------- natural language


@guarded
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = _chat_id(update)
    text = (update.effective_message.text if update.effective_message else None) or ""
    await _run(update, context, lambda: conversation.handle_text(chat_id, text))


@guarded
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query is None:
        return
    chat_id = _chat_id(update)
    with contextlib.suppress(TelegramError):
        await query.answer()
    data = query.data or ""
    if not data.startswith("r:"):
        return
    await _run(update, context, lambda: conversation.handle_callback(chat_id, data[2:]))


# ------------------------------------------------------------------ images


async def _store_image(bot, source) -> str:
    """Download one Telegram photo or image file and store it. Returns its attachment id."""
    if (getattr(source, "file_size", None) or 0) > attachments.MAX_IMAGE_BYTES:
        raise attachments.AttachmentError(f"it is larger than {attachments.MAX_IMAGE_BYTES // (1024 * 1024)} MB")
    remote = await bot.get_file(source.file_id)
    data = bytes(await remote.download_as_bytearray())
    stored = await asyncio.to_thread(attachments.save_image, data, getattr(source, "file_name", None))
    return stored["id"]


def _images_work(chat_id: str, attachment_ids: list[str], caption: str):
    """What to do with images once they are all here: the caption is the request."""
    command, _, rest = caption.partition(" ")
    if command.split("@")[0] != TASK_COMMAND:
        return lambda: conversation.handle_images(chat_id, attachment_ids, caption)
    agent, text, session_id, working_dir = _parse_task(rest)
    if not text:
        return lambda: conversation.handle_images(chat_id, attachment_ids)

    def explicit():
        conversation.hold_images(chat_id, attachment_ids)
        return conversation.queue_explicit(chat_id, agent, text, session_id, working_dir)

    return explicit


async def _images_ready(bot, chat_id: str, attachment_ids: list[str], caption: str) -> None:
    replies = await _thinking(bot, chat_id, _images_work(chat_id, attachment_ids, caption.strip()))
    await _send_all(bot, chat_id, replies)


async def _flush_album(bot, chat_id: str, group: str) -> None:
    """Hand a whole album over as one request, once no more of it is arriving."""
    await asyncio.sleep(ALBUM_SETTLE_SECONDS)
    async with _chat_locks[chat_id]:   # a late image is still being stored: it reschedules this
        album = _albums.pop((chat_id, group), None)
        if not album:
            return
        try:
            await _images_ready(bot, chat_id, album["ids"], album["caption"])
        except Exception:
            logger.exception("Could not handle an album in chat %s", chat_id)
            with contextlib.suppress(TelegramError):
                await bot.send_message(chat_id, "Something went wrong on my side handling those images. Nothing was queued — please send them again.")


@guarded
async def on_images(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A photo, or an image sent as a file — alone or as one item of an album."""
    message = update.effective_message
    if message is None:
        return
    chat_id = _chat_id(update)
    source = message.photo[-1] if message.photo else message.document   # the last photo size is the largest
    try:
        attachment_id = await _store_image(context.bot, source)
    except attachments.AttachmentError as error:
        await _reply(update, f"I can’t use that image: {error}.")
        return
    except TelegramError:
        logger.exception("Could not download an image from Telegram")
        await _reply(update, "I couldn’t download that image from Telegram. Please send it again.")
        return
    caption = message.caption or ""
    group = message.media_group_id
    if not group:
        await _images_ready(context.bot, chat_id, [attachment_id], caption)
        return
    album = _albums.setdefault((chat_id, str(group)), {"ids": [], "caption": "", "flush": None})
    album["ids"].append(attachment_id)
    album["caption"] = album["caption"] or caption     # only one item of an album carries the caption
    if album["flush"] is not None:
        album["flush"].cancel()
    album["flush"] = asyncio.create_task(_flush_album(context.bot, chat_id, str(group)))


# ---------------------------------------------------------------- commands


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

    while True:   # flags may come in either order
        flag = next((f for f in ("--session ", "--dir ") if command.startswith(f)), None)
        if flag is None:
            break
        subparts = command[len(flag):].split(None, 1)
        if flag == "--session ":
            session_id = subparts[0] if subparts else None
        else:
            working_dir = subparts[0] if subparts else None
        command = subparts[1] if len(subparts) > 1 else ""

    return agent, command, session_id, working_dir


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Entry point when a private chat starts the bot.
    
    Access is fail-closed: if TELEGRAM_ALLOWED_CHAT_IDS is not configured
    and no owner has been explicitly set, all private chats are rejected.
    """
    chat = update.effective_chat
    chat_id = _chat_id(update)
    chat_type = getattr(chat, "type", None)
    if chat_type == "private" and not _allowed_chats():
        await _reply(update, "This bot is private.")
        return
    if not _is_allowed(chat_id, chat_type):
        await _reply(update, "This bot is private.")
        return
    await _reply(update, 
        "🤖 <b>Orchestrator is connected.</b>\n\n" + views.HELP_TEXT, parse_mode=ParseMode.HTML
    )


@guarded
async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _reply(update, views.HELP_TEXT, parse_mode=ParseMode.HTML)


@guarded
async def task_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await _reply(update, "Usage: /task <agent> [--session <session_id>] [--dir <working_dir>] <command>\n\nOr just tell me in plain words what you need.")
        return
    agent, command, session_id, working_dir = _parse_task(" ".join(context.args))
    if not command:
        await _reply(update, "Please provide a command.")
        return
    chat_id = _chat_id(update)
    await _run(update, context, lambda: conversation.queue_explicit(chat_id, agent, command, session_id, working_dir))


def _intent_command(build):
    """A slash command that maps straight onto a structured intent."""

    @guarded
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = _chat_id(update)
        intent = build(context.args or [])
        await _run(update, context, lambda: conversation.run_intent(chat_id, intent))

    return handler


def _task_id_arg(args: list[str]) -> int | None:
    try:
        return int(args[0].lstrip("#")) if args else None
    except ValueError:
        return None


status_cmd = _intent_command(lambda args: Intent("status"))
processes_cmd = _intent_command(lambda args: Intent("list_processes"))
agents_cmd = _intent_command(lambda args: Intent("list_agents"))
projects_cmd = _intent_command(lambda args: Intent("list_projects"))
stop_cmd = _intent_command(lambda args: Intent("stop", task_id=_task_id_arg(args)))
register_cmd = _intent_command(lambda args: Intent(
    "register_session",
    name=args[0] if args else None,
    agent=args[1].lower() if len(args) > 1 and args[1].lower() in AGENTS else None,
))
templates_cmd = _intent_command(lambda args: Intent("templates"))
schedules_cmd = _intent_command(lambda args: Intent("schedules"))


@guarded
async def sessions_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args or []
    chat_id = _chat_id(update)
    if not args:
        await _run(update, context, lambda: conversation.run_intent(chat_id, Intent("list_sessions")))
        return
    if not validate_agent_or_none(args[0]):
        await _reply(update, f"Unknown agent: {args[0]}. Available: {', '.join(AGENTS)}")
        return
    # /sessions <agent> [keyword] — the original filter form
    agent_filter, keyword = args[0], (args[1].lower() if len(args) > 1 else None)
    sessions = [s for s in get_all_sessions()
                if s["agent"] == agent_filter and (keyword is None or keyword in s["session_id"].lower())]
    if not sessions:
        await _reply(update, f"No {agent_filter} sessions" + (f" matching '{keyword}'" if keyword else "") + " found.")
        return
    lines = [f"📋 <b>{views.esc(agent_filter)} sessions:</b>"]
    for s in sessions:
        emoji = "⚡" if is_session_busy(s["session_id"]) else "💤"
        lines.append(f"{emoji} <b>{views.esc(s['session_id'])}</b> [{views.esc(s['status'])}] ({s['task_count']} tasks)")
    await _reply(update, "\n".join(lines), parse_mode=ParseMode.HTML)


@guarded
async def done_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    task_id = _task_id_arg(context.args or [])
    if task_id is None:
        await _reply(update, "Usage: /done <id>")
        return
    task = get_task_by_id(task_id)
    if not task:
        await _reply(update, f"Task #{task_id} doesn’t exist.")
        return
    if task["status"] == "running":
        await _reply(update, f"Task #{task_id} is still running. Stop it first with /stop {task_id}, or wait for it to finish.")
        return
    if service.task_state(task) == "completed":
        await _reply(update, f"Task #{task_id} is already completed.")
        return
    complete_task(task_id, output="Marked done by user")
    await _reply(update, f"✅ Task #{task_id} marked complete.")


@guarded
async def check_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Probe whether agents can perform common actions (file writes, package managers, git, network)."""
    agent_name = context.args[0] if context.args else "shell"
    if agent_name not in AGENTS:
        await _reply(update, f"Unknown agent: {agent_name}. Available: {', '.join(AGENTS)}")
        return
    await _reply(update, "\n".join(await asyncio.to_thread(_capability_report, agent_name)), parse_mode=ParseMode.HTML)


def _capability_report(agent_name: str) -> list[str]:
    lines = [f"🔧 <b>Agent capability check: {views.esc(agent_name)}</b>"]
    try:
        with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".txt") as f:
            f.write("orchestrator capability check")
            tmp_path = f.name
        os.unlink(tmp_path)
        lines.append("✅ File write: OK")
    except OSError as exc:
        lines.append(f"❌ File write: FAILED ({views.esc(exc)})")

    for pkg in ("pnpm", "npm", "yarn"):
        path = which(pkg)
        lines.append(f"✅ {pkg}: found at {views.esc(path)}" if path else f"⚠️ {pkg}: not found")

    try:
        result = subprocess.run(["git", "--version"], capture_output=True, text=True, timeout=5)
        lines.append(f"✅ Git: {views.esc(result.stdout.strip())}" if result.returncode == 0 else "⚠️ Git: not found")
    except (OSError, subprocess.SubprocessError):
        lines.append("⚠️ Git: not found")

    if agent_name in ("opencode", "claude", "codex"):
        binary = which(agent_name)
        lines.append(f"✅ {agent_name} binary: found at {views.esc(binary)}" if binary else f"❌ {agent_name} binary: not found on PATH")

    try:
        result = subprocess.run(["python3", "-c", "import socket; socket.gethostbyname('registry.npmjs.org')"],
                                capture_output=True, text=True, timeout=5)
        lines.append("✅ Network: DNS resolution OK" if result.returncode == 0 else "⚠️ Network: DNS resolution failed")
    except (OSError, subprocess.SubprocessError):
        lines.append("⚠️ Network: unable to test")
    return lines


# ----------------------------------------------------------------- watcher


async def _watch_tasks(application: Application) -> None:
    """Push real task state changes to Telegram for as long as the bot runs."""
    watcher = TaskWatcher(conversation, lambda: get_config(OWNER_KEY))
    while True:
        try:
            failed_chats = set()
            for item in await asyncio.to_thread(watcher.poll):
                if item.chat_id in failed_chats:
                    continue   # keep order: don't send a later update before an earlier one
                try:
                    await _deliver(application.bot, item)
                except TelegramError:
                    logger.exception("Could not deliver a task update; will retry")
                    failed_chats.add(item.chat_id)
                    continue
                if item.delivered:
                    await asyncio.to_thread(item.delivered)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Task watcher iteration failed")
        await asyncio.sleep(WATCH_INTERVAL_SECONDS)


async def _post_init(application: Application) -> None:
    application.bot_data["watcher"] = asyncio.create_task(_watch_tasks(application))


async def _post_shutdown(application: Application) -> None:
    watcher = application.bot_data.get("watcher")
    if watcher:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher


def build_application() -> Application:
    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN environment variable is required")
    application = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .concurrent_updates(True)       # a slow interpretation never blocks a button press
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )
    commands = {
        "start": start, "help": help_cmd, "task": task_cmd, "sessions": sessions_cmd, "status": status_cmd,
        "processes": processes_cmd, "register": register_cmd, "check": check_cmd, "done": done_cmd,
        "agents": agents_cmd, "projects": projects_cmd, "stop": stop_cmd, "templates": templates_cmd,
        "schedules": schedules_cmd,
    }
    for name, handler in commands.items():
        application.add_handler(CommandHandler(name, handler))
    application.add_handler(CallbackQueryHandler(on_button))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.UpdateType.MESSAGE, on_text))
    application.add_handler(MessageHandler((filters.PHOTO | filters.Document.IMAGE) & filters.UpdateType.MESSAGE, on_images))
    return application


def main():
    init_db()
    chat_store.init()
    application = build_application()
    # Warn if access control is not configured — this is a security requirement.
    owner = chat_store.get_config(OWNER_KEY) if hasattr(chat_store, "get_config") else None
    # chat_store has get_config via db.get_config, but we check differently:
    from db import get_config as db_get_config
    configured_owner = db_get_config("telegram_chat_id")
    configured_allowed = os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").strip()
    if not configured_allowed and not configured_owner:
        logger.warning(
            "TELEGRAM_ALLOWED_CHAT_IDS is not set and no owner is configured. "
            "The bot will reject all private chats. Set TELEGRAM_ALLOWED_CHAT_IDS "
            "with comma-separated chat IDs, or configure an owner explicitly."
        )
    print("[Bot] Started. Listening for messages...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
