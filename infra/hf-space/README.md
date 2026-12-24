---
title: CiteRoute API
colorFrom: indigo
colorTo: gray
sdk: docker
app_port: 7860
pinned: false
short_description: FastAPI + Celery backend of the CiteRoute RAG demo
---

# CiteRoute API

This Space runs the backend of [CiteRoute](https://github.com/bhautik7/CiteRoute): a FastAPI
app (uvicorn) and the Celery ingestion worker in one container under supervisord.

Its contents are generated from the GitHub repository by `infra/hf-space/assemble.sh` and
pushed by the `Deploy` workflow on every green build of `main`. Do not edit files here:
changes are overwritten by the next deploy. Configuration (secrets and variables) is
described in `docs/deploy.md` in the repository.

- `GET /healthz` - liveness
- `GET /healthz/deep` - Postgres, Qdrant and Redis status
- The web app (Vercel) calls the rest of the API.
