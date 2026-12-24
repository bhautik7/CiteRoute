# CiteRoute Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build and deploy a full-stack RAG system with RouteLLM routing, full observability, and a real-company PR workflow, on free cloud tiers.

**Architecture:** FastAPI API plus Celery worker (one container) ingests documents into Qdrant (hybrid dense+sparse) with metadata in Neon Postgres; a query path does rewrite -> hybrid retrieve -> rerank -> RouteLLM weak/strong routing -> SSE-streamed cited answer. Next.js frontend on Vercel. OTel/Prometheus/Grafana for ops.

**Tech Stack:** Python 3.12, FastAPI, Celery, SQLAlchemy 2 + Alembic, qdrant-client, redis, PyMuPDF, python-docx, trafilatura, RouteLLM, LiteLLM, OpenTelemetry, prometheus-client, pytest, ruff, mypy; Next.js (App Router, TypeScript), vitest, eslint; Docker, GitHub Actions, Locust.

**Spec:** `docs/superpowers/specs/2026-10-29-docairag-design.md`

## Global Constraints
- Free tiers only: Vercel, Hugging Face Space (Docker), Qdrant Cloud 1GB, Upstash Redis, Neon Postgres, Cloudflare R2, Grafana Cloud free.
- Supported inputs: text PDF, md/txt/docx/html, web URLs. No OCR.
- Chunks ~500 tokens with overlap, heading path kept as metadata. Rerank top 30 -> top 6.
- Models: weak = Groq Llama 8B; strong = Gemini Flash or Groq Llama 70B; embeddings = Gemini; rerank = Cohere free with cross-encoder fallback.
- Every LLM call has timeout, retry and provider fallback; retrieval-only degraded mode when quotas exhausted.
- Workspaces: `owner` | `demo`; every retrieval filters on workspace. Demo role is read-only.
- Dedupe by content hash (idempotent ingest).
- Workflow: one issue/branch/PR per task; branch names `feat/*|fix/*|chore/*`; Conventional Commits; squash merge into protected `main`; CI must pass. Each task below = one PR; the "Commit" step is on that task's branch.
- Commit trailer: `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`.

## Review Focus
1. Empty / whitespace-only / unparsable document -> status `failed` with reason, never crashes the worker (Task 3).
2. Re-uploading identical content -> no duplicate chunks, returns existing document (Task 3).
3. URL ingest of private/loopback addresses (SSRF), redirects to them, non-HTML or oversized responses -> rejected (Task 3).
4. Demo user trying to upload, delete, or retrieve owner docs -> 403 / empty results (Tasks 2, 5).
5. Query with zero hits, or all LLM providers down -> "no sources found" / retrieval-only answer, not a 500 (Tasks 5, 6, 7).

---

### Task 1: Repo bootstrap (`chore/repo-bootstrap`)

**Files:**
- Create: `README.md`, `CHANGELOG.md`, `.gitignore`, `.editorconfig`, `.github/CODEOWNERS`, `.github/pull_request_template.md`, `.github/ISSUE_TEMPLATE/feature.md`, `.github/workflows/ci.yml`, `apps/api/pyproject.toml`, `apps/api/app/__init__.py`, `apps/api/tests/test_smoke.py`, `infra/docker-compose.yml` (qdrant, redis, postgres), `.env.example`, `Makefile`
- Test: `apps/api/tests/test_smoke.py`

**Interfaces:**
- Produces: `make up|down|test|lint` targets; CI jobs `api-lint`, `api-test`, `web-lint`, `web-test`, `docker-build`; env var names in `.env.example` (`DATABASE_URL`, `REDIS_URL`, `QDRANT_URL`, `QDRANT_API_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY`, `COHERE_API_KEY`, `R2_*`, `OWNER_PASSWORD`, `JWT_SECRET`).

- [ ] **Step 1:** Write `test_smoke_imports` asserting `import app` succeeds. Run `pytest apps/api -q`; expect FAIL (no package).
- [ ] **Step 2:** Create pyproject (ruff, mypy strict, pytest config), `app/__init__.py`; test passes.
- [ ] **Step 3:** Add compose file; verify `docker compose -f infra/docker-compose.yml up -d` makes `localhost:6333`, `6379`, `5432` reachable.
- [ ] **Step 4:** Add CI workflow (api lint/test now; web jobs added in Task 8), PR/issue templates, CODEOWNERS.
- [ ] **Step 5:** Create GitHub repo, push `main`, enable branch protection (PR + status checks, squash only). Then commit the work on branch `chore/repo-bootstrap` via PR: `git commit -m "chore: bootstrap monorepo, CI and compose"`.

