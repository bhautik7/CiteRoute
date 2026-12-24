# LLMAllProvidersDown

Severity: **page**.

## Symptom

At least 3 chat answers in 10 minutes were sources-only
(`rag_degraded_total{reason="all_providers_down"}`), or every provider's circuit breaker
is open (`llm_circuit_open == 1` for all providers).

## Impact

Chat still answers with HTTP 200, but with retrieved passages and citations instead of a
generated answer. The core feature of the product is gone. The availability SLO does not
see this, because the requests succeed, so this alert is the only page for it.

## Dashboards and queries

- **CiteRoute / Routing and cost**: "LLM errors / min by provider and kind", "Circuit
  breaker state", "Fallbacks / min by tier".
- **CiteRoute / RAG pipeline**: "Degraded answers by reason".
- Error kinds right now:
  ```promql
  sum by (provider, kind) (increase(llm_errors_total{job="docairag"}[10m]))
  ```

## Likely causes

By `kind` on `llm_errors_total`:

- `auth`: an API key was revoked, expired or rotated (`GEMINI_API_KEY`, `GROQ_API_KEY`).
  The breaker then stays open for `LLM_BREAKER_AUTH_COOLDOWN_SECONDS` (600 s).
- `rate_limited`: both free-tier quotas are exhausted (daily or per-minute limits).
- `server_error` / `timeout` / `transport`: provider outages, or network egress problems
  from the Space.
- `client_error` / `invalid_response`: a model id was removed or renamed, or the API
  changed.
- `chaos`: fault injection is on (`CHAOS_LLM_FAIL_RATE > 0`) in a non-test environment.

## Diagnosis

1. Use the error-kinds query. One kind across both providers points at a shared cause
   (egress, chaos setting); different kinds per provider point at independent problems.
2. Tempo: `{ resource.service.name = "docairag-api" && name = "rag.generate" && span.rag.outcome = "all_providers_down" }`
   finds the sources-only answers (error status, `error.type`, no `rag.model`). The httpx
   child spans show each provider attempt and its HTTP status.
3. Check the provider status pages (Google AI Studio / Gemini API, Groq) and the quota
   pages.
4. Make a direct call with the configured key from a trusted machine to tell an auth
   problem from an outage. Never paste keys into tickets or logs.

## Mitigation

- **Keys**: rotate them in the Space secrets and restart the Space (the client and its
  breakers are rebuilt on start).
- **Quota**: wait for the reset or switch to another free model through the
  `GEMINI_*_MODEL` / `GROQ_*_MODEL` settings, then restart.
- **Chaos**: set `CHAOS_LLM_FAIL_RATE=0` and restart.
- **Removed model**: update the model ids, and the price table in `app/cost.py` if a new
  model is used.
- Sources-only answers keep users informed in the meantime. A banner can say that
  generated answers are temporarily unavailable.

## Escalation

Owner on-call. SEV2 while it lasts (core feature down, product still reachable); SEV1 if
the API is down as well. Provider outages: follow the status page and record it.

## Record

The providers and error kinds, the time to recovery, the number of sources-only answers
(`increase(rag_degraded_total{reason="all_providers_down"}[<incident duration>])`), the
cause and the fix. If a third provider or a paid fallback would have prevented it, add
that as an action item.
