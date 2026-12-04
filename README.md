# Local Agent Orchestrator

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Run tasks on your machine through different AI agents (shell, Python, OpenCode, Claude Code, Codex), get notified when they finish, and assign new tasks remotely from your phone via **Telegram** or a **web dashboard**.

Think of it as a personal, self-hosted "agent control center" that runs entirely on your machine — no cloud account required.

---

## What it does

| From your phone | What happens |
|-----------------|--------------|
| Send `/task claude write a script` via Telegram | The task is queued, Claude Code runs it on your machine, and you get a Telegram message when it's done |
| Open `http://<tailscale-ip>:5000` on your phone's browser | A mobile-friendly dashboard lets you add, view, cancel, and mark tasks complete |

### Supported agents

| Agent | What it runs | How to enable |
|-------|-------------|---------------|
| `shell` | Any shell command (`ls`, `pytest`, `git status`, etc.) | Built-in — always available |
| `python` | Python functions (`python:my_module.my_func`) | Built-in — always available |
| `claude` | Claude Code (`claude -p "..."`) | Install the `claude` CLI |
| `codex` | OpenAI Codex (`codex exec "..."`) | Install the `codex` CLI |
| `opencode` | OpenCode (`opencode run "..."`) | Install the `opencode` CLI |

---

## Architecture

```
Your Phone ──┬── Telegram bot ───► bot.py ──────────┐
             └── Web dashboard ───► dashboard.py ───┼──► SQLite queue (orchestrator.db)
                                                      │
                                                    worker.py (polls queue, dispatches to agent)
                                                      │
                                                      ├─► shell / python / claude / codex / opencode
                                                      │
                                                      └──► Telegram notification (done/failed)
```

---

## Prerequisites

- A machine running Linux, macOS, or Windows (with WSL)
- Python 3.12 or newer
- `git`, `make`, and a C compiler toolchain where Python dependencies need building
- A Telegram account
- (Optional) Tailscale for secure remote access from outside your home network

---

## Step 1: Create a Telegram bot

1. Open the **Telegram** app on your phone
2. Search for **@BotFather** and start a chat
3. Send `/newbot`
4. Give your bot a name (e.g. `My Agent Bot`)
5. Give it a username (must end in `bot`, e.g. `my_agent_orchestrator_bot`)
6. BotFather will reply with a token like:
   `123456789:ABCdefGHIjklMNOpqrsTUVwxyz`
   **Copy this token — you'll need it in `.env`**
7. Open a chat with **your new bot** (search for its username) and send `/start`
   - This registers your chat ID so the bot knows where to send notifications

---

## Step 2: Download and install

```bash
# Get the latest source from GitHub
git clone https://github.com/Hammad153/agent-orchestrator.git
cd agent-orchestrator

# Create a virtual environment, install dependencies, and create .env
make setup
```

Alternatively, download and extract the ZIP from the repository's GitHub page, then run `make setup` in the extracted folder. Git is needed for the clone and update instructions below.

Your `.env` should look like:

```
TELEGRAM_BOT_TOKEN=123456789:ABCdefGHIjklMNOpqrsTUVwxyz
DASHBOARD_USERNAME=admin
DASHBOARD_PASSWORD_HASH=your-scrypt-hash
FLASK_SECRET_KEY=your-long-random-secret
```

After `make setup`, edit `.env` and set your own Telegram token, dashboard username, and a persistent random `FLASK_SECRET_KEY` (for example, `python3 -c 'import secrets; print(secrets.token_hex(32))'`). The token is required to start the Telegram bot. Then run `make generate-password`; it prompts for a password and prints a scrypt hash. Copy that hash into `DASHBOARD_PASSWORD_HASH` in `.env`. The configured username must match exactly (apart from surrounding whitespace). Set `DASHBOARD_COOKIE_SECURE=true` when TLS terminates before Flask; direct HTTPS requests are detected automatically.

The example values above are placeholders. Each installation needs its own bot token, dashboard credentials, and Flask secret. Never publish or share your `.env` file. The `.env`, database, attachments, and virtual environment are excluded from Git.

