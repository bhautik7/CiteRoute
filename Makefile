COMPOSE := docker compose -f infra/docker-compose.yml
API_IMAGE := docairag-api-dev
API_RUN := docker run --rm -v $(CURDIR)/apps/api:/app -w /app $(API_IMAGE)

.PHONY: up down api-image test lint

up:
	$(COMPOSE) up -d

down:
	$(COMPOSE) down

api-image:
	docker build -q -t $(API_IMAGE) -f apps/api/Dockerfile.dev apps/api

test: api-image
	$(API_RUN) pytest

lint: api-image
	$(API_RUN) sh -c "ruff check . && ruff format --check . && mypy app"
