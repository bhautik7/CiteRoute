# Postmortem: GAME DAY: Qdrant down makes chat fail silently

> **GAME DAY exercise, not a real outage.** The fault was injected on purpose into the
> local production stack (`docs/gameday-01.md`, scenario 1). No users were affected.

| Field | Value |
| --- | --- |
| Date | 2026-10-30 |
| Severity | SEV2 (simulated: every chat fails while the site stays up) |
| Status | reviewed; detection fix shipped with the game day, one action open |
| Duration | ~19:58 → ~20:00 UTC (approx.), ~2 min |
| Detected by | the exercise operator (no alert would have fired) |
| Author(s) | owner (game day) |

## Summary

Stopping Qdrant made every chat question fail with `error {code: retrieval_failed}`
inside an HTTP 200 SSE stream. Nothing in the metrics recorded it, so no alert would
have fired. Restarting Qdrant recovered chat with no other action.

## Impact

- Users affected (simulated): everyone who asked a question; 2 probe chats failed.
- What they saw: the chat error message, no answer and no sources.
- SLOs: none moved. The availability SLI counts 5xx only, and these streams were 200.
- Data: none lost. Documents in Postgres and vectors in the Qdrant volume were intact.

## Timeline

| Time (UTC, approx.) | Event |
| --- | --- |
| 19:58 | `kill_qdrant.sh down` |
| 19:58 | First failed chat (`retrieval_failed`); log `retrieval failed (ResponseHandlingException)` |
| 19:58 | `/healthz/deep`: HTTP 200, `status: degraded`, qdrant `down` |
| — | No alert condition true (evaluated by hand against `/metrics`) |
| 20:00 | `kill_qdrant.sh restore`; next chat answered normally |

## Root cause

The chat endpoint commits to HTTP 200 before retrieval runs (it streams), so a retrieval
exception becomes an `error` event, not a 5xx. That path logged a warning but touched no
metric. `/healthz/deep` saw Qdrant down, but it returns 503 only when the API is `down`
as a whole and it is not scraped by Prometheus. So the failure sat in an SLI blind spot.

## Detection

- Time to detect: never, by alerts. Only the logs and deep health showed it.
- Right alert? None existed. `RAGDegradedAnswersHigh` was the closest fit.
- Fixed during the game day: the retrieval-failure path now counts
  `rag_degraded_total{reason="retrieval_failed"}` (test
  `test_retrieval_failure_counts_as_degraded`), so `RAGDegradedAnswersHigh` (ticket)
  fires once >10% of at least 5 chats in 15 min fail this way, and its runbook covers
  the reason.

## Response and recovery

Restart Qdrant (`kill_qdrant.sh restore`, in production: check the Qdrant Cloud cluster).
Recovery was immediate; no re-ingestion needed.

## What went well

- Failure was contained: no 5xx storm, no secrets or stack traces in the stream, clean
  recovery.
- Deep health reported the right dependency.

## What went badly

- No alert, and the availability SLO could not see the outage at all.
- The user gets an error rather than a degraded answer (sparse-only search also needs
  Qdrant, so there is no cheaper fallback).

## Where we got lucky

- It was a drill.

## Action items

| # | Action | Type | Owner | Due | Issue |
| --- | --- | --- | --- | --- | --- |
| 1 | Count retrieval failures in `rag_degraded_total` (done in this PR) | detect | owner | 2026-10-30 | n/a (done) |
| 2 | Export `dependency_up{dependency}` from the deep checks and page on Qdrant down > 5 min | detect | owner | 2026-11-13 | to file |

## Lessons and follow-ups

A streaming endpoint needs its own failure counter: HTTP status alone cannot express
"answered 200, then failed". `docs/runbooks/rag-degraded-answers-high.md` now lists
`retrieval_failed`.
