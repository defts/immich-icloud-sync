# Every gate CI runs, runnable locally. `make` runs the fast ones; `make integration` needs Docker.

UV := uv run --locked

# The servers the integration tests run against: SERVER=immich (default) or SERVER=noodle.
SERVER ?= immich
IMAGE_immich := ghcr.io/immich-app/immich-server:v3.4.2
IMAGE_noodle := ghcr.io/open-noodle/gallery-server:v5.11.1
PORT_immich := 22831
PORT_noodle := 22832
IMAGE = $(or $(IMAGE_$(SERVER)),$(error SERVER must be immich or noodle))
COMPOSE = SERVER_IMAGE=$(IMAGE) SERVER_PORT=$(PORT_$(SERVER)) \
	docker compose --file tests/integration/compose.yaml --project-name immich-icloud-sync-$(SERVER)

.PHONY: all lint types test integration server server-logs server-down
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

server:
	$(COMPOSE) up --detach --wait --wait-timeout 300

server-logs:
	$(COMPOSE) logs server

server-down:
	$(COMPOSE) down --volumes
