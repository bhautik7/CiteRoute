COMPOSE := docker compose -f infra/docker-compose.yml
API_IMAGE := docairag-api-dev
# docs/demo-corpus is mounted read-only so the seed tests ingest the real demo corpus.
API_RUN := docker run --rm -v $(CURDIR)/apps/api:/app -w /app \
	-v $(CURDIR)/docs/demo-corpus:/demo-corpus:ro -e DEMO_CORPUS_DIR=/demo-corpus $(API_IMAGE)

.PHONY: up down up-obs down-obs validate-infra api-image test lint eval seed-demo prod-image \
	space-tree api-lock

up:
	$(COMPOSE) up -d

down:
	$(COMPOSE) --profile obs down

# Local observability stack (OTel Collector, Prometheus, Alertmanager, Tempo, Loki,
# Grafana; compose profile `obs`) next to the data services. Loads the repo-root .env so
# Prometheus gets METRICS_TOKEN; ports are configurable (GRAFANA_PORT etc., README).
OBS_SERVICES := otel-collector prometheus alertmanager tempo loki grafana
up-obs:
	set -a; [ ! -f .env ] || . ./.env; set +a; $(COMPOSE) --profile obs up -d

# Stops and removes only the observability containers (data services keep running).
down-obs:
	$(COMPOSE) --profile obs rm --stop --force $(OBS_SERVICES)

# Checks dashboards, alerts, runbooks and metric names (infra/validate.py, in the dev image
# for PyYAML), then promtool config/rules checks and rule unit tests via Docker.
# CI runs the same as the infra-validate job.
validate-infra: api-image
	docker run --rm -v $(CURDIR):/repo:ro -w /repo $(API_IMAGE) python infra/validate.py
	STATIC=0 PROMTOOL=docker infra/validate.sh

api-image:
	docker build -q -t $(API_IMAGE) -f apps/api/Dockerfile.dev apps/api

test: api-image
	$(API_RUN) pytest

lint: api-image
	$(API_RUN) sh -c "ruff check . && ruff format --check . && mypy app eval"

# Offline retrieval + routing eval over docs/demo-corpus and apps/api/eval/golden.jsonl
# (no keys, no network). Fails below the gate; see README "Evaluation".
EVAL_GATE := --min-hit-rate 0.9 --min-mrr 0.75
eval: api-image
	$(API_RUN) python -m eval.run_eval $(EVAL_GATE)

# Ingest docs/demo-corpus into the read-only `demo` workspace (idempotent). Runs on the
# host against the services configured in .env (Postgres with migrations applied, Qdrant,
# storage, GEMINI_API_KEY); needs the API's Python deps (`pip install -e "apps/api[dev]"`).
seed-demo:
	set -a; [ ! -f .env ] || . ./.env; set +a; \
	cd apps/api && python -m scripts.seed_demo --corpus $(CURDIR)/docs/demo-corpus

# Production image (apps/api/Dockerfile; API + Celery worker under supervisord, port 7860).
# Built from the repo root; docs/deploy.md covers running it and the Space deployment.
PROD_IMAGE := docairag-api
prod-image:
	docker build -t $(PROD_IMAGE) -f apps/api/Dockerfile .

# The Hugging Face Space repository contents (what the Deploy workflow pushes), in SPACE_DIR.
SPACE_DIR ?= build/hf-space
space-tree:
	rm -rf $(SPACE_DIR) && infra/hf-space/assemble.sh $(SPACE_DIR)

# Re-pin apps/api/requirements.lock (the production image's constraints) after changing
# runtime dependencies in apps/api/pyproject.toml.
api-lock:
	docker run --rm -v $(CURDIR)/apps/api:/src:ro python:3.12-slim-trixie sh -c '\
	  python -c "import tomllib; print(\"\\n\".join(tomllib.load(open(\"/src/pyproject.toml\", \"rb\"))[\"project\"][\"dependencies\"] + [\"supervisor\"]))" > /tmp/reqs.txt && \
	  pip install -q --root-user-action=ignore -r /tmp/reqs.txt >&2 && \
	  pip freeze --exclude pip --exclude setuptools --exclude wheel' > apps/api/requirements.lock.new
	{ sed -n '/^#/p' apps/api/requirements.lock; cat apps/api/requirements.lock.new; } > apps/api/requirements.lock.tmp
	mv apps/api/requirements.lock.tmp apps/api/requirements.lock && rm apps/api/requirements.lock.new
