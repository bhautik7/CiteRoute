# SLOIngestBurnPage

Severity: **page**. SLO: ingest success, 99% of finished ingestions end `ready` over 30
days, not counting unparseable uploads (`docs/slos.md`).

## Symptom

More than 14.4% of finished ingestions failed over 1 hour (and over the last 5 minutes),
or more than 6% over 6 hours (and over the last 30 minutes), counting `missing_original`,
`embedding_rejected`, `store_misconfigured` and `retries_exhausted` but not `parse_error`.

## Impact

Uploaded documents end in `failed`, so they are missing from search and chat answers.
The owner's knowledge base is incomplete, and demo seeding may fail.

## Dashboards and queries

- **CiteRoute / Ingestion**: "Failures by reason", "Ingestion runs / min by outcome",
  "Success (time range)".
- Failures by reason:
  ```promql
  sum by (reason) (increase(ingest_failures_total{job="docairag"}[1h]))
  ```
- Retry churn (a run that will be retried): `sum(rate(ingest_duration_seconds_count{job="docairag",outcome="retry"}[15m]))`.

## Likely causes

By `reason`:

- `retries_exhausted`: a dependency kept failing for all four attempts. Usually the
  Gemini embedding API (quota or outage), Qdrant unreachable, or Postgres.
- `embedding_rejected`: Gemini rejects the input permanently (bad key, model removed,
  `EMBEDDING_MODEL` or `EMBEDDING_DIM` misconfigured).
- `store_misconfigured`: the Qdrant collection does not match (dimension mismatch after an
  embedding model change, wrong `QDRANT_COLLECTION`, invalid `QDRANT_API_KEY`).
- `missing_original`: the uploaded original is gone from object storage (R2 credentials
  rotated, bucket changed, lifecycle rule).

## Diagnosis

1. Read the `reason` split first: it maps directly to the cause list above.
2. Tempo, worker traces: `{ resource.service.name = "docairag-worker" && status = error }`.
   The ingestion task span is a child of the upload request's trace. Its httpx children
   show the failing call (Gemini embed, Qdrant upsert, R2 get).
3. Logs from the worker (`service=docairag-worker`, `level=ERROR`), for example
   "ingestion of <id> failed permanently: ...". The user-facing reason is also stored on
   the document (`GET /documents/{id}` returns `error`).
4. `/healthz/deep` for Qdrant and Postgres, and the provider dashboards (Gemini quota,
   Qdrant cluster, R2).

## Mitigation

- **Quota or outage**: wait for it to recover, then re-upload. Uploads are deduplicated
  by content hash, and re-uploading a failed document retries it (the same applies to
  `make seed-demo`).
- **Misconfiguration** (`embedding_rejected`, `store_misconfigured`): fix the setting or
  secret and redeploy. If the embedding dimension changed, recreate the collection and
  re-ingest.
- **`missing_original`**: restore the storage credentials or bucket. Originals that were
  deleted must be uploaded again.
- To pause ingestion while fixing, stop the worker program. Tasks wait in the queue, and
  `IngestQueueStuck` will fire, which is expected.

## Escalation

Owner on-call. Provider-side failures go to the provider's status page or support. SEV2
if no document can be ingested for more than 1 hour; otherwise SEV3.

## Record

The failure reasons and counts, the affected document ids (from `GET /documents`, status
`failed`), the cause, the fix, and whether the documents were re-ingested. Write a
postmortem if more than 20% of the budget was spent.
