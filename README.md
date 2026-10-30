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

Requires Docker. See `docs/superpowers/specs/` for the design.

If host port 5432 is taken by a local Postgres, set `POSTGRES_PORT` (e.g. `POSTGRES_PORT=55432 make up`) and adjust `DATABASE_URL`.
