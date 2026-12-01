# Needs GNU Make 4.x, uv and bash. On Windows run from Git Bash.
SHELL := bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := test
.PHONY: up down test test-integration lint tf-check golden-score note-preview note-send deploy backup restore

test:
	uv run --locked pytest -m "not integration" --cov --cov-report=term-missing --cov-fail-under=0

test-integration:
	uv run --locked pytest --cov --cov-report=term-missing

lint:
	uv run --locked ruff check .
	uv run --locked ruff format --check .
	uv run --locked mypy

golden-score:
	uv run --locked python -m refinery_watch.extract.golden $(ARGS)

# Writes note.txt and note.html with no model call, no send and no row. OUT must be outside the repo.
note-preview:
	[ -n "$(OUT)" ] || { echo "note-preview: give OUT=DIR, outside the repository" >&2; exit 2; }
	uv run --locked python -m refinery_watch.note preview --out "$(OUT)"

# Sends a real email to NOTE_RECIPIENTS. Operator only.
note-send:
	uv run --locked python -m refinery_watch.note send $(ARGS)

tf-check:
	terraform -chdir=infra/terraform fmt -check -recursive -diff
	terraform -chdir=infra/terraform init -backend=false -input=false -lockfile=readonly
	terraform -chdir=infra/terraform validate

COMPOSE_LOCAL := docker compose -p refinery-watch-local --env-file .env -f infra/compose/data/compose.yaml -f infra/compose/data/compose.local.yaml

up:
	[ -f .env ] || { echo "up: .env not found at the repo root. Copy .env.example to .env and fill it in." >&2; exit 1; }
	docker info >/dev/null 2>&1 || { echo "up: Docker is not running. Start Docker Desktop, then run make up again." >&2; exit 1; }
	$(COMPOSE_LOCAL) up -d --wait --wait-timeout 180

down:
	docker info >/dev/null 2>&1 || { echo "down: Docker is not running. Nothing to stop." >&2; exit 1; }
	$(COMPOSE_LOCAL) down

# Deploy runs on each Droplet, not from the laptop. See "Deploy" in docs/runbook.md.
deploy:
	echo "deploy: run on the Droplet: sudo bash /opt/refinery-watch/scripts/deploy.sh IMAGE@sha256:DIGEST" >&2
	exit 2

# Data Droplet only, from /opt/refinery-watch. The same run as the 03:30 cron line: lock, env
# file, Healthchecks ping and log in /var/log/refinery-watch/backup.log.
backup:
	bash infra/ops/job.sh --lock backup --hc BACKUP backup -- infra/ops/backup.sh

# Restores one downloaded backup and checks it against its manifest. Never drops or overwrites a
# database. It reads no .env: export PG_CONTAINER first, for example
# PG_CONTAINER=refinery-watch-local-postgres-1 on the laptop.
# ARGS="--target restore_<name> --identity <age key file> --file <dir>/<object>.dump.age"
restore:
	[ -n "$(ARGS)" ] || { echo "restore: give ARGS=..., see docs/runbook.md" >&2; exit 2; }
	bash infra/ops/restore.sh $(ARGS)