> ⚠️ **Never share your `.env` file.** It contains your bot token and authentication secrets.

`make setup` creates `.venv`, installs the application dependencies, and copies `.env.example` to `.env` if one does not already exist. To do those steps manually instead:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

### Updating a source install

Back up `orchestrator.db` before updating if you need to preserve task history and schedules. Stop the running services, then from the install directory:

```bash
git pull --ff-only
.venv/bin/pip install -r requirements.txt
```

Restart the services with `make run`. Keep your existing `.env`; updates do not replace it. For a GitHub release, select the desired version under **Releases**, or check out its tag with `git checkout <version-tag>` instead of pulling the latest `main` branch.

---

## Step 3: Install the CLIs for the agents you want

Install only the agents you plan to use. The worker auto-detects which CLIs are installed.

| Agent | Install command | Binary detected |
|-------|----------------|-----------------|
| **shell** | Built-in — no install needed | Always available |
| **python** | Built-in — no install needed | Always available |
| **Claude Code** | `npm install -g @anthropic/claude-code` | `claude` |
| **Codex** | `npm install -g @openai/codex` | `codex` |
| **OpenCode** | Follow OpenCode installation instructions | `opencode` |

Example (Node.js must be installed):

```bash
npm install -g @anthropic/claude-code
npm install -g @openai/codex
```

Verify they're available:

```bash
which claude   # should print a path
which codex    # should print a path
```

---

## Step 4: Set up secure remote access (Tailscale)

If you want to access your dashboard from outside your home WiFi (e.g. on mobile data), use **Tailscale**. It creates a private encrypted network — no open ports, no public IP exposure.

### On your machine (Linux/macOS):

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
```

Follow the link it prints to authenticate in a browser.

Then get your machine's Tailscale IP:

```bash
tailscale ip -4
# Example output: 100.64.0.1
```

### On your phone:

1. Install **Tailscale** from the Google Play Store or Apple App Store
2. Log in with the same Tailscale account
3. Connect to the network

Now you can reach your machine at `http://100.64.0.1:5000` (use your actual Tailscale IP) from anywhere.

> If you're only using the orchestrator on the same WiFi, you can skip Tailscale and use your machine's local IP (e.g. `192.168.1.50:5000`). However, this is **unencrypted** and only works on the same network.

---

## Step 5: Run the components

Open three terminal windows (or use `tmux`/`screen`):

### Terminal 1 — Worker (runs the tasks)

```bash
cd agent-orchestrator
source .venv/bin/activate
./run_worker.sh
```

You should see:
```
[Worker] Started. Agents: claude, codex, opencode, python, shell. Polling every 5s...
```

### Terminal 2 — Telegram bot (receives commands from your phone)

```bash
cd agent-orchestrator
source .venv/bin/activate
./run_bot.sh
```

You should see:
```
[Bot] Started. Listening for commands...
```

### Terminal 3 — Web dashboard (mobile UI)

```bash
cd agent-orchestrator
source .venv/bin/activate
./run_dashboard.sh
```

You should see:
```
 * Running on http://0.0.0.0:5000
```

Open `http://<your-tailscale-ip>:5000` on your phone's browser. Sign in with `DASHBOARD_USERNAME` and the password used to generate `DASHBOARD_PASSWORD_HASH`.

---

## Step 6: Send your first task

### Via Telegram

Open your bot's chat and send:

```
/task shell ls -la
```

The bot replies with a status card that updates itself as the task runs, then a separate notice with the result:

```
✅ Shell finished · #1

Task: ls -la

Ran for 0s.

Result:
total 12
drwxrwxr-x  2 user user 4096 ...
```

You can also just write what you want — see *Talking to the bot* below.

### Via web dashboard

1. Open `http://<tailscale-ip>:5000`
2. Log in
3. Select an agent from the dropdown (e.g. `claude`)
4. Type your command (e.g. `write a hello world python script`)
5. Click **Add Task**
6. Watch the status change from `pending` → `running` → `completed`

---

## Talking to the bot

You don't need commands. Message the bot the way you would message a colleague:

