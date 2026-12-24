# Deployment

CiteRoute runs entirely on free tiers:

| Piece | Service | What runs there |
| --- | --- | --- |
| Web app (`apps/web`) | Vercel (Hobby) | Next.js, server-side OpenTelemetry via `@vercel/otel` |
| API + worker (`apps/api`) | Hugging Face Docker Space (CPU basic) | one container: supervisord runs uvicorn (one worker) and the Celery worker |
| Relational data | Neon Postgres | documents, chat sessions and messages, route logs |
| Vectors | Qdrant Cloud | dense + sparse chunk vectors |
| Broker, rate limits, cache | Upstash Redis | Celery queue, fixed-window counters, query-embedding cache |
| Raw documents | Cloudflare R2 | uploaded and fetched originals |
| LLMs, embeddings, rerank | Gemini, Groq, Cohere | generation, embeddings, reranking |
| Observability | Grafana Cloud | traces (OTLP), metrics (scrape of `/metrics`), SLO rules and alerts, dashboards |

```mermaid
flowchart LR
  user([Browser]) --> web[Vercel: Next.js]
  user -. SSE chat .-> api
  web --> api[HF Space: uvicorn + Celery under supervisord]
  api --> pg[(Neon Postgres)]
  api --> qd[(Qdrant Cloud)]
  api --> rd[(Upstash Redis)]
  api --> r2[(Cloudflare R2)]
  api --> llm[Gemini / Groq / Cohere]
  api -. OTLP traces .-> gc[Grafana Cloud]
  web -. OTLP traces .-> gc
  gc -. scrapes /metrics .-> api
```

The browser calls the API directly (bearer token, CORS), so the Space URL is public and
`CORS_ORIGINS` must list the Vercel domain.

