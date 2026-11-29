# Telegram verification after a restart

The conversation logic is covered by automated tests and by runs against the real
language model. What those cannot cover is Telegram itself: real delivery, real
buttons, real message edits. This is the checklist for that, in about five minutes.

## Before restarting

```
make test         # everything passes
make verify-bot   # read-only: never polls, never sends, cannot disturb a running bot
```

`make verify-bot` confirms the code loads, every handler is registered, Telegram
accepts the token, no webhook blocks polling, an owner chat is recorded and the
`claude` CLI is available.

## Restart

```
make stop && make run
```

Expect in the terminal: `Intent resolver: claude CLI` and `[Bot] Started. Listening for messages...`.
`Conflict: terminated by other getUpdates request` means a second copy of the bot is
running with the same token — stop it.

## In Telegram

Use a scratch folder for this, not a real project.

| # | Do | Expect | Proves |
|---|----|--------|--------|
| 1 | Send `what's running?` | An immediate answer | Delivery, owner check |
| 2 | Send `show my sessions`, tap a session | A session card with buttons | Inline keyboards, button presses |
| 3 | Send `add a project called Scratch at /tmp/orch-scratch` (create the folder first) | "Saved project Scratch" | Language understanding, project memory |
| 4 | Send `ask Claude to create a file called hello.txt containing hi, in Scratch` | "Queued for Claude", then **the same message** changes to "Claude is working", then to "Claude finished"; a separate notification arrives with the result | Message editing, notifications, the worker |
| 5 | Send `now add a second line saying bye` | The card ends with "↩️ Claude resumed its own earlier conversation", and the file has both lines | Native session continuation |
| 6 | Send `use the shell to list the files in Scratch` | The exact command is shown with **Run it**; nothing runs until you tap | Shell confirmation |
| 7 | Tap **Run it** twice quickly | It runs once; the second tap says the button was already used | Duplicate protection |
| 8 | Send `/task shell --dir /tmp/orch-scratch sleep 120`, wait for the card to say "Shell is working", send `what's running?` (keep that reply for step 9), then send `stop the current task` and tap **Yes, stop it** | "Stopped #N. The agent process was terminated", and the card changes to "Stopped" | Real process termination |
| 9 | In the `what's running?` reply from step 8, tap the old **⏹ Stop #N** button | "Task #N isn't active any more" — nothing happens | Old buttons are harmless |
| 10 | Send `/task shell --dir /tmp/orch-scratch exit 3` | The card changes to "Shell failed"; a notice explains what happened, with **Retry** | Failures reported as failures |
| 11 | From a second Telegram account, send the bot anything | "This bot is private." | Access control |
| 12 | Open a result longer than a screen, tap **Next part** | The next part arrives as a new message | Long-message handling |

If `DASHBOARD_URL` is set: tap **Open in dashboard** on any task card. If Telegram
refuses the address, the bot logs `Telegram rejected a message` and resends the
message without the link — then use a hostname or https address instead.

## If something is off

- No reply at all: check the bot terminal. `Ignored update from unauthorised chat` means the chat is not the recorded owner.
- Replies but never understands: `Intent resolver: rules only` in the log means the `claude` CLI was not found on the bot's PATH.
- "No worker seems to be running": the worker or dashboard process is not running; tasks wait in the queue.
- A card stuck on "working" after the agent is gone: the next idle worker marks it "Interrupted" within about a minute.

## Not verifiable in advance

Telegram rate limiting (the bot waits and retries once when asked to, but this has
only been exercised against a stand-in) and behaviour under a poor mobile connection.
