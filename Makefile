# Bot Harness — convenience commands.
#
#   make help        list targets
#   make up          build + start dashboard and daemon
#   make up-no-deps  build + start dashboard and daemon, without starting dependencies
#   make run         one-off agent run (dry-run unless LIVE=1)
#   make test        pytest + ruff on the host venv
#
# The daemon service runs autonomous behaviors + the scheduled queue.
# Use `make run` / `make dry-run` for one-off agent work.

SHELL := /bin/sh

COMPOSE := docker compose
IMAGE := bot-harness:arm64

# Agent run parameters (override on the command line, e.g. make run PLATFORM=reddit GOAL="Browse r/technology")
PLATFORM ?= reddit
ACCOUNT ?= default
GOAL ?= Browse and summarize the top posts
URL ?=
MAX_STEPS ?= 15
LIVE ?= 0

# Queue / behavior parameters
KIND ?= post
TEXT ?=
BRIEF ?=
TARGET ?=
IN_MINUTES ?= 0
NAME ?=
PROMPT ?=
INTERVAL ?= 240
ENABLED ?=
STATUS ?=

.PHONY: help env build up up-no-deps down teardown rebuild restart logs ps status kill pause resume \
        dry-run run shell test lint check clean image-info daemon daemon-logs \
        queue-add queue-list behavior-add behavior-list login

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-12s\033[0m %s\n", $$1, $$2}'

env: ## Create .env from .env.example if it does not exist
	@if [ ! -f .env ]; then cp .env.example .env && echo ".env created — edit AI_BASE_URL and DASHBOARD_TOKEN"; else echo ".env already exists"; fi

build: env ## Build the linux/arm64 image (Pi 5 target; platform pinned in Dockerfile/compose)
	$(COMPOSE) build

up: env ## Start the dashboard and daemon services in the background
	$(COMPOSE) up -d --build dashboard daemon
	@echo "Dashboard: http://127.0.0.1:8080"

up-no-deps: env ## Build + start dashboard and daemon without starting dependencies
	$(COMPOSE) up -d --build --no-deps dashboard daemon
	@echo "Dashboard: http://127.0.0.1:8080"

down: ## Stop and remove service containers and networks (keeps ./data)
	$(COMPOSE) down

teardown: ## Stop and remove all project containers, including orphans (keeps ./data)
	$(COMPOSE) down --remove-orphans

restart: ## Restart the dashboard and daemon services
	$(COMPOSE) restart dashboard daemon

rebuild: ## Rebuild the dashboard and daemon services
	$(COMPOSE) up -d --force-recreate dashboard daemon

daemon: env ## Run the daemon in the foreground (behaviors + queue)
	$(COMPOSE) run --rm harness bot-harness daemon

daemon-logs: ## Follow daemon logs
	$(COMPOSE) logs -f daemon

queue-add: env ## Add a queue item: make queue-add PLATFORM=reddit KIND=post TEXT="..." IN_MINUTES=60
	$(COMPOSE) run --rm harness bot-harness queue add \
		--platform $(PLATFORM) --account $(ACCOUNT) --kind $(KIND) \
		$(if $(TEXT),--text "$(TEXT)") $(if $(BRIEF),--brief "$(BRIEF)") \
		$(if $(TARGET),--target $(TARGET)) --in-minutes $(IN_MINUTES)

queue-list: ## List queue items (STATUS=pending to filter)
	$(COMPOSE) run --rm harness bot-harness queue list $(if $(STATUS),--status $(STATUS))

behavior-add: env ## Add a behavior: make behavior-add NAME=gardening PLATFORM=reddit PROMPT="..." INTERVAL=240
	$(COMPOSE) run --rm harness bot-harness behavior add \
		--name $(NAME) --platform $(PLATFORM) --account $(ACCOUNT) \
		--prompt "$(PROMPT)" --interval $(INTERVAL) $(if $(ENABLED),--enabled)

behavior-list: ## List behaviors
	$(COMPOSE) run --rm harness bot-harness behavior list

logs: ## Follow logs for all services
	$(COMPOSE) logs -f

ps: ## Show service status
	$(COMPOSE) ps

status: ## Show kill-switch state and recent audit entries (host)
	uv run bot-harness status

kill: ## Engage the kill switch (stops the agent loop immediately)
	uv run bot-harness kill

pause: ## Pause the scheduler via flag file
	touch data/PAUSED && echo "scheduler paused"

resume: ## Resume the scheduler
	rm -f data/PAUSED && echo "scheduler resumed"

dry-run: env ## One-off dry-run agent session (plans and logs, never acts)
	$(COMPOSE) run --rm harness bot-harness dry-run \
		--platform $(PLATFORM) --account $(ACCOUNT) --goal "$(GOAL)" \
		$(if $(URL),--url $(URL)) --max-steps $(MAX_STEPS)

run: env ## One-off agent session; set LIVE=1 to act (default is dry-run)
	@echo "$(if $(filter 1,$(LIVE)),LIVE mode — the agent will act on $(PLATFORM),Dry-run mode (set LIVE=1 to act))"
	$(COMPOSE) run --rm harness bot-harness $(if $(filter 1,$(LIVE)),run --live,dry-run) \
		--platform $(PLATFORM) --account $(ACCOUNT) --goal "$(GOAL)" \
		$(if $(URL),--url $(URL)) --max-steps $(MAX_STEPS)

shell: ## Open a shell in a one-off harness container
	$(COMPOSE) run --rm harness sh

login: env ## Open a temporary manual-login viewer: make login ACCOUNT=gobblesprang
	$(COMPOSE) build harness
	$(COMPOSE) build login
	$(COMPOSE) run --rm --service-ports login bot-harness login \
		--platform $(PLATFORM) --account "$(ACCOUNT)"

test: ## Run the test suite on the host venv
	uv run pytest -q

lint: ## Lint with ruff
	uv run ruff check src tests

check: test lint ## Run tests and lint

migrate: env ## Stop writers, back up SQLite, and apply account/job migrations
	$(COMPOSE) stop dashboard daemon
	$(COMPOSE) run --rm --no-deps harness bot-harness migrate

worker: daemon ## Run the durable worker (daemon is a compatibility alias)

clean: ## Stop services and remove the built image (keeps ./data)
	$(COMPOSE) down --rmi local || true

image-info: ## Show image architecture and size
	docker image inspect $(IMAGE) --format 'arch={{.Architecture}} size={{.Size}}' 2>/dev/null \
		|| echo "image not built yet — run: make build"
