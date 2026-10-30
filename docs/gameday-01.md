# Game day 01 (2026-10-30)

**Exercise, not an outage.** Faults were injected on purpose into the local production
stack (`docairag-prod`: the production image plus compose Postgres/Redis/Qdrant, real
Gemini/Groq free-tier keys) with the scripts in `loadtest/chaos/` (see
`loadtest/README.md`). No real users were affected.

## Method and limits

- Observation: `loadtest/chaos/probe.py` (deep health, a few chats as a fresh demo
  visitor, the alert-relevant `/metrics` series) and the API logs.
- **Alerts were not observed firing.** The observability profile (`make up-obs`) was not
  running; each alert was judged by evaluating its expression in
  `infra/grafana/alerts.yaml` against the scraped values. "Would fire" below means the
  expression was true at the scrape and the condition would last past its `for:` if the
  fault stayed in place. That is reasoning, not an observed notification.
- Chat volume was kept to 2-4 questions per scenario to respect free-tier quotas.

## Baseline load (no faults)

`locust -u 10 -r 2 -t 90s` with weights 6/2/1 (Browse/Chat/Upload), from the same host:

| Measure | Result |
| --- | --- |
| Requests (real endpoints) | 164, **0 failed (0.00%)** |
| Chat streams | 15, all answered by a model (0 sources-only, 0 rate-limited) |
| TTFT (client) | p50 1.1 s, **p95 8.5 s** (n=15; 3 of 15 above 5 s) |
| Ingest upload to ready | 2.0-4.3 s (n=3), all deleted afterwards |
| Non-chat endpoints | p95 under 60 ms, except one upload at 300 ms |
| Provider errors seen (`llm_errors_total`) | groq `rate_limited` x7, gemini `server_error` x1 and `timeout` x1; all absorbed by fallbacks |

Finding: the error rate passes the 1% gate, but TTFT p95 was above the 5 s SLO
threshold even at this tiny load. The slow answers coincide with Groq 429s and a Gemini
timeout: the fallback chain works, but waiting out a first-token timeout or a retry
before falling back costs seconds. n=15 is too small to call an SLO breach; it says the
latency budget has little headroom on free tiers.

## Scenarios

| # | Injection | Expected alert / runbook | Observed behaviour | Alert verdict | Gaps / follow-ups | Postmortem |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | `kill_qdrant.sh down` (Qdrant stopped ~2 min) | none specific; hoped for `SLOAvailabilityBurn*` | `/healthz/deep` HTTP 200 `degraded` (qdrant `down`). Every chat: HTTP 200 then `error {code: retrieval_failed}`, no `done`. Uploads not tested. Recovered on restore with no action. | **Would not fire** (before the fix): no 5xx (the SSE stream had already answered 200), no metric counted the failure, deep health is not scraped. | Fixed: retrieval failures now count `rag_degraded_total{reason="retrieval_failed"}`, so `RAGDegradedAnswersHigh` fires (runbook updated). Open: no dependency-health metric/alert for Qdrant. | [qdrant](incidents/2026-10-30-gameday-qdrant-down.md) |
| 2 | `kill_redis.sh down` (Redis stopped ~2 min) | none specific (by design: fail open) | Chat kept working: rate limiter and query-embedding cache failed open (`redis unavailable ... failing open for 30s`). `/healthz/deep` showed `redis: ok` for its cache TTL, then `degraded`. Upload: **HTTP 202 with status `failed`, error "Could not queue ingestion"**. Celery worker lost its broker and reconnected after restore. `queue_depth` kept reporting its last value (0). | **Would not fire**: no 5xx, no ingest-failure metric for the queueing error, `IngestQueueStuck` reads a stale 0. Rate limiting was silently off. | No alert for Redis down; queue-enqueue failures invisible to the ingest SLO; stale `queue_depth`; limiter fail-open unmetered. | [redis](incidents/2026-10-30-gameday-redis-down.md) |
| 3 | `llm_429.py --rate 1.0` | `LLMAllProvidersDown` (page), `LLMCircuitOpen`, `RAGDegradedAnswersHigh`; runbook `llm-all-providers-down.md` | 4/4 chats answered sources-only (`route none/retrieval-only`, `done`), no errors. `llm_errors_total{kind="chaos"}` 4 per provider, never `server_error`; both circuits open. Sources-only answers did not observe `chat_ttft_seconds` (latency SLO not polluted). | `LLMAllProvidersDown` **would fire** (degraded increase 4 >= 3 and every circuit open; needs 2 min). `RAGDegradedAnswersHigh` needs >= 5 chats in 15 min (had 4). `LLMCircuitOpen` needs open > half of 15 min. | Runbook already lists `kind="chaos"` as a cause. Gap: no alert says "chaos left on in production"; an alert on `llm_errors_total{kind="chaos"} > 0` would be cheap. | [llm](incidents/2026-10-30-gameday-llm-chaos.md) |
| 4 | `llm_429.py --rate 0.5` | `LLMCircuitOpen` / `RAGDegradedAnswersHigh` only if sustained | 1 of 4 chats sources-only, 3 answered by the weak Groq model after retries/fallback; circuits closed at the end. | Nothing would fire at 4 chats (thresholds need volume and duration), which is the intended behaviour for a partial outage. | The weak chain has only two targets, so at 50% failure about 1 in 4-16 weak questions degrade; the strong chain has four. Accepted by design; documented. | [llm](incidents/2026-10-30-gameday-llm-chaos.md) |

All scenarios were restored (`restore` / `--restore`); `/healthz/deep` reported every
dependency `ok` and the API ran without `CHAOS_LLM_FAIL_RATE` at the end.

## Follow-ups

1. Export dependency health as a metric (e.g. `dependency_up{dependency}` from the deep
   health checks) and alert on Qdrant/Redis down for 5 min (detect).
2. Count enqueue failures (`Could not queue ingestion`) in `ingest_failures_total` (or
   return 503 on upload) so the ingest SLO sees a Redis/broker outage (detect).
3. Make `queue_depth` absent or NaN when Redis cannot be read, instead of the last value
   (detect).
4. Count limiter fail-open decisions (`rate_limit_fail_open_total`) so "rate limiting is
   off" is visible (detect).
5. Alert (ticket) on `increase(llm_errors_total{kind="chaos"}[10m]) > 0` in production
   (process).
6. Investigate free-tier TTFT p95: shorter first-token timeout for the first target, or
   skip a provider for a Retry-After window after a 429 (mitigate).
7. Run the next game day with `make up-obs` up so alerts are observed, not inferred
   (process).
