# RAGDegradedAnswersHigh

Severity: **ticket**.

## Symptom

More than 10% of chat answers in the last 15 minutes were degraded, for 10 minutes, with
at least 5 answers. The `reason` label says which degradation:

- `all_providers_down`: sources-only answers, because every LLM target failed.
- `sparse_only`: the query embedding failed, so retrieval ran on BM25 (sparse) vectors
  only.
- `retrieval_failed`: retrieval itself failed (usually Qdrant unreachable); the chat
  stream answered HTTP 200 and then `error {code: retrieval_failed}`, so the 5xx
  availability SLO does not see it.

## Impact

- `all_providers_down`: users get passages without a generated answer. If it is
  sustained, `LLMAllProvidersDown` pages too.
- `sparse_only`: answers still come, but retrieval misses semantic matches (synonyms,
  paraphrases), so answer quality drops quietly. No other alert catches this.

## Dashboards and queries

- **CiteRoute / RAG pipeline**: "Degraded answers by reason", "Degraded share of chat
  answers", "Query-embedding cache hit ratio".
- ```promql
  sum by (reason) (increase(rag_degraded_total{job="docairag"}[15m]))
  ```
- For `sparse_only`, check the embedding path. A dense rerank flag of false in traces
  (`span.rag.rerank.dense = false`) marks requests without a query embedding.

## Likely causes

- `sparse_only`: the Gemini embedding API is rate-limited or down, `GEMINI_API_KEY` was
  rotated, `EMBEDDING_MODEL` is invalid, or there are network problems. The query
  embedding cache (Redis) only hides this for repeated questions.
- `all_providers_down`: see `llm-all-providers-down.md`.
- `retrieval_failed`: chat fails outright for everyone (no answer, no sources).

## Diagnosis

1. Split the share by `reason` with the query above.
2. `sparse_only`: Tempo
   `{ resource.service.name = "docairag-api" && name = "rag.rerank" && span.rag.rerank.dense = false }`.
   Open the parent `rag.retrieve` and look at the failed httpx call to the embedding
   endpoint (status 429, 5xx or timeout). In the logs, look for the embedding warning with
   the same `trace_id`.
3. Check ingestion too: if embeddings fail for queries, document ingestion is probably
   retrying or failing (`retries_exhausted`) as well. See the Ingestion dashboard.
4. Check the Gemini quota page and status.

## Mitigation

- Embedding quota: wait for the reset. Reduce embedding calls by keeping the query cache
  healthy (Redis up), and avoid bulk ingestion during peak use, since both share the
  quota.
- Key or model problems: fix the secret or `EMBEDDING_MODEL` (keep `EMBEDDING_DIM`
  matching the collection) and restart.
- `all_providers_down`: follow `llm-all-providers-down.md`.
- `retrieval_failed`: check `/healthz/deep` (qdrant `down`?) and the API logs
  (`retrieval failed (<ExceptionType>)`). Restore Qdrant (Qdrant Cloud console; locally
  `docker start` the qdrant container). Data lives in its volume; no re-ingestion is
  needed unless the collection is gone. Seen in game day 01
  (`docs/incidents/2026-10-30-gameday-qdrant-down.md`).

## Escalation

None (ticket) for `sparse_only`. For `all_providers_down`, the page from
`LLMAllProvidersDown` takes over.

## Record

GitHub issue labelled `incident`: the reason, the duration, the share of degraded
answers, the cause (quota, key, outage) and whether ingestion was affected too.