### Task 2: API core, DB, auth (`feat/api-core`)

**Files:**
- Create: `apps/api/app/{main.py,config.py,db.py,models.py,auth.py,deps.py}`, `apps/api/app/routers/{health.py,auth.py}`, `apps/api/alembic/` + first migration, `apps/api/tests/{conftest.py,test_health.py,test_auth.py}`

**Interfaces:**
- Produces:
  - `Settings` (pydantic-settings) in `config.py`, `get_settings() -> Settings`.
  - `models.Document(id: uuid, workspace: str, title: str, source_type: str, source_uri: str|None, content_hash: str, status: Literal["pending","processing","ready","failed"], error: str|None, created_at)`; `ChatSession`, `Message`, `RouteLog(id, message_id, tier, score, model, latency_ms, tokens_in, tokens_out, est_cost)`.
  - `auth.create_token(role: Literal["owner","demo"]) -> str`; `deps.get_principal() -> Principal(role, workspace)`; `deps.require_owner()` raises 403 for demo.
  - `GET /healthz` -> `{"status":"ok"}`; `POST /auth/login {password}` -> `{token}`; `POST /auth/demo` -> demo token.

- [ ] **Step 1:** Write tests: `test_healthz_ok`; `test_login_wrong_password_401`; `test_login_owner_returns_owner_token`; `test_demo_token_has_demo_workspace`; `test_require_owner_rejects_demo_403`. Run; expect FAIL.
- [ ] **Step 2:** Implement settings, SQLAlchemy base/session, models, JWT auth, deps, routers, Alembic migration (SQLite in tests via fixture override).
- [ ] **Step 3:** Run `pytest apps/api -q`; expect PASS. Run `alembic upgrade head` against compose Postgres; expect success.
- [ ] **Step 4:** Commit `feat: api core with db models and owner/demo auth`.

### Task 3: Ingestion pipeline (`feat/ingestion-pipeline`)

**Files:**
- Create: `apps/api/app/ingest/{parsers.py,chunker.py,fetch.py}`, `apps/api/app/storage.py`, `apps/api/app/worker/{celery_app.py,tasks.py}`, `apps/api/app/routers/documents.py`, `apps/api/tests/ingest/{test_parsers.py,test_chunker.py,test_fetch.py,test_documents_api.py}`, `apps/api/tests/fixtures/{sample.pdf,sample.docx,sample.md,sample.html}`

**Interfaces:**
- Consumes: Task 2 `Document`, `require_owner`.
- Produces:
  - `parsers.parse(data: bytes, filename: str) -> ParsedDoc(title: str, sections: list[Section(heading_path: list[str], text: str)])`; raises `ParseError` on empty/unsupported.
  - `chunker.chunk(doc: ParsedDoc, max_tokens: int = 500, overlap: int = 50) -> list[Chunk(ord: int, text: str, heading_path: list[str])]`.
  - `fetch.fetch_url(url: str, max_bytes: int = 10_000_000) -> tuple[bytes, str]`; raises `UnsafeURL` for non-http(s), private/loopback/link-local IPs (checked after DNS and on every redirect), non-HTML/PDF content types, or oversize.
  - `storage.ObjectStore.put(key: str, data: bytes) -> None`, `.get(key) -> bytes` (R2 via boto3; local-dir implementation for tests).
  - Celery task `ingest_document(document_id: str) -> None` (retries with backoff, sets `status`/`error`).
  - `POST /documents` (file upload), `POST /documents/url {url}`, `GET /documents`, `GET /documents/{id}`, `DELETE /documents/{id}`; owner only for writes.

- [ ] **Step 1:** Write tests: `test_parse_pdf_extracts_text`, `test_parse_docx_headings_become_heading_path`, `test_parse_md_and_html`, `test_parse_empty_raises_parse_error` (whitespace-only), `test_chunker_respects_max_tokens_and_overlap`, `test_chunker_keeps_heading_path`, `test_fetch_rejects_loopback_private_and_redirect_to_private`, `test_fetch_rejects_oversize_and_non_html`, `test_upload_same_bytes_twice_returns_same_document_id`, `test_empty_upload_marks_failed_with_reason`, `test_demo_cannot_upload_403`. Run; expect FAIL.
- [ ] **Step 2:** Implement parsers (PyMuPDF, python-docx, trafilatura, markdown/txt), token-aware chunker, safe fetcher, object store, content-hash dedupe, task and API.
- [ ] **Step 3:** Run `pytest apps/api/tests/ingest -q`; expect PASS. Task embedding/upsert is a stub hook until Task 4.
- [ ] **Step 4:** Commit `feat: document ingestion pipeline with safe URL fetch`.

