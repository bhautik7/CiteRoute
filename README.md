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

Requires Docker. See `docs/superpowers/specs/` for the design.

If host port 5432 is taken by a local Postgres, set `POSTGRES_PORT` (e.g. `POSTGRES_PORT=55432 make up`) and adjust `DATABASE_URL`.
