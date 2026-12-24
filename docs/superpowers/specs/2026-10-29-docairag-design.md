# CiteRoute – Design Spec

Date: 2026-10-29 · Status: draft for review

## 1. Goal
A full-stack, production-style RAG system over thousands of documents with RouteLLM-based model routing, deployable entirely on free cloud tiers. Serves as (a) the owner's personal knowledge base and (b) a public job-search demo. Built with a real-company workflow and real ops tooling (OpenTelemetry, Prometheus, Grafana) so the owner gains hands-on production experience.

**Success criteria**
- Ingest PDF (text), md/txt/docx/html, and web URLs; thousands of docs searchable.
- Cited, streamed answers; measurable retrieval quality (hit rate / MRR on a golden set).
- Router sends easy queries to a weak model and hard ones to a strong model, with logged cost/latency savings.
- Deployed publicly on free tiers; read-only demo workspace plus private owner workspace.
- Traces, metrics, dashboards, SLOs, alerts and runbooks exist; load/chaos tests run against it.
- All work lands via feature branches, PRs, CI and review.

**Non-goals**: OCR/scanned docs, multi-tenant SaaS, billing, high-traffic scale, paid infrastructure.

## 2. Architecture
| Component | Choice | Host (free tier) |
|---|---|---|
| Frontend | Next.js (SSE streaming) | Vercel |
| API | FastAPI | Hugging Face Space (Docker) |
| Worker | Celery, same container under supervisord | Hugging Face Space |
| Vector store | Qdrant (dense + sparse, hybrid) | Qdrant Cloud 1GB |
| Broker/cache | Redis | Upstash |
| Metadata | Postgres (Alembic migrations) | Neon |
| Raw files | S3-compatible | Cloudflare R2 |
| Telemetry | OTel -> Prometheus/Tempo/Loki/Grafana | Grafana Cloud free; local compose stack |

## 3. Ingestion pipeline
Upload/URL -> store original in R2 -> parse (PyMuPDF, python-docx, trafilatura, plain) -> structure-aware chunking (~500 tokens, overlap, heading path metadata) -> Gemini embeddings in batches + BM25 sparse -> upsert Qdrant. Dedupe by content hash (idempotent). Per-document status exposed to UI. Failures retried with backoff then marked failed with reason.

## 4. Query path
Rewrite with chat history -> hybrid retrieve top 30 -> rerank to top 6 (Cohere free; cross-encoder fallback) -> RouteLLM router (pretrained MF/BERT; heuristic fallback) picks weak (Groq Llama 8B) or strong (Gemini Flash / Groq Llama 70B) -> stream answer via SSE with citations -> log route, latency, tokens, est. cost. Every LLM call has timeout, retry, and provider fallback; degraded mode (retrieval-only answer) when quotas are exhausted.

## 5. Frontend
Chat with streaming + clickable citations; document library (upload, URL ingest, status); routing/observability dashboard; demo mode on a seeded sample corpus; owner login unlocks the private workspace.

## 6. Auth and data isolation
Single owner (JWT) plus anonymous read-only demo role. Documents carry a workspace tag (`owner` | `demo`); every retrieval filters on it. Rate limiting on public endpoints.

## 7. Observability and incident management
- OTel instrumentation (FastAPI, Celery, httpx, SQLAlchemy, Redis, Next.js); spans per RAG stage; trace context API -> worker; JSON logs with trace_id.
- Prometheus metrics: RED, queue depth, ingest duration, retrieval latency, route counts, tokens, cost, LLM error/fallback, cache hits.
- Grafana dashboards-as-code; SLOs (availability, p95 answer latency, ingest success) with burn-rate alerts to email/Discord.
- Runbooks per alert, postmortem template, severity levels, `docs/incidents/`.

## 8. Testing, load and chaos
Unit (chunking, routing), integration (ingest-to-query), retrieval eval gate in CI. Locust/k6 virtual users (browse, upload, chat). Fault injection (kill Qdrant/Redis, LLM 429s/timeouts) with game-day postmortems.

## 9. Engineering workflow
Protected `main`; PR + green CI + review (self-checklist + AI code review); `feat/* fix/* chore/*`; Conventional Commits; PR template, CODEOWNERS, issue per feature, squash merge, semver + CHANGELOG. CI: ruff, mypy, pytest, eslint, tsc, vitest, docker build, eval smoke. CD: merge/tag deploys Vercel + HF Space.

## 10. Repo layout
`apps/api`, `apps/web`, `infra/` (Dockerfile, supervisord, compose, Grafana JSON, workflows), `docs/`.

## 11. Delivery sequence (one issue/branch/PR each)
repo-bootstrap -> api-core -> ingestion-pipeline -> vector-store -> retrieval-rerank -> llm-routing -> chat-streaming -> web-chat-ui / web-library / web-dashboard / demo-mode -> eval-harness -> hardening -> otel-instrumentation -> prometheus-metrics -> grafana-dashboards-alerts -> runbooks-slos -> deploy -> load-tests -> chaos-scenarios.

## 12. Risks
Cold starts (keep-alive, loading states); free LLM rate limits (fallback chain, degraded mode); Upstash request quota (low-poll Celery, caching); Qdrant 1GB cap (adequate for ~100k+ chunks); single HF container hosting API + worker (supervisord, memory watch).
