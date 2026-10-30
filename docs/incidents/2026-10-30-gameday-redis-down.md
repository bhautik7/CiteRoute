# Postmortem: GAME DAY: Redis down hides failed uploads and turns rate limits off

> **GAME DAY exercise, not a real outage.** The fault was injected on purpose into the
> local production stack (`docs/gameday-01.md`, scenario 2). No users were affected.

| Field | Value |
| --- | --- |
| Date | 2026-10-30 |
| Severity | SEV3 (simulated: chat fine, ingestion impossible, limits off) |
| Status | reviewed; action items open |
| Duration | ~20:00 → ~20:02 UTC (approx.), ~2 min |
| Detected by | the exercise operator (no alert would have fired) |
| Author(s) | owner (game day) |

## Summary

With Redis stopped, chat kept working as designed: the rate limiter and the
query-embedding cache failed open. But a new upload returned HTTP 202 with status
`failed` ("Could not queue ingestion"), and nothing measured either that or the
limiter being off. Restarting Redis restored queueing; the worker reconnected by itself.

## Impact

- Users affected (simulated): the owner (uploads); demo visitors saw no difference.
- What they saw: the uploaded document listed as failed. Chat answered normally
  (2/2 probes, TTFT under 1 s thanks to cache misses being cheap at this volume).
- SLOs: none moved. The ingest SLI counts finished worker runs; this document never
  reached the worker.
- Abuse exposure: chat and demo-token rate limits were not enforced while Redis was down.
- Data: one probe document ended `failed` and was deleted afterwards.

## Timeline

| Time (UTC, approx.) | Event |
| --- | --- |
| 20:00 | `kill_redis.sh down`; log `redis unavailable (ConnectionError); failing open for 30s` |
| 20:00 | Celery worker: `Connection to broker lost`, retrying |
| 20:00 | `/healthz/deep` still `redis: ok` (cached result) |
| 20:01 | `/healthz/deep`: `degraded`, redis `down` |
| 20:01 | Upload: HTTP 202, status `failed`, "Could not queue ingestion" |
| 20:02 | `kill_redis.sh restore`; worker reconnected; deep health `ok` |

## Root cause

Redis is a soft dependency for the API (fail-open by design) but a hard one for
ingestion (Celery broker). The enqueue failure is handled by marking the document
failed, which is correct for the user but bypasses `ingest_failures_total`, so the
ingest SLO cannot see it. `queue_depth` keeps its last successful value when Redis
cannot be read, so `IngestQueueStuck` reads 0. The limiter's fail-open has no counter.

## Detection

- Time to detect: never, by alerts.
- What would have detected it: a dependency-health metric, an enqueue-failure counter,
  a fail-open counter.

## Response and recovery

Restart Redis. Documents that failed to queue must be uploaded again (dedupe allows
re-ingesting a `failed` document).

## What went well

- Chat degraded exactly as designed (fail-open, cache bypass), no 5xx.
- The worker recovered without a restart.

## What went badly

- Silent ingestion failure, stale queue gauge, invisible fail-open.
- Deep health lagged by its cache TTL, which could mislead a quick check.

## Where we got lucky

- It was a drill, and the outage was short enough that nobody abused the open limits.

## Action items

| # | Action | Type | Owner | Due | Issue |
| --- | --- | --- | --- | --- | --- |
| 1 | Count enqueue failures in `ingest_failures_total{reason="queue_unavailable"}` (or 503 the upload) | detect | owner | 2026-11-13 | to file |
| 2 | Drop `queue_depth` (absent) when Redis cannot be read | detect | owner | 2026-11-13 | to file |
| 3 | `rate_limit_fail_open_total` counter + ticket alert | detect | owner | 2026-11-13 | to file |
| 4 | `dependency_up{dependency="redis"}` + ticket alert (shared with the Qdrant item) | detect | owner | 2026-11-13 | to file |

## Lessons and follow-ups

"Fail open" needs a meter, or it is indistinguishable from "working".
