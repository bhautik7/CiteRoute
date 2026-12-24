# SLOLatencyBurnPage

Severity: **page**. SLO: answer latency, 95% of chat answers show the first token within
5 s over 30 days (`docs/slos.md`).

## Symptom

More than 72% of chat answers took longer than 5 s to the first token over 1 hour (and
over the last 5 minutes), or more than 30% over 6 hours (and over the last 30 minutes).
`chat_ttft_seconds` measures from request start to the first model token, including
retrieval and routing.

## Impact

Users wait several seconds on a blank answer, and many give up or retry, which adds
load. The answers are still correct, but the product feels broken.

## Dashboards and queries

- **CiteRoute / RAG pipeline**: "Stage latency p95" (which stage grew), "Time to first
  token by tier", the TTFT heatmap and the retrieve/rerank/generate heatmaps.
- **CiteRoute / Routing and cost**: "LLM errors / min", "Fallbacks / min by tier",
  "Circuit breaker state". Fallbacks add a full extra attempt to the TTFT.
- Stage p95 now:
  ```promql
  histogram_quantile(0.95, sum by (le, stage) (rate(rag_stage_duration_seconds_bucket{job="docairag"}[10m])))
  ```
- TTFT p95 by tier:
  ```promql
  histogram_quantile(0.95, sum by (le, tier) (rate(chat_ttft_seconds_bucket{job="docairag"}[10m])))
  ```

## Likely causes

1. **The primary LLM is slow or rate-limited**. A 429 or 5xx followed by a fallback means
   two time-to-first-token waits in a row. Check `llm_errors_total{kind="rate_limited"}`
   and `llm_fallbacks_total`.
2. **Retrieval is slow**: the Gemini embedding call, Qdrant free-tier latency, or the
   Cohere rerank call timing out and falling back to the local or lexical reranker.
3. **Query rewrite** (an LLM call for follow-up questions) is slow. `rag.rewrite` is
   inside `rag.retrieve`.
4. **The Space is CPU-starved** (concurrent ingestion in the same container, a local
   reranker model on the CPU).
5. The router sends most traffic to the strong tier (slower models) after a threshold
   change.

## Diagnosis

1. On "Stage latency p95", see which stage grew. `retrieve` includes `rewrite` and
   `rerank`. If only TTFT grew while the stages are flat, the time is in the model's
   first token.
2. Tempo, slow answers:
   `{ resource.service.name = "docairag-api" && name = "rag.generate" && span.rag.first_token_ms > 5000 }`.
   Open one: `rag.model` shows which target served it, and the child httpx spans show
   each provider attempt and its duration. Look for a failed attempt before the one that
   succeeded.
3. Slow retrieval: `{ name = "rag.retrieve" && duration > 2s }`, then expand
   `rag.rewrite` and `rag.rerank` (`rag.reranker` = cohere, local or lexical) and the httpx
   children (embedding, Qdrant, Cohere).
4. Compare the tier split on **Routing and cost** with the previous days.
5. Check the provider status pages (Google AI Studio, Groq, Cohere) and the quota
   dashboards for 429s.

## Mitigation

- **Provider slow or rate-limited**: change the chain order through the model settings
  (`GEMINI_STRONG_MODEL`, `GROQ_*_MODEL`), or lower `LLM_FIRST_TOKEN_TIMEOUT_SECONDS` so
  the client gives up on a slow target sooner, then redeploy. The breaker
  (`LLM_BREAKER_FAILURE_THRESHOLD`, `LLM_BREAKER_COOLDOWN_SECONDS`) already skips a failing
  provider.
- **Rerank slow**: unset `COHERE_API_KEY` temporarily (falls back to local or lexical
  rerank).
- **Too much strong-tier traffic**: raise `ROUTER_THRESHOLD` or
  `ROUTER_HEURISTIC_THRESHOLD`, after checking `make eval`.
- **CPU-starved**: pause bulk ingestion until it recovers.

## Escalation

Owner on-call. A provider-side slowdown cannot be fixed here: post a notice and declare a
SEV2 if most answers are over 10 s for more than 30 minutes; otherwise SEV3.

## Record

The time window, the slow stage, the provider and model involved, example trace ids, the
budget spent ("Latency budget left") and any setting changed. Write a postmortem if the
budget spent was over 20%.
