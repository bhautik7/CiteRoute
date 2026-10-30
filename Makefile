COMPOSE := docker compose -f infra/docker-compose.yml
API_IMAGE := docairag-api-dev
# docs/demo-corpus is mounted read-only so the seed tests ingest the real demo corpus.
API_RUN := docker run --rm -v $(CURDIR)/apps/api:/app -w /app \
	-v $(CURDIR)/docs/demo-corpus:/demo-corpus:ro -e DEMO_CORPUS_DIR=/demo-corpus $(API_IMAGE)

.PHONY: up down api-image test lint seed-demo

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

# Ingest docs/demo-corpus into the read-only `demo` workspace (idempotent). Runs on the
# host against the services configured in .env (Postgres with migrations applied, Qdrant,
# storage, GEMINI_API_KEY); needs the API's Python deps (`pip install -e "apps/api[dev]"`).
seed-demo:
	set -a; [ ! -f .env ] || . ./.env; set +a; \
	cd apps/api && python -m scripts.seed_demo --corpus $(CURDIR)/docs/demo-corpus
