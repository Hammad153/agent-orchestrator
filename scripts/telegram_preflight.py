"""Check that the Telegram bot is ready to (re)start — without touching the running bot.

Run with:  make verify-bot

It never calls getUpdates, never sets or deletes a webhook, and never sends a
message, so it cannot interfere with a bot that is already polling. It only
asks Telegram who the token belongs to and whether a webhook is configured.
"""

from __future__ import annotations

import os
import shutil
import sys

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

API_TIMEOUT = 10
results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else ""))
    return ok


def telegram(token: str, method: str) -> dict:
    response = requests.get(f"https://api.telegram.org/bot{token}/{method}", timeout=API_TIMEOUT)
    return response.json()


def main() -> int:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    check("TELEGRAM_BOT_TOKEN is set", bool(token), "" if token else "add it to .env")
    if not token:
        return 1

    # 1. The new code imports and wires up every handler.
    try:
        import bot
        import chat_store
        import db

        db.init_db()
        chat_store.init()
        application = bot.build_application()
        handlers = application.handlers[0]
        commands = sorted({c for h in handlers if hasattr(h, "commands") for c in h.commands})
        check("Bot code loads and builds its application", True, f"{len(handlers)} handlers")
        check("Slash commands registered", {"task", "sessions", "status", "stop", "register", "done"} <= set(commands), ", ".join(commands))
        kinds = {type(h).__name__ for h in handlers}
        check("Button presses are handled", "CallbackQueryHandler" in kinds)
        check("Plain messages are handled", "MessageHandler" in kinds)
    except Exception as exc:  # report, don't crash: this is a diagnostic
        check("Bot code loads and builds its application", False, repr(exc))
        return 1

    # 2. Telegram accepts the token; polling will not be blocked by a webhook.
    try:
        me = telegram(token, "getMe")
        check("Telegram accepts the token", bool(me.get("ok")), f"@{me['result']['username']}" if me.get("ok") else str(me.get("description")))
        hook = telegram(token, "getWebhookInfo")
        url = (hook.get("result") or {}).get("url", "")
        check("No webhook is set (the bot uses polling)", bool(hook.get("ok")) and not url,
              "polling will work" if not url else "a webhook is set; the bot removes it when it starts polling")
        pending = (hook.get("result") or {}).get("pending_update_count", 0)
        print(f"INFO  {pending} update(s) waiting at Telegram" + (" — they will be delivered to the bot when it next polls" if pending else ""))
    except (requests.RequestException, ValueError, KeyError) as exc:
        check("Telegram is reachable", False, repr(exc))

    # 3. Local prerequisites.
    owner = db.get_config(bot.OWNER_KEY)
    check("An owner chat is recorded", bool(owner), "only that private chat can use the bot" if owner
          else "the first private chat to send /start becomes the owner — do it right after starting")
    has_claude = shutil.which("claude") is not None
    check("Language understanding available (claude CLI)", has_claude,
          "natural-language messages will be interpreted" if has_claude else "the bot will fall back to fixed phrases and buttons")
    dashboard = os.getenv("DASHBOARD_URL", "")
    print("INFO  DASHBOARD_URL " + (f"is set: messages will link to the dashboard ({dashboard})" if dashboard
                                    else "is not set: messages will not include dashboard links"))
    print(f"INFO  Agents on this machine: {', '.join(bot.AGENTS)}")

    failed = [name for name, ok, _ in results if not ok]
    print("\n" + ("Ready to restart." if not failed else f"{len(failed)} check(s) need attention before restarting."))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
