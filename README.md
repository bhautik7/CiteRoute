# DocAIRAG

Document Q&A with retrieval-augmented generation: hybrid retrieval, reranking, cost-aware
model routing and cited, streamed answers, deployed on free tiers with production-style
operations (OpenTelemetry, Prometheus metrics, SLOs, alerts and runbooks).

**Live demo:** _coming soon (Vercel URL to be added after the first production deploy)_

## Architecture

```mermaid
flowchart LR
  browser([Browser]) --> web["Vercel<br/>Next.js web app"]
  browser -- "REST + SSE chat" --> api
  web --> api
  subgraph space["Hugging Face Space (Docker, supervisord)"]
    api["uvicorn<br/>FastAPI API"]
    worker["Celery<br/>ingestion worker"]
  end
  api --> neon[("Neon<br/>Postgres")]
  api --> qdrant[("Qdrant Cloud<br/>vectors")]
  api --> upstash[("Upstash<br/>Redis")]
  api --> r2[("Cloudflare R2<br/>documents")]
  api --> llm["Gemini / Groq / Cohere"]
  upstash -- tasks --> worker
  worker --> neon
  worker --> qdrant
  worker --> r2
  worker --> llm
  api -. "OTLP traces" .-> grafana["Grafana Cloud<br/>Tempo, Prometheus, alerts"]
  worker -. "OTLP traces" .-> grafana
  web -. "OTLP traces" .-> grafana
  grafana -. "scrapes /metrics" .-> api
```

The browser loads the Next.js app from Vercel and calls the API on the Space directly
(bearer token, CORS). The API and the Celery worker share one container; uploads are
queued through Upstash and ingested by the worker, whose metrics are merged into the
API's `/metrics`. Deployment, provisioning and every setting: [docs/deploy.md](docs/deploy.md).

## Results

