# SLOIngestBurnTicket

Severity: **ticket**. SLO: ingest success, 99% of finished ingestions end `ready` over 30
days, not counting unparseable uploads (`docs/slos.md`).

## Symptom

More than 1% of finished ingestions failed over 3 days (and over the last 6 hours),
`parse_error` not counted.

## Impact

Some uploads quietly end in `failed`. Each one is a document missing from search.

## Dashboards and queries

- **CiteRoute / Ingestion** with a 7-day range: "Failures by reason", "Success (time
  range)".
- ```promql
  sum by (reason) (increase(ingest_failures_total{job="docairag"}[3d]))
  ```
- `slo:ingest_errors:ratio_rate3d`.

## Likely causes

1. Intermittent embedding quota exhaustion that outlasts the retry backoff
   (`retries_exhausted`).
2. A class of documents that triggers a store or embedding error (very long chunks,
   unusual characters).
3. Occasional `missing_original` from a race between delete and ingest.

## Diagnosis

1. Use the failures-by-reason query, then list the failed documents with
   `GET /documents` (status `failed`, `error` field) to look for a common file type or
   size.
2. Tempo: `{ resource.service.name = "docairag-worker" && status = error }` over 3 days.
   Compare the failing calls.
3. Check the Gemini quota graphs for daily exhaustion times.

## Mitigation

- Quota: spread bulk uploads over time, or lower the batch size.
- Document-specific failures: reproduce the failure with the document in a test (see
  `apps/api/tests/ingest`) and fix the parser, chunker or embedding batch handling.
- Re-upload the affected documents once fixed.

## Escalation

None (ticket). If `SLOIngestBurnPage` fires, follow that runbook instead.

## Record

GitHub issue labelled `incident`: the reasons, the affected file types, the fix PR, and
whether the documents were re-ingested.
