# SLOLatencyBurnTicket

Severity: **ticket**. SLO: answer latency, 95% of chat answers show the first token within
5 s over 30 days (`docs/slos.md`).

## Symptom

More than 5% of chat answers took longer than 5 s to the first token over 3 days (and
over the last 6 hours). Latency has drifted above the objective without an acute event.

## Impact

Answers feel sluggish more often than the SLO allows. If it continues, the 30-day SLO is
missed.

## Dashboards and queries

- **CiteRoute / RAG pipeline** with a 7-day range: "Stage latency p95", "Time to first
  token by tier".
- **CiteRoute / Routing and cost**: tier split and fallbacks over the same range.
- Slow share by tier over 3 days:
  ```promql
  1 - sum by (tier) (increase(chat_ttft_seconds_bucket{job="docairag",le="5.0"}[3d]))
    / sum by (tier) (increase(chat_ttft_seconds_count{job="docairag"}[3d]))
  ```

## Likely causes

1. A provider or model got slower (a model version change on the provider's side, or
   free-tier deprioritisation).
2. The corpus grew: larger candidate sets make rerank and prompt building slower, and
   longer prompts raise the time to first token.
3. More strong-tier routing.
4. The 5 s target is too tight for the free tiers. This is a planning estimate; see
   "Why 5 s" in `docs/slos.md`.

## Diagnosis

1. Use the slow-share-by-tier query to tell a strong-tier problem from a weak-tier one.
2. Compare the stage p95 week over week.
3. In Tempo, compare `span.rag.first_token_ms` and `span.rag.tokens_in` on slow
   `rag.generate` spans with fast ones. Large prompts point at context size.
4. `RETRIEVAL_CANDIDATES` and `RETRIEVAL_TOP_K` values against corpus growth.

## Mitigation

- Tune `RETRIEVAL_CANDIDATES`, `RETRIEVAL_TOP_K` or `LLM_MAX_OUTPUT_TOKENS` (check the
  eval gate after any change).
- Re-order the provider chains to put the faster provider first for the affected tier.
- If the data shows 5 s is not achievable on free tiers, propose a new target in
  `docs/slos.md` with the measured p95. Do not quietly loosen the alert.

## Escalation

None (ticket). If `SLOLatencyBurnPage` fires, follow that runbook instead.

## Record

GitHub issue labelled `incident`: the slow tier and stage, the trend graph, the change
made and its effect a week later.
