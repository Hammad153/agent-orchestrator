.PHONY: help install install-dev setup run run-worker run-bot run-dashboard stop status clean compile lint typecheck test check dev verify-bot generate-password

# Default target
help: ## Show this help message
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-22s\033[0m %s\n", $$1, $$2}'

# ------------------------------------------------------------
# Setup
# ------------------------------------------------------------
install: ## Create venv and install Python dependencies
	python3 -m venv .venv
	.venv/bin/pip install -r requirements.txt

install-dev: ## Add the lint and type-check tools to the venv (not needed to run the app)
	.venv/bin/pip install -r requirements-dev.txt

setup: install ## First-time setup: copy .env.example to .env if missing
	@if [ ! -f .env ]; then \
		cp .env.example .env; \
		echo ""; \
		echo "Created .env. Edit it now with your TELEGRAM_BOT_TOKEN, DASHBOARD_USERNAME, and DASHBOARD_PASSWORD_HASH."; \
		echo "Run 'make generate-password' to create a password hash."; \
		echo ""; \
	else \
		echo ".env already exists."; \
	fi

generate-password: ## Generate a scrypt password hash for DASHBOARD_PASSWORD_HASH (prompts for password)
	@if [ ! -x .venv/bin/python ]; then \
		echo "Error: venv not found. Run 'make install' first."; \
		exit 1; \
	fi
	@.venv/bin/python -c 'from werkzeug.security import generate_password_hash; import getpass; print(generate_password_hash(getpass.getpass("Dashboard password: "), method="scrypt"))'

# ------------------------------------------------------------
# Run
# ------------------------------------------------------------
run: ## Start all services (worker, bot, dashboard) in parallel
	@if [ ! -f .env ]; then \
		echo "Error: .env not found. Run 'make setup' first."; \
		exit 1; \
	fi
	@echo "Starting Agent Orchestrator (worker + bot + dashboard)..."
	./run_worker.sh & \
	./run_bot.sh & \
	./run_dashboard.sh & \
	wait

dev: run ## Alias for run

run-worker: ## Start only the task worker (runs tasks from the queue)
	./run_worker.sh

run-bot: ## Start only the Telegram bot (receives /task commands)
	./run_bot.sh

run-dashboard: ## Start only the web dashboard (http://<ip>:5000)
	./run_dashboard.sh

# ------------------------------------------------------------
# Manage
# ------------------------------------------------------------
stop: ## Stop all running orchestrator processes
	-pkill -f worker.py 2>/dev/null || true
	-pkill -f bot.py 2>/dev/null || true
	-pkill -f dashboard.py 2>/dev/null || true
	@echo "Stopped all orchestrator processes."

status: ## Show whether worker, bot, and dashboard are running
	@pgrep -f worker.py > /dev/null 2>&1 && echo "worker: running" || echo "worker: stopped"
	@pgrep -f bot.py > /dev/null 2>&1 && echo "bot: running" || echo "bot: stopped"
	@pgrep -f dashboard.py > /dev/null 2>&1 && echo "dashboard: running" || echo "dashboard: stopped"

# ------------------------------------------------------------
# Maintenance
# ------------------------------------------------------------
clean: ## Remove venv, cache, and database
	rm -rf __pycache__ .venv orchestrator.db
	@echo "Cleaned up."

compile: ## Check that all Python files compile (needs nothing installed)
	python3 -m py_compile db.py worker.py bot.py app.py dashboard.py agents.py attachments.py service.py conversation.py intents.py chat_store.py task_watcher.py bot_views.py scripts/telegram_preflight.py
	@echo "All Python files compile OK."

lint: compile ## Lint with ruff (needs: make install-dev)
	@test -x .venv/bin/ruff || { echo "ruff is not installed. Run: make install-dev"; exit 1; }
	.venv/bin/ruff check .

typecheck: ## Static type check with mypy (needs: make install-dev)
	@test -x .venv/bin/mypy || { echo "mypy is not installed. Run: make install-dev"; exit 1; }
	.venv/bin/mypy

test: compile ## Run the test suite (isolated DB, worker disabled)
	.venv/bin/python -m unittest discover -s tests -v

check: lint typecheck test ## Everything before a commit: lint, type check, tests

verify-bot: ## Check the Telegram bot is ready to restart (read-only: never polls or sends)
	@set -a; . ./.env; set +a; .venv/bin/python scripts/telegram_preflight.py