| You say | What happens |
|---------|--------------|
| "Ask Claude to review the API in Zerp" | Queues the task for Claude in the Zerp folder and shows a live status message |
| "Also fix the failing tests" | Queues a follow-up in the same session, with the previous result attached as context |
| "Continue where we stopped" | Continues the session you were last working in |
| "Show my sessions" → "continue the second one" | Lists sessions with buttons; ordinals refer to the list just shown |
| "What's running?" / "Is OpenCode still working?" | Shows what is running, queued and recently finished |
| "What did it say?" | Shows the result of the task you were last looking at |
| "Stop the current task" / "stop the one working on Zerp" | Asks you to confirm, then terminates that agent process |
| "Switch to IngestLMS" / "use Codex from now on" | Changes what your next messages refer to. A named agent stays the default until you name another; the shell is never a default |
| "No, I meant IngestLMS" | Redoes your last request there. A task that hasn't started is moved; a running one is only stopped if you say so |
| "Add a project called Atlas at /home/me/atlas" | Remembers the folder so you can just say "in Atlas" from then on |
| "Register this OpenCode session" | Lists agent programs running on the machine to pick from |

**What it remembers.** The project, session and agent you last worked with (for six hours), and the last list it showed you. Projects are learned automatically from folders your tasks have run in.

**When it asks instead of acting.** If it can't tell which project, agent or session you mean — nothing named and no recent context — it asks with buttons rather than guessing. A name that only *resembles* an existing session or project is offered as a choice, never assumed. It never switches agent unless you name one, and it never picks `shell` or `python` on its own.

**Shell commands are confirmed.** When you ask in plain words for something to be run with the shell, the bot shows you the exact command and the folder and waits for you to tap **Run it**. A command you type out exactly (or send with `/task shell …`) runs without the extra step.

**Live updates.** The message confirming a task is edited in place as the task goes from queued to running to finished, with its running time. When it ends you get a separate notification with the start of the result. A failure says what went wrong and what you can do, with **Retry** and **Continue** buttons. Long results are read in parts ("Next part 2/4"). Tasks queued from the dashboard are announced too.

**Dashboard links.** Set `DASHBOARD_URL` in `.env` to the address your phone uses (for example `http://100.64.0.1:5000`) and task and session messages get an "Open in dashboard" button.

**How it understands you.** Messages are interpreted by the `claude` CLI on your machine, with every tool disabled and its answer checked against a fixed list of actions — it can only *interpret*, never run anything. Expect a reply in about 5–8 seconds; very short read-only requests ("sessions", "what's running?") are answered instantly without it. If the `claude` CLI is missing or fails, the bot falls back to a small set of fixed phrases and otherwise offers buttons. Set `INTENT_RESOLVER=rules` to turn the language model off.

**Who can use it.** Only the private chat that first sent `/start`. Everyone else — and every group chat — gets "This bot is private." To allow more private chats, list their ids in `TELEGRAM_ALLOWED_CHAT_IDS`. If you are setting the bot up fresh, send `/start` yourself straight away: the first private chat to do so becomes the owner.

**Good to know**

- **"Continue" really continues, where the agent supports it.** Claude and OpenCode resume their own earlier conversation in that session, with full memory of it. That needs the same agent, the same session and the same folder. Otherwise — Codex, a different agent taking over, or a conversation the agent no longer has — the task starts a fresh agent run with the previous task's request and the end of its output attached. The bot tells you which of the two happened; the message says "resumed its own earlier conversation" only when it did.
- A session's first task under this version starts a new agent conversation, so sessions that existed before the upgrade continue with attached context the first time.
- For the `shell` agent, say the command itself ("use the shell to run `git status` in Zerp").
- Stopping a task terminates the agent immediately; anything it already changed on disk stays.
- Only one task runs at a time per session and per folder, even with several workers, so two agents never edit the same project at once. Others wait their turn.

## Commands (still available)

Everything above also works as an explicit command, for when you want exact control:

