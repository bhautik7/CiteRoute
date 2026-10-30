# DocAIRAG

Document Q&A with retrieval-augmented generation.

## Layout

- `apps/api` - FastAPI backend (Python 3.12)
- `apps/web` - Next.js frontend (added later)
- `infra` - local docker compose (Qdrant, Redis, Postgres)

## Development

```sh
cp .env.example .env
make up      # start Qdrant (6333), Redis (6379), Postgres (5432)
make test    # pytest inside the apps/api dev container
make lint    # ruff + mypy inside the dev container
make down
```

Requires Docker. See `docs/superpowers/specs/` for the design.

If host port 5432 is taken by a local Postgres, set `POSTGRES_PORT` (e.g. `POSTGRES_PORT=55432 make up`) and adjust `DATABASE_URL`.
