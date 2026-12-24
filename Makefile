# Every gate CI runs, runnable locally. `make` runs the fast ones; `make integration` needs Docker.

UV := uv run --locked

# The servers the integration tests run against, one per supported major version, each with the
# database its release comes with: SERVER=immich-4 (default), immich-3, noodle-6 or noodle-5.
SERVER ?= immich-4
IMAGE_immich-3 := ghcr.io/immich-app/immich-server:v3.4.3
IMAGE_immich-4 := ghcr.io/immich-app/immich-server:v4.0.1
IMAGE_noodle-5 := ghcr.io/open-noodle/gallery-server:v5.12.0
IMAGE_noodle-6 := ghcr.io/open-noodle/gallery-server:v6.0.0
POSTGRES_14 := ghcr.io/immich-app/postgres:14-vectorchord0.4.3-pgvectors0.2.0@sha256:bcf63357191b76a916ae5eb93464d65c07511da41e3bf7a8416db519b40b1c23
POSTGRES_19 := ghcr.io/immich-app/postgres:19-vectorchord1.5.0@sha256:a1c18549fff597b92a7b7dbe25aac3f0a284195b2ca49d89a5fb15a1a226e0c3
DATABASE_immich-3 := $(POSTGRES_14)
DATABASE_immich-4 := $(POSTGRES_19)
DATABASE_noodle-5 := $(POSTGRES_14)
DATABASE_noodle-6 := $(POSTGRES_19)
PORT_immich-3 := 22831
PORT_noodle-5 := 22832
PORT_immich-4 := 22833
PORT_noodle-6 := 22834
IMAGE = $(or $(IMAGE_$(SERVER)),$(error SERVER must be immich-3, immich-4, noodle-5 or noodle-6))
COMPOSE = SERVER_IMAGE=$(IMAGE) SERVER_PORT=$(PORT_$(SERVER)) DATABASE_IMAGE=$(DATABASE_$(SERVER)) \
	docker compose --file tests/integration/compose.yaml --project-name immich-icloud-sync-$(SERVER)

.PHONY: all lint types test integration images server server-logs server-down
all: lint types test

lint:
	$(UV) ruff check
	$(UV) ruff format --check

types:
	$(UV) mypy

test:
	$(UV) coverage run -m pytest
	$(UV) coverage report
	$(UV) coverage report --include='*/immich_icloud_sync/rules/*' --fail-under=100

# The server is left running for the next run; `make server-down` removes it.
integration: server
	IMMICH_TEST_URL=http://127.0.0.1:$(PORT_$(SERVER)) $(UV) pytest -m integration

images:
	$(COMPOSE) pull --quiet

server:
	$(COMPOSE) up --detach --wait --wait-timeout 300

server-logs:
	$(COMPOSE) logs server

server-down:
	$(COMPOSE) down --volumes