### Task 4: Embeddings and vector store (`feat/vector-store`)

**Files:**
- Create: `apps/api/app/{embeddings.py,sparse.py,vectorstore.py}`, `apps/api/tests/{test_embeddings.py,test_vectorstore.py}`; Modify: `worker/tasks.py` (wire embed + upsert)

**Interfaces:**
- Consumes: Task 3 `Chunk`, `ingest_document`.
- Produces:
  - `Embedder.embed_documents(texts: list[str]) -> list[list[float]]` (batched, retried), `Embedder.embed_query(text: str) -> list[float]`; `FakeEmbedder` for tests.
  - `sparse.encode(text: str) -> SparseVec(indices: list[int], values: list[float])` (BM25-style).
  - `VectorStore.ensure_collection()`, `.upsert(workspace: str, doc_id: str, chunks: list[Chunk], dense: list[list[float]], sparse: list[SparseVec]) -> None`, `.delete_document(doc_id: str)`, `.search(dense: list[float], sparse: SparseVec, workspace: str, limit: int = 30) -> list[Hit(chunk_id: str, doc_id: str, text: str, heading_path: list[str], score: float)]`.

- [ ] **Step 1:** Write tests against Qdrant in `:memory:` mode: `test_upsert_then_search_returns_chunk`, `test_search_filters_by_workspace` (demo query never returns owner chunk), `test_delete_document_removes_chunks`, `test_upsert_same_doc_twice_no_duplicates`, `test_embedder_batches_and_retries_on_429`. Run; expect FAIL.
- [ ] **Step 2:** Implement embedder (Gemini), sparse encoder, Qdrant dense+sparse collection with workspace payload index.
- [ ] **Step 3:** Wire task: parse -> chunk -> embed -> upsert -> `status="ready"`. Add test `test_ingest_task_marks_ready` with fakes. Run all; expect PASS.
- [ ] **Step 4:** Commit `feat: gemini embeddings and qdrant hybrid store`.

### Task 5: Retrieval and rerank (`feat/retrieval-rerank`)

**Files:**
- Create: `apps/api/app/{retrieval.py,rerank.py}`, `apps/api/tests/{test_retrieval.py,test_rerank.py}`

**Interfaces:**
- Consumes: `VectorStore.search`, `Embedder`, `sparse.encode`.
- Produces: `Retriever.retrieve(query: str, history: list[Message], workspace: str) -> list[Hit]` (rewrites query with history via weak model, hybrid search top 30, rerank to 6); `Reranker.rerank(query: str, hits: list[Hit], top_k: int = 6) -> list[Hit]` with Cohere primary and local cross-encoder fallback.

- [ ] **Step 1:** Write tests: `test_retrieve_returns_at_most_6`, `test_retrieve_no_hits_returns_empty_list`, `test_rerank_orders_by_relevance_fake_scorer`, `test_rerank_falls_back_when_cohere_errors`, `test_retrieve_respects_workspace`. Run; expect FAIL.
- [ ] **Step 2:** Implement retriever and reranker; skip rewrite when history is empty.
- [ ] **Step 3:** Run tests; expect PASS.
- [ ] **Step 4:** Commit `feat: hybrid retrieval with reranker fallback`.

### Task 6: LLM client and RouteLLM routing (`feat/llm-routing`)

**Files:**
- Create: `apps/api/app/{llm.py,routing.py,cost.py}`, `apps/api/tests/{test_llm.py,test_routing.py}`

**Interfaces:**
- Produces:
  - `Route(tier: Literal["weak","strong"], score: float, reason: str)`; `Router.route(query: str, hits: list[Hit]) -> Route` (RouteLLM pretrained router with threshold from settings `ROUTER_THRESHOLD`; heuristic fallback on router error: long query, multi-part, or code/math keywords -> strong).
  - `LLMClient.stream(tier: str, messages: list[dict]) -> AsyncIterator[str]` with per-call timeout, retries, tier fallback chain (strong: Gemini Flash -> Groq 70B -> weak; weak: Groq 8B -> Gemini Flash-Lite); raises `AllProvidersDown`.
  - `cost.estimate(model: str, tokens_in: int, tokens_out: int) -> float`.