Offline retrieval and routing eval over the demo corpus (39 labelled questions; details
and caveats in [Evaluation](#evaluation)):

| metric | value |
| --- | --- |
| hit-rate@1 / @3 / @6 | 0.769 / 0.974 / 1.000 |
| MRR@6 | 0.872 |
| strong-tier share | 33.3% (13 of 39) |
| est. cost saved vs all-strong | 61.6% |
| router vs labels | simple kept weak 26/26; complex sent strong 13/13 (in-sample) |

## Layout

- `apps/api` - FastAPI backend (Python 3.12); `Dockerfile` is the production image (API + worker under supervisord), `Dockerfile.dev` the test/lint image
- `apps/web` - Next.js frontend (TypeScript, Tailwind)
- `infra` - local docker compose (Qdrant, Redis, Postgres; observability stack behind the `obs` profile), Prometheus/Grafana/OTel configs, alert rules and dashboards, supervisord config and entrypoint, Hugging Face Space files (`hf-space/`)
- `docs` - deployment (`deploy.md`), SLOs (`slos.md`), runbooks (`runbooks/`), postmortem template and incidents

## Development

```sh
cp .env.example .env
make up      # start Qdrant (6333), Redis (6379), Postgres (5432)
make test    # pytest inside the apps/api dev container
make lint    # ruff + mypy inside the dev container
make down
```

### Web app (`apps/web`)

Requires Node.js 22+.

```sh
cd apps/web
cp .env.example .env.local   # NEXT_PUBLIC_API_URL (default http://localhost:8000)
npm ci
npm run dev                  # http://localhost:3000
npm run lint && npx tsc --noEmit && npm test && npm run build
```

The API must allow the web origin: set `CORS_ORIGINS` in `.env` (default `http://localhost:3000`).
Sign in with `OWNER_PASSWORD` or use "Try the demo". The token is kept in `sessionStorage`
(per tab, cleared when the tab closes). Next.js telemetry is disabled in the npm scripts.

The **Library** page (`/library`) lists the workspace's documents and polls their status while
any is pending or processing. The owner can upload files, add URLs and delete documents; demo
visitors see the library read-only (the API also answers 403 to their write requests).

The **Dashboard** page (`/dashboard`) charts the model router for the last 7, 30 or 90 UTC
days, from `GET /admin/routing-stats?days=N` (`N` 1..90; `app/routing_stats.py`): strong-tier
share of routed answers, estimated cost saved vs sending every answer's tokens to the strong
model (`GEMINI_STRONG_MODEL`, the same baseline as `make eval`), p95 answer latency, answers and
tokens, plus per-day strong/weak bars and a cost vs all-strong baseline line (inline SVG/CSS, no
chart library; each chart has a text summary and a data table). Stats are scoped to the
caller's workspace: the owner sees the owner workspace, demo visitors see the demo workspace
aggregated across visitors. Costs are list-price estimates; the free tiers cost nothing.

### Demo workspace

`docs/demo-corpus/` holds a small self-written corpus about DocAIRAG's own design (RAG,
retrieval, RouteLLM routing, resilience, observability). Seed it into the read-only `demo`
workspace with:

```sh
pip install -e "apps/api[dev]"   # once; the API's Python deps on the host
make up                          # Postgres, Qdrant, Redis
(cd apps/api && alembic upgrade head)
make seed-demo                   # = cd apps/api && python -m scripts.seed_demo --corpus docs/demo-corpus
```

It loads the repo-root `.env` and uses the same settings as the API ( `DATABASE_URL`, `QDRANT_URL`, storage,
`GEMINI_API_KEY`) and the same ingestion path as an upload, running ingestion inline (pass
`--queue` to hand it to the Celery worker instead). It is idempotent: documents are
deduplicated by content hash, so re-running creates nothing new and retries only failed ones.

### Evaluation

`apps/api/eval/golden.jsonl` holds 39 questions over the demo corpus (26 labelled `simple`,
13 `complex`), each with the title(s) of the documents that answer it and a phrase from
them (the tests check both against `docs/demo-corpus`). Run the eval with:

```sh
make eval                       # in the dev container; = the CI "Eval gate" step
# or, from apps/api with the deps installed:
python -m eval.run_eval --min-hit-rate 0.9 --min-mrr 0.75 [--k 6] [--json report.json]
python -m eval.run_eval --live  # real Gemini embeddings / Cohere rerank from .env keys (network)
```

The default run is offline and needs no keys: the corpus goes through the real seed and
ingestion path into in-memory SQLite and Qdrant, dense vectors come from a deterministic
hashing embedder (`eval/embedder.py`, lexical, not semantic), and sparse vectors, RRF
fusion, the `Retriever` and the reranker (its lexical BM25 stage) are the production code.
Each question is also routed by the heuristic router over its retrieved context.
The command exits 1 below the hit-rate@k or MRR gate.

Observed offline (k = 6 = `RETRIEVAL_TOP_K`, chunk-level ranks):

| metric | value |
| --- | --- |
| hit-rate@1 / @3 / @6 | 0.769 / 0.974 / 1.000 |
| MRR@6 | 0.872 |
| strong-tier share | 33.3% (13 of 39) |
| est. cost saved vs all-strong | 61.6% (300 output tokens assumed per answer) |
| router vs labels | simple kept weak 26/26; complex sent strong 13/13; score AUC 1.00 |

Read these numbers with care. The corpus is small (11 documents, 51 chunks) and the
questions were written from the documents, so they share much of their vocabulary;
hit-rate@6 is at its ceiling, and the gate (0.9 / 0.75) is there to catch regressions, not
to show quality. The interesting signals are hit-rate@1 and MRR: the lexical reranker
lowers hit-rate@1 compared with the fused order (0.872 without reranking). The router
numbers are in-sample: the first eval run showed the heuristic barely separated simple from
complex questions (1 of 13 complex sent strong, AUC 0.69, "saving" 89.9% from sending almost
everything to the weak tier), so its features and threshold were recalibrated against this
same labelled set (many-sources now needs 5 of ~6 documents, "status code" no longer counts
as code, more analysis phrasing, a 20-word long-question cutoff, threshold 0.3). Treat
100% agreement as a smoke test, not a generalisation claim; a held-out set would be the next
step. `--live` runs give the real embedding/reranker numbers.

### Operations (free tiers)

- **Rate limits.** `POST /auth/login` and `POST /auth/demo` are limited per client IP, and
  `POST /chat/stream` per user (the owner, or each demo visitor). Over the limit the API
  answers `429` with `Retry-After`, before any chat streaming starts. Limits are fixed
  windows in Redis, one pipelined `INCR`+`EXPIRE` per check (`RATE_LIMIT_*` in
  `.env.example`). If Redis is unreachable the limiter **fails open**: it logs one warning
  and skips Redis for `REDIS_BREAKER_COOLDOWN_SECONDS`, so users are neither blocked nor
  slowed down. `X-Forwarded-For` is ignored unless `TRUSTED_PROXY_HOPS` is set. Behind a
  hosting proxy (such as a Hugging Face Space), set it to the number of proxies in front of
  the API, otherwise all visitors share the proxy's IP.
- **Query-embedding cache.** Query embeddings are cached in Redis for
  `QUERY_EMBEDDING_CACHE_TTL_SECONDS` (default 7 days), keyed by a hash of the embedder,
  model, dimension and text. They are stored as float32. A repeated question skips the
  Gemini embedding call. Embeddings hold no workspace data, and every search still filters
  by workspace. With no Redis, or Redis down, retrieval behaves exactly as before.
- **Celery on Upstash.** The worker polls the broker every
  `CELERY_BROKER_POLLING_INTERVAL_SECONDS` (default 30; one `BRPOP` per interval when idle),
  ignores results and has remote control and events off. See the docstring in
  `apps/api/app/worker/celery_app.py`. Start the worker with:
  `celery -A app.worker.celery_app worker --concurrency 1 --without-gossip --without-mingle --without-heartbeat`
  (the production image does this under supervisord: `infra/supervisord.conf`).
- **Health.** `GET /healthz` is liveness and touches nothing. `GET /healthz/deep` checks
  Postgres, Qdrant and Redis, each with a 2 s timeout, and returns
  `{"status": "ok" | "degraded" | "down", "dependencies": {...}}`. The status is `down`
  (HTTP 503) only when Postgres is unreachable. The report never includes connection
  details or error text, and it is reused for 15 s so polling cannot hammer the free tiers.
- **Keep-alive.** `.github/workflows/keepalive.yml` pings `KEEPALIVE_URL` every 10 minutes
  so the free Space does not sleep. `KEEPALIVE_URL` is a repository variable (or a secret),
  for example `https://<user>-<space>.hf.space/healthz`. The job skips with a notice when
  it is unset. GitHub runs cron jobs on a best-effort basis and disables scheduled
  workflows in repositories with no activity for 60 days.

### Observability (traces and logs)

Tracing uses OpenTelemetry and is **off unless an OTLP endpoint is configured**, so
development and tests need no collector. The `OTEL_*` variables are read from the process
environment, not by the settings loader, so export them (for example
`set -a; . ./.env; set +a`) or set them in the hosting platform.

- **What is traced.** API (`docairag-api`): every request except `/healthz*` (FastAPI),
  outgoing httpx calls (Gemini, Groq, Cohere, Qdrant), SQLAlchemy queries, the API's Redis
  client, and Celery publishes. A chat request also gets one span per RAG stage:
  `rag.retrieve` (with `rag.rewrite` and `rag.rerank` inside it), `rag.route` and
  `rag.generate`, which ends when the model stream ends, fails (error status) or the client
  disconnects. Span attributes are counts, sizes, tiers, model names and flags. They never
  hold question or document text or keys, and exception messages are not recorded (only
  the exception type). Worker (`docairag-worker`): the API adds a W3C `traceparent` to each
  task's message headers, so the ingestion task span is a child of the upload request's
  trace. Web (`docairag-web`): `apps/web/instrumentation.ts` registers `@vercel/otel` for
  server-side spans with the same variables, and loads nothing when they are unset.
- **Exporting.** OTLP over HTTP/protobuf, configured by the standard variables. A local
  collector listens on port 4318 (the OpenTelemetry Collector of the local observability
  stack, `make up-obs`; see "Dashboards, SLOs and alerts" below):

  ```bash
  OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
  ```

  For Grafana Cloud, use the stack's OTLP endpoint and an access-policy token with the
  `traces:write` scope (Grafana Cloud portal > your stack > OpenTelemetry > Configure). The
  header is Basic auth over `<instance id>:<token>`, base64-encoded, with the space
  URL-encoded:

  ```bash
  OTEL_EXPORTER_OTLP_ENDPOINT=https://otlp-gateway-<zone>.grafana.net/otlp
  OTEL_EXPORTER_OTLP_HEADERS=Authorization=Basic%20<base64 of instanceId:token>
  ```

  The headers value is a secret: it is never logged, so keep it in the platform's secret
  store. `OTEL_TRACES_SAMPLER_ARG` (default `1.0`) sets the fraction of new traces kept. The
  sampler is parent-based, so a trace is kept or dropped as a whole. `OTEL_SDK_DISABLED=true`
  turns tracing off. A slow or unreachable collector never blocks requests: spans wait in a
  bounded in-memory queue (2048 spans, `OTEL_BSP_MAX_QUEUE_SIZE`; new spans are dropped when
  it is full) and are exported by a background thread with a 5 s request timeout
  (`OTEL_EXPORTER_OTLP_TIMEOUT`) and a 10 s deadline per batch (`OTEL_BSP_EXPORT_TIMEOUT`).
- **Logs.** The API and the worker write one JSON object per line to stderr: `ts`, `level`,
  `logger`, `message`, `service`, and `trace_id`/`span_id` for lines written while a
  request or task is traced (search the trace id in Grafana to jump between logs and
  traces). Uvicorn's access and error lines go through the same handler, once each. Bearer
  and Basic credentials and `key=`/`token=`/`password=` values are masked as a safety net,
  and httpx's per-request INFO lines (full URLs) are off. `LOG_LEVEL` sets the level
  (default `INFO`). Tests keep pytest's own log capture.
- **Web Vitals.** `components/WebVitals.tsx` reports TTFB, FCP, LCP, CLS and INP. In
  development they are logged to the browser console. In production they are sent only when
  `NEXT_PUBLIC_VITALS_URL` is set at build time, as one small JSON `sendBeacon` per metric
  with the page path.

### Metrics (Prometheus)

The API serves Prometheus metrics at `GET /metrics` (`apps/api/app/metrics.py`, using
`prometheus_client`). Labels are bounded by design, because the Grafana dashboards, SLOs
and alerts are built on them: route templates (never raw paths), a fixed set of HTTP
methods (anything else is `OTHER`), status codes, stage names, tiers, configured provider
and model names, and fixed reason/kind values. Labels never hold question or document
text, document, session or workspace ids, user subjects, client IPs or error messages.

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `http_requests_total` | counter | `method`, `route`, `status` | Requests by route template (`/documents/{document_id}`) and status code. Requests that match no route (404s, scanners, CORS preflights answered by the CORS middleware) share `route="unmatched"`. `/metrics` and `/healthz*` are not counted. |
| `http_request_duration_seconds` | histogram | `method`, `route` | Time until the last response byte. A chat SSE response is timed to the end of the stream, so use `chat_ttft_seconds` for answer latency. Buckets 5 ms to 60 s. |
| `rag_stage_duration_seconds` | histogram | `stage` | RAG stage duration: `rewrite`, `retrieve` (includes rewrite and rerank), `rerank`, `route`, `generate` (until the model stream ends). Recorded at the same seams as the `rag.*` spans. Buckets 5 ms to 30 s. |
| `route_decisions_total` | counter | `tier` | Router decisions (`strong`, `weak`). No-source and degraded answers are not routed. |
| `chat_ttft_seconds` | histogram | `tier` | Chat request start to the first model token, retrieval and routing included. This is the answer-latency SLI. Buckets 250 ms to 45 s. |
| `rag_degraded_total` | counter | `reason` | `all_providers_down` (sources-only answer) or `sparse_only` (query embedding failed, BM25-only search). |
| `llm_tokens_total` | counter | `model`, `direction` | Estimated tokens of chat answers (`in`/`out`): the same estimates as the `route_logs` rows. Query rewrites are not included. |
| `llm_cost_usd_total` | counter | `model` | Estimated cost of chat answers in USD at list prices (`app/cost.py`). |
| `llm_errors_total` | counter | `provider`, `kind` | Failed provider attempts. `kind` is one of `rate_limited`, `server_error`, `auth`, `client_error`, `timeout`, `transport`, `invalid_response` or `chaos`. |
| `llm_fallbacks_total` | counter | `tier` | Times a call moved past a failed or circuit-open target to the next target in its chain. |
| `llm_circuit_open` | gauge | `provider` | 1 while a provider's circuit breaker is open. Read from the breakers at scrape time. |
| `ingest_duration_seconds` | histogram | `outcome` | Ingestion task run time, labelled `ready`, `failed`, `skipped` or `retry` (a failed run that will be retried). Buckets 0.5 s to 1 h. |
| `ingest_failures_total` | counter | `reason` | Documents marked failed: `parse_error`, `missing_original`, `embedding_rejected`, `store_misconfigured` or `retries_exhausted`. |
| `queue_depth` | gauge | `queue` | Tasks waiting in the Celery queue (`LLEN celery`). |
| `cache_hits_total`, `cache_misses_total` | counter | `cache` | Query-embedding cache (`query_embedding`). A Redis outage counts as misses. |
| `rate_limited_total` | counter | `route` | Requests rejected with 429, by limit: `login`, `demo` or `chat`. |
| `process_*` | various | | API process memory, CPU and open file descriptors. |

- **Queue depth and Upstash.** `queue_depth` is read with one `LLEN` at scrape time,
  through the API's fail-soft Redis client (1 s timeout, circuit breaker). The value is
  cached for `METRICS_QUEUE_DEPTH_CACHE_SECONDS` (default 30), so scraping costs at most one
  Redis command per window. If Redis fails, the last known value is kept, and the scrape
  still succeeds. The series is absent until a value has been read.
- **API and worker in one container.** The API and the Celery worker are separate
  processes. In the single-container deployment (supervisord runs uvicorn and the worker),
  set `PROMETHEUS_MULTIPROC_DIR` to the same directory for both programs. Every process
  then writes its values to memory-mapped files in that directory, and the API's
  `/metrics` merges them, so one scrape target covers the API and the worker (ingest
  duration and failures). The directory must exist and be empty before either process
  starts. The production image does all of this: it sets
  `PROMETHEUS_MULTIPROC_DIR=/tmp/prometheus`, `infra/supervisord.conf` passes it to both
  programs, and `infra/docker-entrypoint.sh` recreates the directory empty before
  supervisord starts.

  This is `prometheus_client`'s multiprocess mode. It was chosen over a second HTTP port
  on the worker because a Space exposes one port, and over deriving ingest metrics from
  database status because that would lose per-run timing and retries. Without the
  variable (local development), each process keeps its own values, and the worker's
  metrics are not visible from the API. Run uvicorn with one worker process: the breaker
  gauge and the process metrics describe the process that answers the scrape.
- **Security.** The Space is public, so `/metrics` is protected. `METRICS_ENABLED=false`
  turns it off (404). With `METRICS_TOKEN` set, scrapes must send
  `Authorization: Bearer <token>` (otherwise 401). The token must be at least 16
  characters; generate one with `openssl rand -hex 32` and keep it in the platform's
  secret store. Without a token, `/metrics` answers only loopback clients and only when
  `APP_ENV` is `dev`, `development`, `local` or `test`. In any other environment it is a
  404. Set a token in production. `X-Forwarded-For` is never trusted for this check.
- **Scrape config.** Grafana Cloud's Metrics Endpoint integration, or any Prometheus or
  Grafana Alloy, can scrape the public URL with the bearer token:

  ```yaml
  scrape_configs:
    - job_name: docairag
      scrape_interval: 60s
      scheme: https
      metrics_path: /metrics
      authorization:
        type: Bearer
        credentials_file: /etc/prometheus/docairag-metrics-token
      static_configs:
        - targets: ["<user>-<space>.hf.space"]
  ```

  For local development, scrape `http://localhost:8000/metrics` from the same machine
  (no token needed while `APP_ENV=dev`).

### Dashboards, SLOs and alerts

Everything is code under `infra/` and `docs/`:

- `infra/grafana/dashboards/*.json`: **Overview** (SLOs and error budgets, RED, health,
  API process), **RAG pipeline** (per-stage p50/p95 and heatmaps, time to first token by
  tier, degraded answers, cache hit ratio, recent `rag.generate` traces), **Routing and
  cost** (tier split, estimated cost against an all-strong baseline, tokens, LLM errors,
  fallbacks, circuit state) and **Ingestion** (queue depth, runs, duration, failures).
  The datasources are dashboard variables, so the same JSON works on the local stack
  and on Grafana Cloud.
- `infra/grafana/alerts.yaml`: SLO recording rules, multi-window burn-rate alerts and
  symptom alerts, in Prometheus rule format. `alerts.test.yaml` holds the promtool unit
  tests for them.
- `docs/slos.md`: the three SLOs (availability 99%, 95% of answers within 5 s to the
  first token, ingest success 99%), their PromQL, error budgets and the burn-rate math.
  `docs/runbooks/<alert>.md` has one runbook per alert. `docs/postmortem-template.md`
  and `docs/incidents/README.md` cover severity levels SEV1-3.
- `infra/validate.sh` (CI job `infra-validate`; locally `make validate-infra`) checks the
  following: every alert has a severity, a summary and a runbook that exists and has all
  sections; the dashboards are valid JSON; the YAML parses; every metric and label used
  in PromQL exists in `apps/api/app/metrics.py`. It also runs `promtool check` and the
  rule unit tests.

**Local stack.** `make up-obs` starts the data services plus an OpenTelemetry Collector,
Prometheus, Alertmanager, Tempo, Loki and Grafana. `make down-obs` stops only the
observability containers. Ports bind to 127.0.0.1 and can be changed with environment
variables when they are taken:

| Service | URL (default) | Variable |
| --- | --- | --- |
| Grafana (anonymous viewer; admin / `GRAFANA_ADMIN_PASSWORD`, default `admin`) | http://localhost:3300 | `GRAFANA_PORT` |
| Prometheus | http://localhost:9190 | `PROMETHEUS_PORT` |
| Alertmanager | http://localhost:9193 | `ALERTMANAGER_PORT` |
| OTLP HTTP / gRPC (collector) | localhost:4318 / 4317 | `OTLP_HTTP_PORT` / `OTLP_GRPC_PORT` |
| Tempo / Loki APIs | localhost:3200 / 3100 | `TEMPO_PORT` / `LOKI_PORT` |

Then run the API on the host (port 8000) with tracing and a metrics token:

```bash
# in .env (make up-obs loads it, so Prometheus gets the same token):
METRICS_TOKEN=<openssl rand -hex 32>
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
# then
set -a; . ./.env; set +a; (cd apps/api && uvicorn app.main:app --port 8000)
```

Prometheus scrapes `host.docker.internal:8000/metrics` as job `docairag`, sending the
token from a compose secret (`METRICS_TOKEN` when `make up-obs` runs; restart the stack
after changing it). Traces go through the collector to Tempo. In Grafana > Explore >
Tempo, search `{ name =~ "rag.*" }`. Grafana provisions the Prometheus, Tempo, Loki and
Alertmanager datasources and the four dashboards (folder "DocAIRAG"). Prometheus
evaluates the rules and sends alerts to the local Alertmanager, whose receivers drop
notifications (see `infra/alertmanager.yml` to add Discord). Fired alerts show in
Grafana > Alerting. Loki receives OTLP logs only. The API and worker log JSON to stderr,
so locally their logs stay in the terminal unless you ship them. Worker (ingest) metrics
appear only when the API and the worker share `PROMETHEUS_MULTIPROC_DIR` (see above).

**Grafana Cloud (free tier).** The free stack has the same pieces: hosted Prometheus
(Mimir), Tempo, Loki and Grafana.

1. *Traces:* point `OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_EXPORTER_OTLP_HEADERS` at the
   stack's OTLP gateway (see "Observability" above).
2. *Metrics:* scrape the Space's `/metrics` with the bearer token, using job name
   `docairag` (the alerts select `job="docairag"`). Either add a Metrics Endpoint
   integration in Grafana Cloud (a hosted scraper, nothing to run), or run Grafana Alloy
   with `remote_write`:

   ```alloy
   prometheus.scrape "docairag" {
     job_name        = "docairag"
     targets         = [{"__address__" = "<user>-<space>.hf.space"}]
     scheme          = "https"
     scrape_interval = "60s"
     bearer_token    = sys.env("METRICS_TOKEN")
     forward_to      = [prometheus.remote_write.cloud.receiver]
   }
   prometheus.remote_write "cloud" {
     endpoint {
       url = "https://prometheus-<zone>.grafana.net/api/prom/push"
       basic_auth {
         username = "<metrics instance id>"
         password = sys.env("GRAFANA_CLOUD_TOKEN") // access policy token, metrics:write
       }
     }
   }
   ```
3. *Rules and alerts:* load the rule file into the stack's ruler with
   [mimirtool](https://grafana.com/docs/mimir/latest/manage/tools/mimirtool/), using a
   token with the `rules:write` scope:
   `mimirtool rules load --address=https://prometheus-<zone>.grafana.net --id=<metrics instance id> --key=$GRAFANA_CLOUD_TOKEN infra/grafana/alerts.yaml`.
   Then add the contact points (Discord webhook, email) and a notification policy routing
   `severity=page` and `severity=ticket` as described in `docs/slos.md` "Alert routing".
4. *Dashboards:* Dashboards > New > Import each JSON file, then pick the stack's
   Prometheus and Tempo datasources in the variables.

The Alloy snippet and the Grafana Cloud steps follow Grafana's documented interfaces but
have not been run against a live stack from this repository.

### Load tests and game days

`loadtest/` holds a Locust load test (browse, chat over SSE with TTFT, upload) with an
error-rate/TTFT gate, and guarded chaos scripts (Qdrant down, Redis down,
`CHAOS_LLM_FAIL_RATE`) for the local stack; see [loadtest/README.md](loadtest/README.md).
A keyless subset runs nightly (`.github/workflows/nightly-load.yml`). Findings from the
first exercise are in [docs/gameday-01.md](docs/gameday-01.md).

### Deployment

[docs/deploy.md](docs/deploy.md) covers the production image (`make prod-image`), the
Deploy workflow (Hugging Face Space for the API and worker, Vercel for the web app, gated
on green CI), the provisioning checklist for every free-tier service, seeding and smoke
tests, and the full environment-variable reference.

Requires Docker. See `docs/superpowers/specs/` for the design.

If host port 5432 is taken by a local Postgres, set `POSTGRES_PORT` (e.g. `POSTGRES_PORT=55432 make up`) and adjust `DATABASE_URL`.