```
/task <agent> [--session <session_id>] [--dir <working_dir>] <command>

/task shell ls -la
/task shell --dir /home/devahmad/Desktop/preserve pytest tests/
/task claude --session project-alpha --dir /home/devahmad/projects/project-alpha write a python script
/task opencode --session preserve-session-1 --dir /home/devahmad/Desktop/preserve check if refactor is done
/task python:my_tasks.hello
/status             # what is running, queued and recently finished
/sessions           # list sessions (with buttons)
/sessions <agent> [keyword]   # filter sessions by agent, optionally by keyword
/sessions <session_id>        # one session
/processes          # agent programs running on this machine
/register <session_id> [agent]   # register an existing session
/projects           # known project folders
/stop [id]          # stop or cancel a task (asks to confirm)
/check [agent]      # probe agent capabilities
/done 3             # mark task #3 complete
/agents             # list available agents
```

If you omit the agent in `/task`, it defaults to `shell`.

### Python tasks

Create a file `my_tasks.py`:

```python
def hello():
    return "Hello from Python task!"

def process_data(filename):
    with open(filename) as f:
        return f.read().upper()
```

Then queue:

```
/task python:my_tasks.hello
/task python:my_tasks.process_data
/task python:./my_tasks.py:process_data
```

The worker imports the module, calls the function, and returns its output as the task response.

---

## Agent Capability Checks

Agents need the right environment to perform the actions you assign them. Before assigning complex tasks, verify what each agent can do:

```
/check                    # check shell agent (default)
/check opencode           # check OpenCode specifically
/check claude             # check Claude Code specifically
/check codex              # check Codex specifically
```

The check probes:
- **File write** — can the agent create and delete files?
- **Package managers** — are `pnpm`, `npm`, `yarn` available?
- **Git** — is `git` installed and what version?
- **Agent binary** — is the agent CLI on PATH?
- **Network** — can DNS resolve external registries?

If a check fails, the agent won't be able to perform tasks requiring that capability. Install missing tools or adjust permissions before assigning those tasks.

### What agents are allowed to do

Tasks run unattended, so there is nobody to answer a permission prompt — anything an agent would normally ask about is refused. To let agents actually do the work, the orchestrator starts each CLI with these defaults:

| Agent | Started as | What that allows |
|-------|-----------|------------------|
| `claude` | `claude -p --permission-mode acceptEdits --allowedTools … --disallowedTools …` | Edit and create files, run any shell command (`pnpm`, `npx`, `git`, tests), fetch web pages. **Denied:** reading or editing `.env`, `.env.local`, `.env.*.local`, `.env.production`; reading `~/.ssh`, `~/.aws`, `~/.gnupg`; `sudo` |
| `codex` | `codex exec --sandbox workspace-write --skip-git-repo-check -c sandbox_workspace_write.network_access=true` | Write inside the task's working directory only, run commands, use the network. Writes outside the working directory are blocked by Codex's sandbox |
| `opencode` | `opencode run --auto` | Everything not explicitly denied in your OpenCode config (`~/.config/opencode/opencode.jsonc` → `permission`) |

The exact command for each agent is shown on the dashboard's **Agents** page.

To change what an agent may do, set the matching variable in `.env`; it **replaces** the default arguments:

```
CLAUDE_ARGS=-p --permission-mode acceptEdits --allowedTools "Read,Grep,Glob"
CODEX_ARGS=exec --sandbox read-only --skip-git-repo-check
OPENCODE_ARGS=
```

Limits worth knowing:

- Claude's secret protection covers its file tools. A shell command such as `cat .env` is not blocked by it — don't point agents at directories whose secrets you can't afford to expose, and add your own `--disallowedTools` rules for anything else sensitive.
- Codex and OpenCode have no built-in secrets deny-list here; restrict them through their own config if you need one.
- Agents are stopped after `CLAUDE_TIMEOUT` / `CODEX_TIMEOUT` / `OPENCODE_TIMEOUT` seconds (default 3600). A stopped task reports "Timed out" as its result.

### Working directory validation

The orchestrator validates the `--dir` path before dispatching. If the directory doesn't exist, isn't accessible, or isn't writable, the task fails immediately with a clear error instead of the agent struggling in the wrong place.

### Environment variables

Pass secrets and configuration to agents via `--env`:

