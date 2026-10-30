# Known gaps and follow-ups

Collected at the end of the first build (Tasks 1-17). None blocks local use; each is a candidate
for its own PR. Sources: the game-day (`docs/gameday-01.md`), the eval README section, and the
per-task reviews.

## Monitoring and resilience (from game day 01)
- **Redis down hides failures.** Uploads return 202 and then end `failed` ("Could not queue
  ingestion"); the ingest SLO cannot see this. Rate limiting and the embedding cache fail open
  silently, with no metric. `queue_depth` shows a stale 0. No alert fires.
- **Alerts never seen firing for real.** The observability stack was not running during the game
  day, so alert verdicts came from evaluating expressions by hand. Re-run with `make up-obs`.
  Burn-rate alerts, `LLMCircuitOpen`, `RAGDegradedAnswersHigh` and `IngestQueueStuck` are only
  covered by promtool unit tests.
- **No Postgres/Qdrant/Redis health alerts.** No metric exists for dependency health
  (`/healthz/deep` is not scraped).
- **Time to first token has little headroom.** p50 1.1s, p95 8.5s (n=15) against a 5s SLO target,
  which is an estimate. Recalibrate with the query in `docs/slos.md` after real traffic.
- **Worker metrics merge** (`PROMETHEUS_MULTIPROC_DIR`) was verified for ingest only.
- **Loki and web traces** were not verified end to end (the app sends no OTLP logs).

## Routing and retrieval quality
- **Router tuned in-sample.** The heuristic was recalibrated on the same 39 labelled questions it
  is scored on (100% agreement). Needs a held-out question set.
- **Eval is optimistic.** 11 docs, questions written from the docs, offline embedder. No `--live`
  numbers yet. The lexical reranker lowers hit@1 versus the fused order (0.872 without it).
- **HTML docs index as one chunk** with no heading paths (the parser does not split on headings).
- **`.txt` docs get filenames as titles.**
- **Model price table is estimated.** `cost.py` prices for `gemini-3.x` and `gpt-oss` are not
  verified; check before quoting cost-saved figures.
- **Provider model names churn.** Defaults were retired once already; they are overridable via
  `GEMINI_*_MODEL` / `GROQ_*_MODEL`. Consider a startup check that each configured model responds.
- **Circuit breaker is per provider, not per model.**

## Deployment (never exercised against real services)
- Deploy workflow never run against GitHub, Hugging Face or Vercel (HF push auth, runtime API
  fields, tag name via `workflow_run`, Vercel CLI path).
- `TRUSTED_PROXY_HOPS` for a Hugging Face Space is unknown (likely 1); until set, all visitors
  share one login rate-limit bucket.
- HF may not restart a container that exits on a crash loop (use Settings > Restart).
- `requirements.lock` was resolved on arm64 (CI's amd64 build covers it).
- Nightly load workflow runs only a keyless subset (no fake LLM/embedding mode exists).

## Product
- No chat-history UI (sessions are lost on reload; the `/chat/sessions` endpoints are unused).
- Library table has no chunk-count or size columns (the API does not return them).
- `messages.created_at` is not indexed (fine at demo scale).
- Fixed-window rate limit can admit up to 2x the limit around a window boundary.
- `/healthz/deep` timeouts bound the response, not a hung Postgres connect thread.
- Token is kept in `sessionStorage` (XSS could read it; mitigated by safe markdown, no raw HTML).
- Task 1 leftovers: CODEOWNERS handle is a guess, compose ports bind to all interfaces, Makefile
  `$(CURDIR)` quoting.
