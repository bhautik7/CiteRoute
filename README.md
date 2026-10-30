# DocAIRAG

Document Q&A with retrieval-augmented generation.

## Layout

- `apps/api` - FastAPI backend (Python 3.12)
- `apps/web` - Next.js frontend (TypeScript, Tailwind)
- `infra` - local docker compose (Qdrant, Redis, Postgres)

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
  `celery -A app.worker.celery_app worker --concurrency 1 --without-gossip --without-mingle --without-heartbeat`.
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

Requires Docker. See `docs/superpowers/specs/` for the design.

If host port 5432 is taken by a local Postgres, set `POSTGRES_PORT` (e.g. `POSTGRES_PORT=55432 make up`) and adjust `DATABASE_URL`.