```
/task claude --env NODE_ENV=production,API_KEY=sk-...,DEBUG=1 --dir /home/devahmad/Desktop/preserve check the build
```

Format: `KEY=val,KEY2=val2` (comma-separated). These are merged into the agent's process environment alongside your existing shell environment.

---

## Session-based task tracking (OpenCode)

If you use OpenCode with long-running sessions (e.g. a project under `Desktop/preserve`), you can group tasks by **session_id** and check whether a session is busy before assigning new work.

### How it works

1. Start OpenCode in your project directory:
   ```bash
   cd Desktop/preserve
   opencode
   ```

2. From your phone (Telegram), assign a task to that session:
   ```
   /task opencode --session preserve-session-1 --dir /home/devahmad/Desktop/preserve check if the refactor is complete
   ```
   - `opencode` = the agent
   - `--session preserve-session-1` = the session_id (optional, works for all agents)
   - `--dir /home/devahmad/Desktop/preserve` = the working directory where the command runs
   - `check if the refactor is complete` = the prompt sent to OpenCode

   **For a new project (e.g. zerp) where you haven't started anything yet:**
   ```
   /task claude --session zerp --dir /home/devahmad/Desktop/zerp write a python script that scrapes example.com
   ```
   The orchestrator launches `claude` inside `/home/devahmad/Desktop/zerp` automatically.

3. Check the session status:
   ```
   /sessions preserve-session-1
   ```

   **Don't know the session ID?** List all sessions:
   ```
   /sessions
   ```

   **Filter by agent:**
   ```
   /sessions opencode
   /sessions claude
   /sessions codex
   ```

   **Filter by agent + keyword in session name:**
   ```
   /sessions opencode preserve
   /sessions claude zerp
   ```

   **Detail view for a specific session:**
   ```
   /sessions preserve-session-1
   ```

   This shows every session with its latest status and whether it's busy.

   Example response:
   ```
   📋 Session: preserve-session-1
   🔄 Busy: Yes

   🔄 #5 [opencode] [running] check if the refactor is complete
   ✅ #3 [opencode] [completed] summarize current state → Refactor 80% done
   ⏳ #1 [opencode] [pending] run tests
   ```

4. If the session is **not busy**, assign the next task:
   ```
   /task opencode preserve-session-1 implement the new feature X
   ```

### Dashboard

In the web dashboard, open **Context** in the New task dialog and enter a session id (existing sessions are suggested). The **Sessions** page shows every session, whether it is busy, and its full task timeline — with a button to queue the next task straight into it.

---

## Discovering and registering existing sessions

If you started an agent session directly in the terminal (e.g. `cd Desktop/preserve && opencode`), the orchestrator doesn't know about it yet. You can discover and register it:

### 1. List running agent processes

From Telegram:
```
/processes
```

This scans the system for running `opencode`, `claude`, and `codex` processes and shows them with their PIDs and command lines.

Example output:
```
🖥️ Running agent processes:

• opencode: 12345 opencode
• claude: 12346 claude
```

### 2. Register an existing session

Once you know the session name (e.g. `preserve-session-1`), register it:

```
/register preserve-session-1 opencode
```

This creates a placeholder task so the session appears in `/sessions` and you can track it alongside your orchestrator-queued tasks.

### 3. Check the session

```
/sessions preserve-session-1
```

Now you can assign new tasks to it:
```
/task opencode --session preserve-session-1 implement feature X
```

---

## Web dashboard

Open `http://<ip>:5000` and sign in with the configured `DASHBOARD_USERNAME` and password. It works on desktop and phone, in dark or light theme, and refreshes itself — every 2.5s while something is queued or running, every 8s when idle.

| Page | What it's for |
|------|---------------|
| **Overview** (`/`) | What's running and queued right now, a quick-launch bar, the latest results, and which sessions are busy |
| **Tasks** (`/tasks`) | Every task, grouped by day. Filter by state or agent and search commands, sessions and directories. Filters live in the URL, so they can be bookmarked |
| **Task** (`/task/<id>`) | The prompt, the full result or error, timing, and the chain of follow-ups it belongs to |
| **Sessions** (`/sessions`) | Each session with whether it is busy, plus a per-session timeline (`/sessions/<id>`) |
| **Agents** (`/agents`) | The agents registered on this machine, how each is invoked, its timeout and usage |