- [ ] **Step 1:** Write tests: `test_router_easy_query_weak`, `test_router_hard_query_strong`, `test_router_error_uses_heuristic`, `test_llm_falls_back_on_timeout`, `test_llm_falls_back_on_429`, `test_llm_all_down_raises_all_providers_down`, `test_cost_estimate_nonnegative`. Run; expect FAIL.
- [ ] **Step 2:** Implement via LiteLLM with fake provider fixtures for tests.
- [ ] **Step 3:** Run tests; expect PASS.
- [ ] **Step 4:** Commit `feat: routellm router and resilient llm client`.

### Task 7: Chat streaming (`feat/chat-streaming`)

**Files:**
- Create: `apps/api/app/routers/chat.py`, `apps/api/app/answering.py`, `apps/api/tests/test_chat.py`

**Interfaces:**
- Consumes: `Retriever`, `Router`, `LLMClient`, `RouteLog`.
- Produces: `POST /chat/stream {session_id?, message}` SSE events `route {tier,model}`, `token {text}`, `citations [{doc_id,title,chunk_id,heading_path,snippet}]`, `done {message_id}`, `error {code}`; `GET /chat/sessions`, `GET /chat/sessions/{id}`. `answering.build_prompt(query, hits, history) -> list[dict]` instructs inline `[n]` citations. Writes a `RouteLog` per answer.

- [ ] **Step 1:** Write tests: `test_stream_emits_route_tokens_citations_done_in_order`, `test_no_hits_returns_no_sources_message_without_llm_call`, `test_all_providers_down_returns_retrieval_only_answer_with_citations`, `test_route_log_written`, `test_demo_workspace_isolated`. Run; expect FAIL.
- [ ] **Step 2:** Implement endpoint and persistence.
- [ ] **Step 3:** Run tests; expect PASS.
- [ ] **Step 4:** Commit `feat: sse chat with citations and degraded mode`.

### Task 8: Web app shell and chat UI (`feat/web-chat-ui`)

**Files:**
- Create: `apps/web/` (Next.js App Router, TS), `app/{layout.tsx,page.tsx,login/page.tsx}`, `components/{ChatPanel.tsx,CitationList.tsx,SourceDrawer.tsx}`, `lib/{api.ts,sse.ts,auth.ts}`, `tests/{sse.test.ts,ChatPanel.test.tsx}`; Modify: `.github/workflows/ci.yml` (web jobs)

**Interfaces:**
- Consumes: Task 7 SSE contract.
- Produces: `streamChat(message: string, sessionId?: string, onEvent: (e: ChatEvent) => void): Promise<void>`; `ChatEvent` union mirroring SSE events; owner login and "Try demo" flows storing token.

- [ ] **Step 1:** Write vitest tests: `parses_split_sse_chunks_into_events`, `ChatPanel_renders_tokens_incrementally`, `CitationList_opens_source_drawer_on_click`, `ChatPanel_shows_error_state_on_error_event`. Run; expect FAIL.
- [ ] **Step 2:** Implement UI, loading/cold-start state.
- [ ] **Step 3:** Run `npm test`, `npm run lint`, `tsc --noEmit`; expect PASS.
- [ ] **Step 4:** Commit `feat: next.js chat ui with streaming and citations`.

### Task 9: Library and demo mode (`feat/web-library`, `feat/demo-mode`)

**Files:**
- Create: `apps/web/app/library/page.tsx`, `components/{UploadForm.tsx,DocumentTable.tsx}`, `apps/api/scripts/seed_demo.py`, `docs/demo-corpus/` (public-domain sample docs), tests for each component

**Interfaces:**
- Consumes: Task 3 documents API.
- Produces: library UI with upload, URL ingest, status polling; `seed_demo.py` ingests `docs/demo-corpus` into workspace `demo` idempotently; demo users see library read-only (upload controls hidden, API enforces 403).

- [ ] **Step 1:** Write tests: `DocumentTable_polls_until_ready`, `UploadForm_hidden_for_demo_role`, `seed_demo_is_idempotent` (run twice, same doc count). Run; expect FAIL.
- [ ] **Step 2:** Implement; run tests; expect PASS.
- [ ] **Step 3:** Commit `feat: document library and seeded demo workspace`.

### Task 10: Eval harness (`feat/eval-harness`)

**Files:**
- Create: `apps/api/eval/{golden.jsonl,run_eval.py}`, `apps/api/tests/test_eval_metrics.py`