Contents: [the image](#the-production-image) |
[continuous deployment](#continuous-deployment) |
[provisioning checklist](#provisioning-checklist) |
[after provisioning](#after-provisioning) |
[environment variables](#environment-variables) |
[troubleshooting](#troubleshooting)

Nothing in this document is a real credential: every example value is fake.

## The production image

`apps/api/Dockerfile` (multi-stage, `python:3.12-slim-trixie`, built from the repository
root; `.dockerignore` whitelists what it copies):

- **Dependencies.** The runtime dependencies from `apps/api/pyproject.toml` plus
  supervisor, held to the versions in `apps/api/requirements.lock` (a pip constraints
  file; refresh with `make api-lock` after changing dependencies). No dev extras, no
  compilers in the final stage, `pip check` at build time.
- **Tokenizer.** The `cl100k_base` vocabulary is downloaded at build time into
  `TIKTOKEN_CACHE_DIR=/opt/tiktoken-cache`, so the chunker works without network access.
- **fastembed** (the optional local cross-encoder reranker) is not installed: the reranker
  falls back to the lexical scorer when Cohere fails. To add it, build with
  `--build-arg EXTRAS=rerank-local` (about +100 MB, and the ONNX model is downloaded to
  `/tmp` on first use). A Space builds the Dockerfile itself; Hugging Face passes Space
  *variables* to the build as build arguments, so a Space variable `EXTRAS=rerank-local`
  should do the same (check the Space build log), or change the `ARG EXTRAS` default.
- **User and paths.** Runs as `user` (uid 1000), the user Hugging Face runs Docker Spaces
  as. Code lives in `/home/user/app`; everything written at run time goes to `/tmp`
  (`PROMETHEUS_MULTIPROC_DIR=/tmp/prometheus`, `LOCAL_STORAGE_DIR=/tmp/docairag-objects`,
  supervisord's socket and pid). The Space disk is ephemeral, so production uses R2 for
  documents (`STORAGE_BACKEND=r2`).
- **Processes** (`infra/supervisord.conf`): `api` is uvicorn on `$PORT` (7860) with
  `--workers 1` (the circuit-breaker gauge and process metrics describe the process that
  answers the scrape) and `--no-proxy-headers` (only the app interprets `X-Forwarded-For`,
  for `TRUSTED_PROXY_HOPS` hops). `worker` is
  `celery -A app.worker.celery_app worker --concurrency 1 --without-gossip --without-mingle --without-heartbeat --max-memory-per-child 1048576`
  (the switches are `WORKER_ARGS` in `app/worker/celery_app.py`; `infra/validate.py`
  fails CI if they drift). Both get the same `PROMETHEUS_MULTIPROC_DIR`, so the worker's
  ingest metrics are part of the API's `/metrics`.
- **Logs.** Both programs write to the container's stdout, one JSON object per line,
  prefixed with `[api] ` or `[worker] `. supervisord's own lines are plain text.
- **Restarts and failure.** A program that exits is restarted. If it cannot stay up for
  10 s three times in a row (FATAL; for example a missing `JWT_SECRET` makes the API refuse
  to start), or exits unexpectedly 5 times within 10 minutes (`FLAP_MAX_EXITS`,
  `FLAP_WINDOW_SECONDS`), `infra/supervisor_fatal_listener.py` stops supervisord and the
  container exits 1, so the failure is visible on the Space page instead of hidden in a
  restart loop.
- **Stop.** SIGTERM stops the API first (up to 25 s for open SSE streams), then the worker
  (Celery warm shutdown, up to 45 s; a task cut off later is redelivered after
  `CELERY_VISIBILITY_TIMEOUT_SECONDS`). Locally, use `docker stop -t 75`.
- **Entrypoint** (`infra/docker-entrypoint.sh`): empties `PROMETHEUS_MULTIPROC_DIR`, runs
  `alembic upgrade head` when `RUN_MIGRATIONS=1` (5 attempts, 5 s apart, for a waking Neon
  compute; a failure stops the container), then starts supervisord. Any other command runs
  as is (`alembic ...`, `python -m scripts.seed_demo`). Migrations take a Postgres advisory
  lock (`alembic/env.py`), so two concurrent runs never race.
- **Health check.** `HEALTHCHECK` calls `/healthz` (for `docker run`; Hugging Face uses its
  own probe on the port).

Build and run it locally against the compose data services:

```bash
make prod-image                                  # docker build -f apps/api/Dockerfile -t docairag-api .
# data services on spare host ports, in their own compose project
POSTGRES_PORT=55432 QDRANT_PORT=56333 REDIS_PORT=56379 \
  docker compose -p docairag-prod -f infra/docker-compose.yml up -d postgres redis qdrant
cat > .env.prodlocal <<EOF                       # ignored by git (.env.*)
DATABASE_URL=postgresql://docairag:docairag@postgres:5432/docairag
REDIS_URL=redis://redis:6379/0
QDRANT_URL=http://qdrant:6333
JWT_SECRET=$(openssl rand -hex 32)
OWNER_PASSWORD=$(openssl rand -hex 12)
METRICS_TOKEN=$(openssl rand -hex 32)
EOF
docker run --rm --network docairag-prod_default --env-file .env.prodlocal docairag-api alembic upgrade head
docker run -d --name docairag-prod --network docairag-prod_default --env-file .env.prodlocal \
  -p 127.0.0.1:7860:7860 docairag-api
curl localhost:7860/healthz          # {"status":"ok"}
curl localhost:7860/healthz/deep     # postgres, qdrant, redis: ok
docker logs docairag-prod 2>&1 | grep 'ready'   # [worker] ... "celery@<host> ready."
docker stop -t 75 docairag-prod && docker rm docairag-prod
docker compose -p docairag-prod -f infra/docker-compose.yml down -v
```

`make space-tree` writes the Hugging Face Space repository contents to `build/hf-space`
(`infra/hf-space/assemble.sh`): the Dockerfile at the root, `infra/hf-space/README.md` as
the Space README (front matter `sdk: docker`, `app_port: 7860`), and the files the image
copies, at their repository paths. `docker build build/hf-space` builds what the Space
builds; the CI `docker-build` job does exactly that, checks the supervisord config and the
offline tokenizer, and smoke tests the container (uid 1000, `/healthz`, `/metrics` 401).

## Continuous deployment

`.github/workflows/deploy.yml`:

1. A push to `main` (or a `v*` tag) runs CI. When that run **succeeds**, Deploy starts
   (`workflow_run`) and checks out the exact commit CI tested.
2. **api:** assembles the Space tree and force-pushes it as one commit to the Space
   repository (`HF_TOKEN`, `HF_SPACE`). The Space repository holds generated files only;
   edits made there are overwritten. The job then polls the Space runtime API until the
   new revision is `RUNNING` (fails on `BUILD_ERROR` / `RUNTIME_ERROR`, gives up after
   30 minutes), and smoke tests the Space URL: `/healthz` must answer 200 within 4
   minutes (cold start), and `/healthz/deep` must not be `down` (`degraded` is a warning).
3. **web:** with Vercel's Git integration (recommended) Vercel deploys `apps/web` itself
   and this job only prints a notice. If you prefer deploying from CI, disconnect the Git
   integration (or set Vercel's Ignored Build Step to `exit 0`) and set `VERCEL_TOKEN`,
   `VERCEL_ORG_ID` and `VERCEL_PROJECT_ID`: the job then runs `vercel pull`,
   `vercel build --prod` and `vercel deploy --prebuilt --prod`, and checks `WEB_URL`.
4. **Manual run** (Actions > Deploy > Run workflow): deploys the chosen branch's head
   without waiting for CI, with switches for the API, the web app and an
   `alembic upgrade head` against `PROD_DATABASE_URL` before the API deploy.

Each target skips with a notice when its settings are missing, so forks and an
unprovisioned repository stay green. Jobs run with `contents: read` only, one deployment
at a time (`concurrency: deploy-production`, queued, never cancelled mid-push), in the
GitHub environment `production` (add required reviewers there to gate deploys). Secrets
are passed through environment variables and never printed; the Hugging Face token is
sent as an HTTP header, not in a URL.

Keep-alive: `.github/workflows/keepalive.yml` pings `KEEPALIVE_URL` (the Space's
`/healthz`) every 10 minutes so the free Space does not go to sleep.

## Provisioning checklist

Do these once, in this order. Free-tier limits change: the numbers below were right when
this was written; check each provider's pricing page.

### 1. Neon (Postgres)

- [ ] Create a project (pick a region; latency to the Space adds to every query) and a
      database `docairag`.
- [ ] Copy the **direct** (non-pooled) connection string and keep `sslmode=require`:
      `postgresql://docairag_owner:FAKE-PASSWORD@ep-fake-name-123456.us-east-2.aws.neon.tech/docairag?sslmode=require`.
      The app opens few connections (one container), so the PgBouncer pooler is not
      needed, and the direct endpoint avoids transaction-pooling caveats for migrations.
- Gotchas: the free compute **autosuspends after about 5 minutes idle**; the first query
  after that waits for it to wake (usually well under a few seconds; the entrypoint
  retries migrations, and `/healthz/deep` may report `down` once on a cold start).
  Storage is about 0.5 GB per project and compute hours are capped per month: the
  keep-alive ping hits `/healthz`, which does not touch Postgres, so it does not keep the
  database awake.

### 2. Qdrant Cloud (vectors)

- [ ] Create a free cluster (1 GB RAM, enough for well over 100k chunks at 768 dims) and an
      API key for it.
- [ ] Note the cluster URL with port 6333:
      `https://00000000-fake-0000-0000-000000000000.us-east4-0.gcp.cloud.qdrant.io:6333`.
- The collection (`QDRANT_COLLECTION`, default `chunks`) is created by the app with
  `EMBEDDING_DIM` dimensions; changing the dimension needs a new collection name.
- Gotchas: free clusters are **suspended after a period of inactivity** (about a week) and
  deleted if left suspended; resume it from the Qdrant console. Regular chat traffic or
  ingestion keeps it active; `/healthz` alone does not.

### 3. Upstash (Redis)

- [ ] Create a Redis database (TLS on, region close to the Space) and copy the
      `rediss://` URL: `rediss://default:FAKE-PASSWORD@fake-name-12345.upstash.io:6379`.
- Gotchas: the free tier **bills every command** against a monthly quota (500k commands
  per month at the time of writing) and caps data size and connections. The deployment is
  tuned for it: the idle worker issues one `BRPOP` per
  `CELERY_BROKER_POLLING_INTERVAL_SECONDS` (30 s, about 86k per month), no gossip, mingle,
  heartbeat, events or remote control, no result backend; a `/metrics` scrape costs at
  most one `LLEN` per `METRICS_QUEUE_DEPTH_CACHE_SECONDS`; rate limiting is one pipelined
  call per request. Watch the daily command count in the Upstash console during the first
  days; if Redis is unavailable, the API fails open (no rate limits, no cache) and
  ingestion waits.

### 4. Cloudflare R2 (documents)

- [ ] Create a bucket (for example `docairag-documents`), no public access.
- [ ] Create an R2 API token with **Object Read & Write** permission **scoped to that
      bucket only**. Copy the access key id and secret (shown once).
- [ ] Endpoint: `https://<account id>.r2.cloudflarestorage.com` (fake example:
      `https://0123456789abcdef0123456789abcdef.r2.cloudflarestorage.com`).
- Free tier: 10 GB stored, 1M class A and 10M class B operations a month, no egress fees.

### 5. LLM providers

- [ ] Gemini API key (Google AI Studio): embeddings and the strong/weak Gemini models.
- [ ] Groq API key: Llama models in both chains.
- [ ] Cohere API key (trial): reranking. Without it the lexical reranker is used.
- Free tiers are rate limited per minute and per day. The fallback chain, circuit breakers
  and the sources-only degraded answer cover short bursts (`docs/runbooks/`).

### 6. Grafana Cloud (observability)

- [ ] Create a free stack. Free tier: about 10k active metric series, 50 GB of logs and
      50 GB of traces, 14 days of retention.
- [ ] **Traces:** stack > OpenTelemetry > Configure: create an access-policy token with
      `traces:write` (add `metrics:write` and `logs:write` if you want them later) and copy
      the OTLP endpoint and instance id. Set on the Space (and on Vercel for web traces):
      `OTEL_EXPORTER_OTLP_ENDPOINT=https://otlp-gateway-prod-us-east-0.grafana.net/otlp`
      and `OTEL_EXPORTER_OTLP_HEADERS=Authorization=Basic%20<base64 of instanceId:token>`
      (the space in "Basic <...>" is URL-encoded as `%20`).
- [ ] **Metrics:** Connections > add a *Metrics Endpoint* integration that scrapes
      `https://<owner>-<space>.hf.space/metrics` every 60 s with bearer token
      `METRICS_TOKEN`, as job `docairag` (the alert rules select `job="docairag"`). A
      scrape wakes a sleeping Space. Alternatively run Grafana Alloy (README "Grafana
      Cloud").
- [ ] **Rules:** load the SLO recording rules and alerts into the stack's ruler with
      [mimirtool](https://grafana.com/docs/mimir/latest/manage/tools/mimirtool/), using a
      token with the `rules:write` scope:

      ```bash
      mimirtool rules load \
        --address=https://prometheus-prod-13-prod-us-east-0.grafana.net \
        --id=<metrics instance id> --key="$GRAFANA_CLOUD_TOKEN" \
        infra/grafana/alerts.yaml
      mimirtool rules list --address=... --id=... --key=...   # check
      ```
- [ ] **Alert routing:** create the contact points and the notification policy from
      `docs/slos.md` "Alert routing" (`severity=page` to Discord and email,
      `severity=ticket` to email).
- [ ] **Dashboards:** Dashboards > New > Import each file in `infra/grafana/dashboards/`
      and pick the stack's Prometheus and Tempo datasources in the variables.

### 7. Hugging Face Space (API)

- [ ] Create a Space: SDK **Docker**, blank template, hardware **CPU basic** (free: 2 vCPU,
      16 GB RAM, ephemeral disk). Public is fine: `/metrics` needs the token, the owner
      workspace needs the owner password, and no secret is in the image.
- [ ] Settings > Variables and secrets: add every value marked **HF secret** in the
      [table below](#environment-variables) as a *secret*, and those marked **HF variable**
      as a *variable*. Variables are visible to anyone who can see the Space; anything
      sensitive must be a secret. Set `RUN_MIGRATIONS=1`.
- [ ] Create a Hugging Face access token with **write** access to this Space (a
      fine-grained token limited to the Space is best).
- [ ] In GitHub (Settings > Secrets and variables > Actions): secret `HF_TOKEN`, variable
      `HF_SPACE=<owner>/<space-name>`; optionally `HF_SPACE_URL` if the derived
      `https://<owner>-<space-name>.hf.space` is not right, and `KEEPALIVE_URL` =
      `<space url>/healthz`.
- [ ] Push to `main` (or run Deploy manually) and watch the Deploy run and the Space's
      build log.
- Gotchas: a free Space **sleeps after 48 hours without traffic** (the keep-alive workflow
  prevents it; waking takes a few minutes). Each deploy is a
  full Docker build on Hugging Face (several minutes). Changing a secret or variable
  restarts the Space. The disk is wiped on every restart.
- **`TRUSTED_PROXY_HOPS`.** The Space sits behind Hugging Face's proxy, so the socket peer
  is the proxy and the client is in `X-Forwarded-For`. With the default `0` the header is
  ignored and **every visitor shares one rate-limit bucket** (one busy visitor locks
  everyone out of login and demo). Set it to the number of proxies that append to the
  header, most likely `1`, and confirm once deployed:
  1. Temporarily set `RATE_LIMIT_DEMO_REQUESTS=3` (the Space restarts).
  2. From one machine, call `curl -X POST https://<space url>/auth/demo -H 'X-Forwarded-For: 198.51.100.1'`
     four times, changing the fake address each time. The 4th must be `429`: if not, the
     hop count is too high and clients can forge their address.
  3. Right after, call it once from a different network (for example a phone hotspot). It
     must be `200`: if it is `429`, the hop count is too low and visitors share a bucket.
  4. Restore `RATE_LIMIT_DEMO_REQUESTS` (default 20).

### 8. Vercel (web)

- [ ] New Project > import the GitHub repository. **Root Directory: `apps/web`**,
      framework preset **Next.js** (detected), build and install commands left at their
      defaults (`npm run build`, `npm ci` from `package-lock.json`), Node.js 22.x.
- [ ] Environment variables (Production, and Preview if you use previews):
      `NEXT_PUBLIC_API_URL=https://<owner>-<space>.hf.space`; optionally the `OTEL_*`
      values for web traces and `NEXT_PUBLIC_VITALS_URL`. `NEXT_PUBLIC_*` values are
      inlined at build time: redeploy after changing them.
- [ ] Deploy method: keep the **Git integration** (production deploys from `main`,
      previews from pull requests) and leave `VERCEL_TOKEN` unset in GitHub. Vercel deploys
      as soon as the push lands, not after CI; CI on pull requests guards `main`. For
      deploys gated on CI instead, use the CLI path (see
      [Continuous deployment](#continuous-deployment)): `VERCEL_TOKEN` secret,
      `VERCEL_ORG_ID` and `VERCEL_PROJECT_ID` variables (from `vercel link` or the project
      settings), and `WEB_URL` for the smoke test.
- [ ] Add the production URL (for example `https://docairag-fake.vercel.app`) to the
      Space's `CORS_ORIGINS`. Wildcards are never accepted, so preview deployments cannot
      call the production API unless their exact URL is added.
- `apps/web` needs no `vercel.json`: the framework preset covers it, and security headers
  are set in `next.config.ts`.
- Gotchas: Hobby is for non-commercial use. Function and bandwidth limits are generous for
  a demo; the chat stream goes from the browser straight to the Space, not through Vercel.

## After provisioning

1. **Migrations.** With `RUN_MIGRATIONS=1` on the Space, every container start runs
   `alembic upgrade head` before the API starts (a no-op when already at head; a failure
   stops the container, so the logs show it). Alternatives: Actions > Deploy > Run
   workflow with "run migrations" (needs the `PROD_DATABASE_URL` secret), or a one-off
   container from your machine:

   ```bash
   # .env.production holds the production values (git ignores .env.*; delete it after)
   docker run --rm --env-file .env.production docairag-api alembic upgrade head
   ```

2. **Seed the demo workspace.** `scripts/seed_demo.py` ingests `docs/demo-corpus` (baked
   into the image at `/home/user/app/demo-corpus`) through the normal ingestion path:
   stores the originals in R2, rows in Neon, vectors in Qdrant, embeddings from Gemini.
   It runs ingestion inline, so no worker is needed, and it is idempotent. From a one-off
   container on your machine:

   ```bash
   docker run --rm --env-file .env.production docairag-api python -m scripts.seed_demo
   ```

   or from a checkout: `set -a; . ./.env.production; set +a; make seed-demo`.
   `.env.production` needs at least `DATABASE_URL`, `QDRANT_URL`, `QDRANT_API_KEY`,
   `STORAGE_BACKEND=r2`, the `R2_*` values and `GEMINI_API_KEY` (same `EMBEDDING_MODEL`
   and `EMBEDDING_DIM` as the Space).

3. **Smoke test** (the Deploy workflow does the first two on every deploy):
   - [ ] `curl https://<space url>/healthz` gives `{"status":"ok"}`.
   - [ ] `curl https://<space url>/healthz/deep` reports `postgres`, `qdrant` and `redis`
         all `ok`.
   - [ ] `curl -o /dev/null -w '%{http_code}' https://<space url>/metrics` is `401`; with
         `-H "Authorization: Bearer $METRICS_TOKEN"` it is `200` and lists
         `http_requests_total`.
   - [ ] Open the Vercel URL, start the demo, ask a question about the corpus (for example
         "How does hybrid retrieval fuse dense and sparse results?"): the answer streams
         and cites demo documents.
   - [ ] The dashboard page shows the request in the routing stats (tier, model, cost).
   - [ ] Log in as owner, upload a small document: it reaches `ready`, and
         `ingest_duration_seconds_count{outcome="ready"}` increases in `/metrics` (worker
         metrics merged into the API's).
   - [ ] Grafana Cloud: `up{job="docairag"}` is 1, the Overview dashboard has data, a
         `rag.generate` trace for the question is in Tempo, and the rules show under
         Alerting.
   - [ ] Rate limiting works per client (`TRUSTED_PROXY_HOPS` check above).
   - [ ] Add the Vercel URL as the demo link in the README.

## Environment variables

Where each value is set:

- **HF secret** / **HF variable**: Space settings > Variables and secrets. Secrets are
  hidden; variables are public on a public Space. All of them reach the container (the
  API and the worker) as environment variables.
- **Image**: set in `apps/api/Dockerfile`; override only with a reason.
- **Vercel**: project settings > Environment Variables.
- **GitHub secret** / **GitHub variable**: repository Settings > Secrets and variables >
  Actions (or the `production` environment).
- **Default**: the built-in default is right for production; set it only to change it.

The API reads its settings with pydantic-settings (`apps/api/app/config.py`; names are
case-insensitive, no prefix). The `OTEL_*`, `LOG_LEVEL` and `PROMETHEUS_MULTIPROC_DIR`
variables are read from the process environment directly. All examples are fake.

### API and worker (Hugging Face Space)

**Core and secrets**

| Variable | Where | Example (fake) | Notes |
| --- | --- | --- | --- |
| `APP_ENV` | Image (`production`) | `production` | Any value except `dev`, `development`, `local`, `test` makes `/metrics` require the token. `test` skips secret validation: never use it here. |
| `JWT_SECRET` | HF secret | `9f2c...` (`openssl rand -hex 32`) | Signs session tokens. Required: the API refuses to start when it is empty or a placeholder. |
| `OWNER_PASSWORD` | HF secret | `correct-horse-battery-fake` | Owner login, compared in constant time (plain value, not a hash). Required. |
| `TOKEN_TTL_MINUTES` | Default (1440) | `1440` | Session token lifetime. |
| `CORS_ORIGINS` | HF variable | `https://docairag-fake.vercel.app` | Comma-separated browser origins; `*` is ignored. Must include the Vercel production URL. |
| `TRUSTED_PROXY_HOPS` | HF variable | `1` | Proxies whose `X-Forwarded-For` entries are trusted. Default `0` puts every visitor in one rate-limit bucket behind the Space proxy. See the check in step 7. |
| `RUN_MIGRATIONS` | HF variable | `1` | Entrypoint: `alembic upgrade head` before starting. Default off. |
| `MIGRATION_ATTEMPTS` | Default (5) | `5` | Entrypoint: migration attempts, 5 s apart. |
| `LOG_LEVEL` | Default (`INFO`) | `INFO` | JSON log level of the API and worker. |

**Data services**

| Variable | Where | Example (fake) | Notes |
| --- | --- | --- | --- |
| `DATABASE_URL` | HF secret | `postgresql://docairag_owner:FAKE@ep-fake-123456.us-east-2.aws.neon.tech/docairag?sslmode=require` | Neon direct endpoint, TLS. `postgresql://` is mapped to the psycopg 3 driver. |
| `REDIS_URL` | HF secret | `rediss://default:FAKE@fake-name-12345.upstash.io:6379` | Upstash, TLS (`rediss://`). Celery broker, rate limits, cache. |
| `CELERY_ALWAYS_EAGER` | Default (`false`) | `false` | Must stay false in production (tasks would run inside API requests). |
| `CELERY_BROKER_POLLING_INTERVAL_SECONDS` | Default (30) | `30` | Idle worker `BRPOP` timeout; lower costs Upstash commands. |
| `CELERY_VISIBILITY_TIMEOUT_SECONDS` | Default (3600) | `3600` | Redelivery of unacked tasks; keep above the longest ingestion. |
| `REDIS_SOCKET_TIMEOUT_SECONDS` | Default (1.0) | `1.0` | API-side Redis timeouts and breaker. |
| `REDIS_CONNECT_TIMEOUT_SECONDS` | Default (2.0) | `2.0` | Includes the TLS handshake. |
| `REDIS_BREAKER_COOLDOWN_SECONDS` | Default (30) | `30` | Fail-open period after a Redis error. |
| `QDRANT_URL` | HF secret | `https://00000000-fake-0000-0000-000000000000.us-east4-0.gcp.cloud.qdrant.io:6333` | Cluster URL with port. |
| `QDRANT_API_KEY` | HF secret | `fake-qdrant-api-key` | Cluster API key. |
| `QDRANT_COLLECTION` | Default (`chunks`) | `chunks` | Created on first use with `EMBEDDING_DIM`. |
| `QDRANT_TIMEOUT_SECONDS` | Default (30) | `30` | Client timeout. |
| `STORAGE_BACKEND` | HF variable | `r2` | `r2` in production (the Space disk is ephemeral); `local` writes to `LOCAL_STORAGE_DIR`. |
| `LOCAL_STORAGE_DIR` | Image (`/tmp/docairag-objects`) | | Only with `STORAGE_BACKEND=local`. |
| `R2_ENDPOINT` | HF secret | `https://0123456789abcdef0123456789abcdef.r2.cloudflarestorage.com` | Contains the account id, so keep it a secret. |
| `R2_ACCESS_KEY_ID` | HF secret | `fakeaccesskeyid0000000000000000` | Bucket-scoped token. |
| `R2_SECRET_ACCESS_KEY` | HF secret | `fake-secret-access-key` | |
| `R2_BUCKET` | HF variable | `docairag-documents` | |
| `R2_ACCOUNT_ID` | Not needed | | Listed in `.env.example` for reference; the app reads `R2_ENDPOINT`. |
| `MAX_UPLOAD_BYTES` | Default (25000000) | | Upload size limit. |
| `MAX_FETCH_BYTES` | Default (10000000) | | URL ingestion size limit. |

**Models and retrieval**

| Variable | Where | Example (fake) | Notes |
| --- | --- | --- | --- |
| `GEMINI_API_KEY` | HF secret | `AIzaFAKE-not-a-real-key` | Embeddings and Gemini generation. |
| `GROQ_API_KEY` | HF secret | `gsk_FAKE_not_a_real_key` | Groq generation. |
| `COHERE_API_KEY` | HF secret | `fake-cohere-key` | Reranking; optional (lexical fallback). |
| `EMBEDDING_MODEL` | Default (`gemini-embedding-001`) | | Must match the seeded vectors. |
| `EMBEDDING_DIM` | Default (768) | | Changing it needs a new `QDRANT_COLLECTION`. |
| `EMBEDDING_BATCH_SIZE`, `EMBEDDING_MAX_RETRIES`, `EMBEDDING_TIMEOUT_SECONDS` | Default (100, 5, 30) | | Gemini batch embedding. |
| `RETRIEVAL_CANDIDATES`, `RETRIEVAL_TOP_K` | Default (30, 6) | | Hybrid candidates, final top k. |
| `COHERE_RERANK_MODEL`, `COHERE_RERANK_URL`, `RERANK_TIMEOUT_SECONDS` | Default (`rerank-v3.5`, Cohere v2 URL, 10) | | |
| `LOCAL_RERANK_MODEL` | Default | | Only with the `rerank-local` build extra. |
| `ROUTER_BACKEND`, `ROUTER_THRESHOLD`, `ROUTER_HEURISTIC_THRESHOLD` | Default (`heuristic`, 0.5, 0.3) | | `routellm` needs a package the image does not include. |
| `ROUTELLM_ROUTER`, `ROUTELLM_CHECKPOINT` | Default | | Only with `ROUTER_BACKEND=routellm`. |
| `GEMINI_STRONG_MODEL`, `GEMINI_WEAK_MODEL`, `GROQ_STRONG_MODEL`, `GROQ_WEAK_MODEL` | Default | | Model names per tier. |
| `GEMINI_BASE_URL`, `GROQ_BASE_URL` | Default | | Provider REST base URLs. |
| `LLM_CONNECT_TIMEOUT_SECONDS`, `LLM_FIRST_TOKEN_TIMEOUT_SECONDS`, `LLM_STREAM_IDLE_TIMEOUT_SECONDS`, `LLM_TOTAL_TIMEOUT_SECONDS` | Default (5, 20, 30, 45) | | Generation timeouts. |
| `LLM_MAX_OUTPUT_TOKENS`, `LLM_MAX_RETRIES`, `LLM_BACKOFF_BASE_SECONDS`, `LLM_MAX_RETRY_AFTER_SECONDS` | Default (1024, 1, 0.5, 5) | | |
| `LLM_BREAKER_FAILURE_THRESHOLD`, `LLM_BREAKER_COOLDOWN_SECONDS`, `LLM_BREAKER_AUTH_COOLDOWN_SECONDS` | Default (2, 30, 600) | | Per-provider circuit breakers. |
| `CHAOS_LLM_FAIL_RATE` | Default (0.0) | `0.0` | Fault injection; keep 0 in production. |

**Limits, cache and health**

| Variable | Where | Example (fake) | Notes |
| --- | --- | --- | --- |
| `RATE_LIMIT_LOGIN_REQUESTS`, `RATE_LIMIT_LOGIN_WINDOW_SECONDS` | Default (10, 300) | | Per client IP. |
| `RATE_LIMIT_DEMO_REQUESTS`, `RATE_LIMIT_DEMO_WINDOW_SECONDS` | Default (20, 3600) | | Per client IP. |
| `RATE_LIMIT_CHAT_REQUESTS`, `RATE_LIMIT_CHAT_WINDOW_SECONDS` | Default (10, 60) | | Per user. |
| `QUERY_EMBEDDING_CACHE_TTL_SECONDS` | Default (604800) | | 0 disables. |
| `DEEP_HEALTH_TIMEOUT_SECONDS`, `DEEP_HEALTH_CACHE_SECONDS` | Default (2, 15) | | `/healthz/deep`. |

**Metrics and tracing**

| Variable | Where | Example (fake) | Notes |
| --- | --- | --- | --- |
| `METRICS_TOKEN` | HF secret | `3b1f...` (`openssl rand -hex 32`) | Bearer token for `/metrics`, at least 16 characters. Without it `/metrics` is a 404 in production (fail closed). Also set in the Grafana Cloud scrape job. |
| `METRICS_ENABLED` | Default (`true`) | | `false` turns `/metrics` off. |
| `METRICS_QUEUE_DEPTH_CACHE_SECONDS` | Default (30) | | One Redis `LLEN` per window at most. |
| `PROMETHEUS_MULTIPROC_DIR` | Image (`/tmp/prometheus`) | | Shared by the API and the worker; emptied at start. Must be under `/tmp` or `/home/user`. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | HF variable | `https://otlp-gateway-prod-us-east-0.grafana.net/otlp` | Tracing is off without it (or `OTEL_ENABLED=true`). |
| `OTEL_EXPORTER_OTLP_HEADERS` | HF secret | `Authorization=Basic%20ZmFrZTpmYWtl` | Grafana Cloud Basic auth (`instanceId:token`, base64). |
| `OTEL_TRACES_SAMPLER_ARG` | Default (1.0) | `0.5` | Fraction of new traces kept (parent-based). |
| `OTEL_EXPORTER_OTLP_TIMEOUT` | Default (5) | | Export request timeout in seconds. |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, `OTEL_EXPORTER_OTLP_TRACES_TIMEOUT` | Not needed | | Trace-specific overrides of the two above. |
| `OTEL_TRACES_EXPORTER` | Default (`otlp`) | | `console` or `none` for debugging. |
| `OTEL_BSP_MAX_QUEUE_SIZE`, `OTEL_BSP_EXPORT_TIMEOUT` | Default (2048, 10000 ms) | | Span queue and batch deadline. |
| `OTEL_RESOURCE_ATTRIBUTES` | Optional | `service.namespace=docairag` | Extra resource attributes. |
| `OTEL_ENABLED`, `OTEL_SDK_DISABLED` | Optional | | Force tracing on or off. |

**Image and supervisor internals** (set in the image or defaults; listed for completeness)

| Variable | Value | Notes |
| --- | --- | --- |
| `PORT` | `7860` | uvicorn port; the Space README declares `app_port: 7860`. |
| `TIKTOKEN_CACHE_DIR` | `/opt/tiktoken-cache` | Baked `cl100k_base` vocabulary. |
| `DEMO_CORPUS_DIR` | `/home/user/app/demo-corpus` | Default corpus for `scripts.seed_demo`. |
| `PYTHONPATH`, `PATH`, `HOME`, `PYTHONUNBUFFERED` | image | |
| `FLAP_MAX_EXITS`, `FLAP_WINDOW_SECONDS` | 5, 600 | Crash-loop threshold of the fatal listener. |
| `EXTRAS` (build argument) | empty | `rerank-local` adds fastembed. |

### Web (Vercel)

| Variable | Where | Example (fake) | Notes |
| --- | --- | --- | --- |
| `NEXT_PUBLIC_API_URL` | Vercel | `https://fake-owner-docairag-api.hf.space` | Required. Inlined at build time. |
| `NEXT_PUBLIC_VITALS_URL` | Vercel (optional) | `https://vitals.example.com/collect` | Web Vitals beacons; unset sends nothing. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Vercel (optional) | `https://otlp-gateway-prod-us-east-0.grafana.net/otlp` | Server-side traces (`docairag-web`). |
| `OTEL_EXPORTER_OTLP_HEADERS` | Vercel (optional, mark Sensitive) | `Authorization=Basic%20ZmFrZTpmYWtl` | |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, `OTEL_SERVICE_NAME`, `OTEL_ENABLED`, `OTEL_SDK_DISABLED` | Vercel (optional) | | Overrides; the service name defaults to `docairag-web`. |
| `NEXT_TELEMETRY_DISABLED` | Optional | `1` | The npm scripts already set it. |

### GitHub Actions

| Name | Kind | Example (fake) | Used by |
| --- | --- | --- | --- |
| `HF_TOKEN` | secret | `hf_FAKEtokenFAKEtoken` | Deploy: push to the Space, runtime API. Write access to the Space only. |
| `HF_SPACE` | variable | `fake-owner/docairag-api` | Deploy: Space repository id. |
| `HF_SPACE_URL` | variable (optional) | `https://fake-owner-docairag-api.hf.space` | Deploy smoke test; derived from `HF_SPACE` when unset. |
| `KEEPALIVE_URL` | variable or secret | `https://fake-owner-docairag-api.hf.space/healthz` | Keep-alive workflow. |
| `PROD_DATABASE_URL` | secret (optional) | as `DATABASE_URL` | Deploy: manual migrations job. |
| `VERCEL_TOKEN` | secret (optional) | `FAKEvercelTOKEN` | Deploy: Vercel CLI path. |
| `VERCEL_ORG_ID`, `VERCEL_PROJECT_ID` | variables (optional) | `team_FAKE`, `prj_FAKE` | Deploy: Vercel CLI path. |
| `WEB_URL` | variable (optional) | `https://docairag-fake.vercel.app` | Deploy: web smoke test. |

Local only (compose and the local observability stack): `POSTGRES_PORT`, `QDRANT_PORT`,
`REDIS_PORT`, `GRAFANA_PORT`, `GRAFANA_ADMIN_PASSWORD`, `PROMETHEUS_PORT`,
`ALERTMANAGER_PORT`, `OTLP_HTTP_PORT`, `OTLP_GRPC_PORT`, `TEMPO_PORT`, `LOKI_PORT`
(README). `GRAFANA_CLOUD_TOKEN` is only used on your machine for `mimirtool`.

## Troubleshooting

- **Space shows "Runtime error" right after a deploy.** Open the container logs. A line
  `[fatal_listener] program api entered FATAL` usually follows a `RuntimeError` from
  secret validation (`JWT_SECRET`, `OWNER_PASSWORD`, a short `METRICS_TOKEN`), and
  `entrypoint: migrations failed` means `DATABASE_URL` is wrong or Neon is unreachable.
  Fix the setting (the Space restarts on its own after a settings change) or use
  Settings > Restart.
- **`/healthz/deep` degraded.** See `docs/runbooks/` (Qdrant suspended, Upstash quota or
  outage). The API keeps answering; ingestion or retrieval quality is affected.
- **Ingest metrics missing in Grafana / `IngestQueueStuck` firing on an idle system.**
  Check that `/metrics` (with the token) contains `ingest_duration_seconds` after an
  upload: the API and the worker must share `PROMETHEUS_MULTIPROC_DIR` (set in the image;
  do not override it for only one of them).
- **Everyone gets 429 on login or demo.** `TRUSTED_PROXY_HOPS` is 0 (or too low); see
  step 7.
- **Browser CORS errors.** `CORS_ORIGINS` does not list the exact origin (scheme and host,
  no trailing slash) of the page, or `NEXT_PUBLIC_API_URL` points to the wrong Space
  (rebuild the web app after changing it).
