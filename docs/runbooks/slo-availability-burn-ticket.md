# SLOAvailabilityBurnTicket

Severity: **ticket**. SLO: availability, 99% of user-facing requests are not 5xx over 30
days (`docs/slos.md`).

## Symptom

More than 1% of user-facing requests returned 5xx over the last 3 days (and over the last
6 hours). The budget is being spent faster than it refills. This is a slow leak, not an
outage: at this rate the SLO is missed at the end of the window.

## Impact

A steady trickle of failed requests. Each user sees it rarely, but in aggregate the
monthly SLO is at risk, and the leak can hide a bug that gets worse.

## Dashboards and queries

- **CiteRoute / Overview**: "Availability budget left", "5xx error ratio" with a 7-day
  time range.
- Top failing routes over 3 days:
  ```promql
  topk(5, sum by (route, status) (increase(http_requests_total{job="docairag",status=~"5.."}[3d])))
  ```
- `slo:availability_errors:ratio_rate3d` and `slo:availability_errors:ratio_rate6h`.

## Likely causes

1. One endpoint with an unhandled edge case: a specific upload type, a deleted session, a
   race between delete and ingest.
2. Intermittent dependency timeouts (Postgres cold connections, Qdrant free-tier latency
   spikes) that surface as 500s instead of being handled.
3. Periodic restarts of the Space (memory, platform maintenance) that fail in-flight
   requests.

## Diagnosis

1. Use the top-routes query to find where the errors concentrate.
2. Tempo: `{ resource.service.name = "docairag-api" && status = error }` over the last 3
   days. Group by `error.type` and the failing child span.
3. Logs: `level=ERROR` grouped by `logger` and `message`. The same message repeated over
   days is the leak.
4. Correlate with "Resident memory" and the process start times
   (`process_start_time_seconds`) to spot restarts.

## Mitigation

- Fix the bug: turn an expected condition into a 4xx, or add a timeout plus retry for a
  flaky dependency call. Add a regression test.
- If restarts cause it, reduce memory use or schedule heavy work (ingestion) on the
  worker only.
- No immediate action is needed if the page alert is quiet. Schedule the work within the
  week.

## Escalation

None (ticket). If `SLOAvailabilityBurnPage` also fires, follow that runbook instead.

## Record

Open a GitHub issue labelled `incident` with the failing routes, the error types and
example trace ids, and link the fix PR. A postmortem is needed only if the budget is
exhausted.