**Interfaces:**
- Produces: `hit_rate_at_k(results, k) -> float`, `mrr(results) -> float`, `router_savings(logs) -> {"cost_saved_pct": float, "strong_share": float}`; `python -m eval.run_eval --min-hit-rate 0.7` exits nonzero below threshold (CI smoke gate against demo corpus).

- [ ] **Step 1:** Write tests with known rankings: `test_hit_rate_at_k`, `test_mrr_known_values`, `test_router_savings_all_weak_vs_all_strong_baseline`. Run; expect FAIL.
- [ ] **Step 2:** Implement metrics and runner; author >=30 golden Q/A over the demo corpus.
- [ ] **Step 3:** Run tests; expect PASS. Add CI step.
- [ ] **Step 4:** Commit `feat: retrieval and router evaluation harness`.

### Task 11: Hardening (`feat/hardening`)

**Files:**
- Create: `apps/api/app/{ratelimit.py,cache.py}`, `apps/api/tests/{test_ratelimit.py,test_cache.py}`; Modify: `routers/chat.py`, `routers/auth.py`

**Interfaces:**
- Produces: `RateLimiter.check(key: str, limit: int, window_s: int) -> bool` (Redis, fails open when Redis down); `Cache.get/set(key, value, ttl_s)` for query embeddings; Celery configured for low-frequency broker polling; `/healthz/deep` reporting Qdrant/Redis/Postgres status; GitHub Actions keep-alive cron pinging the Space.

- [ ] **Step 1:** Write tests: `test_ratelimit_blocks_after_limit`, `test_ratelimit_fails_open_when_redis_down`, `test_cache_roundtrip_and_ttl`, `test_deep_health_reports_down_dependency`. Run; expect FAIL.
- [ ] **Step 2:** Implement; apply limiter to login, demo, chat. Run tests; expect PASS.
- [ ] **Step 3:** Commit `feat: rate limiting, caching and deep health`.

### Task 12: OpenTelemetry (`feat/otel-instrumentation`)

**Files:**
- Create: `apps/api/app/telemetry.py`, `apps/api/tests/test_telemetry.py`, `apps/web/instrumentation.ts`; Modify: `main.py`, `worker/celery_app.py`, `answering.py`

**Interfaces:**
- Produces: `setup_telemetry(service_name: str) -> None` (OTLP exporter from env); spans `rag.rewrite|retrieve|rerank|route|generate`; trace context propagated through Celery headers; JSON logs include `trace_id`.

- [ ] **Step 1:** Write tests with in-memory exporter: `test_chat_request_emits_all_rag_stage_spans`, `test_celery_task_span_is_child_of_request_trace`, `test_log_records_include_trace_id`. Run; expect FAIL.
- [ ] **Step 2:** Implement; run tests; expect PASS.
- [ ] **Step 3:** Commit `feat: opentelemetry tracing across api, worker and web`.

### Task 13: Prometheus metrics (`feat/prometheus-metrics`)

**Files:**
- Create: `apps/api/app/metrics.py`, `apps/api/tests/test_metrics.py`

**Interfaces:**
- Produces: `/metrics` exposing `http_requests_total`, `http_request_duration_seconds`, `rag_stage_duration_seconds{stage}`, `route_decisions_total{tier}`, `llm_tokens_total{model,direction}`, `llm_cost_usd_total`, `llm_errors_total{provider}`, `llm_fallbacks_total`, `ingest_duration_seconds`, `ingest_failures_total`, `queue_depth`, `cache_hits_total`.

- [ ] **Step 1:** Write tests: `test_metrics_endpoint_exposes_expected_names`, `test_chat_increments_route_decisions`, `test_failed_ingest_increments_failures`. Run; expect FAIL.
- [ ] **Step 2:** Implement; run tests; expect PASS.
- [ ] **Step 3:** Commit `feat: prometheus metrics`.

### Task 14: Grafana dashboards, alerts, SLOs, runbooks (`feat/grafana-dashboards-alerts`, `chore/runbooks-slos`)

**Files:**
- Create: `infra/otel-collector.yaml`, `infra/prometheus.yml`, `infra/grafana/dashboards/{overview,rag-pipeline,routing-cost,ingest}.json`, `infra/grafana/alerts.yaml`, `docs/slos.md`, `docs/runbooks/*.md`, `docs/postmortem-template.md`, `docs/incidents/.gitkeep`; Modify: `infra/docker-compose.yml` (prometheus, grafana, otel-collector, tempo, loki)