### Queueing a task

Press **New task** (or `C`) anywhere. Enter a command or prompt, pick an agent, and optionally open **Context** to set a session, a working directory and environment variables. `Ctrl`+`Enter` queues it. On the Overview you can also type straight into the quick-launch bar.

`/?new=1&agent=claude&session=my-project` opens the composer prefilled — handy as a phone home-screen bookmark.

### Attaching images

In the composer, **Attach images** lets you pick files; you can also paste an image into the prompt box or drop files onto the dialog. Up to 10 images per task, 10 MB each, PNG / JPEG / GIF / WebP. They show on the task's page, and **Run again** carries them over.

In Telegram, send a photo (or several as an album, or images as files) with your request as the caption — a plain sentence or `/task claude …`. Images sent without a caption are held for 15 minutes and go with the next task you ask for.

How the agent receives them:

| Agent | How |
|-------|-----|
| `codex` | As real attachments (`--image <file>`) |
| `opencode` | As real attachments (`--file <file>`) |
| `claude` | The file paths are added to the prompt and Claude opens them with its Read tool |
| `shell`, `python` | Not supported — these run their text literally, so the attach control is hidden and the API refuses |

Every agent prompt also gets a short note listing the saved file paths. Images are stored in `attachments/` (override with `ATTACHMENTS_DIR`), are served only behind the dashboard password, and are deleted from disk when their task or session is deleted. An upload that is never queued is removed after 24 hours.

### Task actions

| Action | What it does |
|--------|--------------|
| **Follow up** | Queues a new task linked to this one (`parent_task_id`), starting from the same agent, session and directory |
| **Run again** | Opens the composer with the same command, agent, session, directory, environment and images |
| **Mark done** | Marks a task completed by hand, replacing its recorded output |
| **Cancel** | Removes a queued task from the queue, or terminates the agent process of a running one. Changes already made on disk stay |
| **Delete** (task) | On a task's page, or the trash icon on any task row. Removes that one task and its images; its session and the session's other tasks stay. Refused while it is running. Follow-ups are kept and re-attached to the deleted task's parent |
| **Delete session** | On a session's page or the Sessions list. Permanently deletes every task in the session (prompts and results). Refused while a task in it is running; queued tasks are removed and never run. Files agents changed on disk are untouched |

### Follow-up chains

Follow-ups build a chain you can trace from any task's detail page:

```
#5: check uncommitted files in zerp
  └── #8: fix the bugs found      (follow-up of #5)
        └── #12: test the fixes   (follow-up of #8)
```

### Things to know

- **Results are not streamed.** A task's output appears when the agent finishes.
- **A task fails when its agent exits with an error.** A non-zero exit code or a timeout is recorded as failed, with the error output attached.
- **A task whose agent process disappears** (worker stopped, machine restarted) is marked failed as "Interrupted" by the next idle worker or the Telegram bot, about a minute after its worker stops vouching for it.
- **Stopping a task kills the agent and everything it started** in the same process group. A program that deliberately detaches itself into its own session (a daemon) can outlive it.
- Keyboard: `C` new task, `/` focus search, `Esc` close a dialog.

---

## Development checks

```bash
make test          # the test suite (needs only what `make install` gives you)
make install-dev   # once: adds ruff and mypy to the venv
make check         # lint + type check + tests — run before committing
```

