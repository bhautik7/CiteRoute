# LLMCircuitOpen

Severity: **ticket**.

## Symptom

One provider's circuit breaker (`llm_circuit_open{provider}`) was open more than half of
the last 15 minutes. After `LLM_BREAKER_FAILURE_THRESHOLD` (2) consecutive failures, the
breaker opens for `LLM_BREAKER_COOLDOWN_SECONDS` (30 s; 600 s after an auth error), then
lets one probe through. While the provider stays broken, it re-opens on every probe.

## Impact

Calls skip that provider and go to the next target in the chain, so answers come from
another model, often with a slower first token. Quality and latency degrade, but users
still get generated answers. If the other provider also fails, `LLMAllProvidersDown`
pages.

## Dashboards and queries

- **CiteRoute / Routing and cost**: "Circuit breaker state", "LLM errors / min by
  provider and kind", "Fallbacks / min by tier", and tokens by model (which models are
  serving now).
- ```promql
  sum by (kind) (increase(llm_errors_total{job="docairag",provider="<provider>"}[30m]))
  ```
- The gauge describes the API process that answered the scrape (one uvicorn worker).

## Likely causes

1. The provider's free-tier quota is exhausted (`rate_limited`).
2. A provider outage or elevated error rate (`server_error`, `timeout`).
3. Auth trouble with that provider's key only (`auth`).
4. A model id configured for that provider was deprecated (`client_error`).

## Diagnosis

1. Use the error-kind query for that provider.
2. Tempo: `{ name = "rag.generate" && span.rag.model != "" }` around the incident. Check
   which model actually served (`rag.model`) and the failed httpx attempts before it.
3. The provider's status page and quota console.

## Mitigation

- **Quota**: wait for the reset, or move the provider down the chain by changing the
  chain models, then restart.
- **Key**: rotate the key and restart.
- **Deprecated model**: update `GEMINI_*_MODEL` / `GROQ_*_MODEL` and the price table in
  `app/cost.py`.
- Otherwise no action is needed: the breaker and the fallback are working as designed.
  Watch for `LLMAllProvidersDown`.

## Escalation

None (ticket). It becomes a page through `LLMAllProvidersDown` if the remaining provider
fails too.

## Record

GitHub issue labelled `incident`: the provider, the error kind, how long the breaker
flapped, and the fallback share during that time (Routing and cost, "Fallbacks / min").