**Interfaces:**
- Consumes: Task 12/13 telemetry names.
- Produces: SLOs (availability 99%, p95 answer latency, ingest success rate) with burn-rate alerts; one runbook per alert.

- [ ] **Step 1:** Add a CI check script `infra/validate.sh` that fails if any alert in `alerts.yaml` lacks a matching `docs/runbooks/<alert>.md` and if dashboard JSON is invalid. Run; expect FAIL.
- [ ] **Step 2:** Author dashboards, alerts, SLO doc, runbooks; run validation; expect PASS.
- [ ] **Step 3:** Verify locally: `make up-obs`, run a chat, confirm traces in Tempo and metrics in Grafana.
- [ ] **Step 4:** Commit `feat: grafana dashboards, slo alerts and runbooks`.

### Task 15: Dashboard UI (`feat/web-dashboard`)

**Files:**
- Create: `apps/web/app/dashboard/page.tsx`, `apps/api/app/routers/admin.py`, tests

**Interfaces:**
- Produces: `GET /admin/routing-stats` -> `{strong_share, cost_saved_pct, p95_latency_ms, by_day: [...]}` (owner and demo read-only); page charting them.

- [ ] **Step 1:** Write tests: `test_routing_stats_aggregates_route_logs`, `Dashboard_renders_stats`. Run; expect FAIL.
- [ ] **Step 2:** Implement; run tests; expect PASS.
- [ ] **Step 3:** Commit `feat: routing stats dashboard`.

### Task 16: Deployment (`chore/deploy`)

**Files:**
- Create: `apps/api/Dockerfile`, `infra/supervisord.conf`, `.github/workflows/deploy.yml`, `docs/deploy.md`; Modify: `README.md` (architecture diagram, eval metrics, demo link)

**Interfaces:**
- Produces: HF Space container running uvicorn + celery worker under supervisord; Vercel project for `apps/web`; secrets documented in `docs/deploy.md`; CD deploys on merge to `main`/tag.

- [ ] **Step 1:** Verify `docker build` and `docker run` locally; `curl localhost:7860/healthz` returns ok and worker log shows ready.
- [ ] **Step 2:** Provision Neon, Qdrant Cloud, Upstash, R2, Grafana Cloud, HF Space, Vercel (manual; record steps in `docs/deploy.md`). Run `alembic upgrade head` and `seed_demo.py` against production.
- [ ] **Step 3:** Smoke test deployed URL: demo login, ask a question, see cited streamed answer and a row in the dashboard.
- [ ] **Step 4:** Commit `chore: deployment pipeline and docs`.

### Task 17: Load tests and chaos (`feat/load-tests`, `feat/chaos-scenarios`)

**Files:**
- Create: `loadtest/locustfile.py`, `loadtest/chaos/{kill_qdrant.sh,kill_redis.sh,llm_429.py}`, `docs/gameday-01.md`; `.github/workflows/nightly-load.yml`

**Interfaces:**
- Produces: Locust users `BrowseUser`, `ChatUser`, `UploaderUser` with think times; chaos toggle `CHAOS_LLM_FAIL_RATE` honoured by `LLMClient`; game-day doc listing each scenario, expected alert, observed behaviour, postmortem link.

- [ ] **Step 1:** Write test `test_llm_chaos_rate_forces_failures_and_fallback` in `test_llm.py`. Run; expect FAIL; implement toggle; expect PASS.
- [ ] **Step 2:** Write locustfile; run small headless load locally (`locust --headless -u 20 -r 2 -t 2m`); expect error rate < 1%.
- [ ] **Step 3:** Run each chaos scenario against the compose stack; confirm the matching alert fires and the runbook resolves it; write postmortems under `docs/incidents/`.
- [ ] **Step 4:** Commit `feat: load tests and chaos game-day scenarios`.

---

## Self-Review Notes
- Spec coverage: sections 3->T3/T4, 4->T5-T7, 5->T8/T9/T15, 6->T2 (+T5/T7 isolation), 7->T12-T14, 8->T10/T17, 9->T1 + global constraints, 11 sequence mapped one-to-one (bootstrap..chaos), 12 risks->T11/T16.
- Type consistency: `Hit`, `Chunk`, `SparseVec`, `Route`, `Principal` are defined once (T3/T4/T6/T2) and reused unchanged.
- Cross-task stub: T3's embedding step is a stub completed in T4 (noted in T3 Step 3).