`make lint` runs [ruff](https://docs.astral.sh/ruff/) with correctness and security rules (not style), and `make typecheck` runs [mypy](https://mypy-lang.org/). Both are configured in `pyproject.toml`. They are development tools only: running the orchestrator never needs them.

---

## Running as a background service (systemd, Linux)

If you want the worker and bot to run continuously:

Create `/etc/systemd/system/agent-orchestrator-worker.service`:

```ini
[Unit]
Description=Agent Orchestrator Worker
After=network.target

[Service]
Type=simple
User=your-username
WorkingDirectory=/home/your-username/agent-orchestrator
Environment=PATH=/home/your-username/agent-orchestrator/.venv/bin
ExecStart=/home/your-username/agent-orchestrator/.venv/bin/python worker.py
Restart=always

[Install]
WantedBy=multi-user.target
```

Create `/etc/systemd/system/agent-orchestrator-bot.service`:

```ini
[Unit]
Description=Agent Orchestrator Telegram Bot
After=network.target

[Service]
Type=simple
User=your-username
WorkingDirectory=/home/your-username/agent-orchestrator
Environment=PATH=/home/your-username/agent-orchestrator/.venv/bin
ExecStart=/home/your-username/agent-orchestrator/.venv/bin/python bot.py
Restart=always

[Install]
WantedBy=multi-user.target
```

Then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now agent-orchestrator-worker
sudo systemctl enable --now agent-orchestrator-bot
```

---

## Security checklist

- [ ] `.env` contains a strong password hash in `DASHBOARD_PASSWORD_HASH` and a persistent random `FLASK_SECRET_KEY`
- [ ] `.env` is **not** committed to git (add it to `.gitignore`)
- [ ] Tailscale is used for remote access (no open ports on your router)
- [ ] `worker.py` is **not** run as root
- [ ] Only install CLIs you actually need
- [ ] Review tasks before sending them to `claude`/`codex`/`opencode` — they can run arbitrary code on your machine
- [ ] Agents edit files and run commands without asking (see *What agents are allowed to do*) — anyone who can reach the dashboard or message the bot can use that

### `.gitignore`

```
.env
.venv/
__pycache__/
*.pyc
orchestrator.db
attachments/
```

---

## Troubleshooting

| Problem | Fix |
|---------|-----|
| Bot doesn't respond | Make sure you sent `/start` to **your bot** (not BotFather) |
| Dashboard asks for password | Sign in with `DASHBOARD_USERNAME` and the password used to create `DASHBOARD_PASSWORD_HASH` |
| Task fails with "command not found" | Install the CLI for that agent (see Step 3) |
| "Worker offline" in dashboard | The dashboard runs its own background worker; if it shows offline, restart `./run_dashboard.sh` |
| Can't reach dashboard from phone | Use Tailscale IP (`tailscale ip -4`), not `localhost` |
| Old failed tasks in database | Delete `orchestrator.db` and restart to reset |

## File layout

```
agent-orchestrator/
├── agents.py       # Agent adapter registry (shell, python, claude, codex, opencode)
├── attachments.py  # Images attached to tasks: validation, storage, the note agents get
├── app.py          # Background worker loop for dashboard
├── bot.py          # Telegram transport: access control, duplicate protection, sending
├── conversation.py # Conversation engine: context, clarification, routing to actions
├── intents.py      # Message → validated intent (claude CLI, with a rules fallback)
├── bot_views.py    # Telegram message text
├── task_watcher.py # Turns real task state changes into Telegram updates
├── chat_store.py   # Chat context, button payloads, projects
├── service.py      # Runs, stops and judges tasks (shared by workers, dashboard, bot)
├── scripts/telegram_preflight.py  # Read-only readiness check (`make verify-bot`)
├── docs/TELEGRAM_VERIFICATION.md  # What to check in Telegram after a restart
├── dashboard.py    # Flask web dashboard: page routes, JSON API, auth
├── templates/      # Page shells (base layout, composer dialog, icons)
├── static/css/     # tokens.css (design tokens), app.css (components), views.css (pages)
├── static/js/      # lib, shell (polling), composer, components, pages/*
├── tests/          # Dashboard tests (run with `make test`)
├── db.py           # SQLite task queue (orchestrator.db)
├── worker.py       # Task runner + dispatcher (polls queue, runs agents)
├── run_bot.sh
├── run_worker.sh
├── run_dashboard.sh
├── .env.example
├── .env            # YOUR secrets — never share
├── requirements.txt
├── README.md
├── attachments/    # Images attached to tasks (created automatically, git-ignored)
└── orchestrator.db # SQLite database (created automatically)
```

---

## Support

This is a self-hosted tool. You run it on your own machine. If you encounter issues:

1. Check the terminal output of `worker.py` and `bot.py` for errors
2. Verify the CLI binaries are installed (`which claude`, `which codex`, etc.)
3. Make sure `.env` has the correct `TELEGRAM_BOT_TOKEN`, `DASHBOARD_USERNAME`, and `DASHBOARD_PASSWORD_HASH`

## Reliability, scheduling & new capabilities

Beyond the core task queue, the Orchestrator now includes:

### Automatic retries with exponential backoff
A task that fails for an infrastructure reason (the agent process vanishes, or a worker-internal error) is automatically retried with an exponentially growing delay, up to a configurable maximum (`default_max_retries`, default 3). A genuine task failure (a non-zero agent exit code, including a timeout) is not retried automatically — retry it manually from the dashboard or Telegram once you've fixed the problem. Retry counts and backoff delays are stored in SQLite and survive worker restarts.

### Task priorities
Tasks can be `low`, `normal` (the default) or `high`. Higher-priority tasks are selected first, FIFO within the same priority. Priority never bypasses a session or working-directory lock, so a high-priority task still waits its turn for its project.

### Task templates
Save frequently used tasks (command, agent, directory, environment, priority) as templates and run them again with optional overrides. Stored environment values are masked in listings so secrets are never echoed back.

### Bulk operations
From the Tasks page you can select multiple tasks and cancel, retry, mark done or delete them in one go. Destructive actions require confirmation, running tasks are stopped before deletion, and each operation is processed independently so partial failures are reported per task.

### Cron scheduler
Persistent schedules (name, cron expression, command, agent, directory, timezone, enabled flag) run tasks automatically. Each schedule computes its next run, and only one worker dispatches a given schedule at a time, so scheduled work is never enqueued twice. Schedules can be enabled, disabled, edited, deleted or run on demand from the dashboard or Telegram.

### Task dependencies & conditional execution
A task can depend on another and run only when its parent succeeds, only when it fails, or once it reaches any final state. Circular dependencies and self-dependencies are rejected, and a deleted parent never blocks a dependent forever.

### Observability
`GET /api/health` reports whether the dashboard is reachable and whether a worker is actually operational (separate concerns), plus queue depth, running/failed task counts and scheduler status. `GET /api/metrics` exposes task counts by state and agent, retry totals, average execution and queue wait times, and worker/scheduler info. Every important operation is written to a persistent audit log (`GET /api/audit`).

Structured logging (JSON available via `ORCHESTRATOR_LOG_FORMAT=json`) replaces the old `print()` calls and includes task id, agent, worker id and duration in lifecycle logs.

### Duplicate-worker protection
The dashboard and the standalone worker now compete for a single database-backed queue lease with a short TTL, so only one process claims tasks and dispatches schedules at a time. Heartbeats are per-worker, and stale workers are detected and recovered.

---

## File layout

```
agent-orchestrator/
├── agents.py       # Agent adapter registry (shell, python, claude, codex, opencode)
├── attachments.py  # Images attached to tasks
├── app.py          # Background worker loop for dashboard (leases the queue)
├── audit trail     # Persistent audit log (GET /api/audit)
├── bot.py          # Telegram transport (+ /templates, /schedules commands)
├── conversation.py # Conversation engine (templates, schedules, retry failed)
├── intents.py      # Message → validated intent (adds templates/schedules/retry)
├── db.py           # SQLite queue + workers, leases, templates, schedules, audit
├── dashboard.py    # Flask web dashboard (+ /api/health, /api/metrics)
├── intents.py      # Message → validated intent (adds templates/schedules/retry)
├── logging_config.py  # Structured logging (text or JSON)
├── service.py      # Runs, stops, retries and dispatches tasks
├── worker.py       # Standalone worker (leases the queue, dispatches schedules)
├── templates/      # Page shells incl. templates.html, schedules.html, audit.html
├── static/js/pages/templates.js, schedules.js, audit.js, tasks.js (bulk bar)
├── tests/          # incl. tests/test_reliability.py
├── ...
