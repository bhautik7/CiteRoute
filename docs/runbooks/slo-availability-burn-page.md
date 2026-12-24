# SLOAvailabilityBurnPage

Severity: **page**. SLO: availability, 99% of user-facing requests are not 5xx over 30
days (`docs/slos.md`).

## Symptom

The 5xx ratio of user-facing API requests is above 14.4% over 1 hour (and over the last 5
minutes), or above 6% over 6 hours (and over the last 30 minutes), with enough traffic to
pass the event floor. At this rate the monthly error budget is gone in 2 to 5 days.

## Impact

Users get errors from the API: chats fail to start, the document library does not load,
uploads or logins fail. Demo visitors see a broken product. If it lasts, the 30-day SLO
is missed.

## Dashboards and queries

- **CiteRoute / Overview**: "5xx error ratio" (by route), "Responses / s by status",
  "Availability budget left".
- Which routes fail:
  ```promql
  sum by (route, status) (rate(http_requests_total{job="docairag",status=~"5.."}[5m]))
  ```
- Burn rate now: `slo:availability_errors:ratio_rate5m / 0.01`, and for the 1h window
  `slo:availability_errors:ratio_rate1h / 0.01`.

## Likely causes

1. **Postgres unreachable or out of connections** (free-tier limits). Every route that
   touches the DB fails, and `/healthz/deep` reports `down`.
2. **A bad deploy**: an exception on a hot path, a migration that was not applied, or a
   missing environment variable or secret (`JWT_SECRET`, `DATABASE_URL`).
3. **Qdrant unreachable or the collection missing**: document listing and deletes return
   5xx, and chat retrieval errors.
4. **Object storage (R2) errors on upload**: 5xx on `POST /documents`.
5. **Resource exhaustion** in the Space: memory near the limit causes restarts and 5xx
   bursts (Overview "Resident memory").

## Diagnosis

1. Find the failing routes with the query above. If only one route family fails, read
   that router's code path.
2. `curl -s https://<space>/healthz/deep`: `down` means Postgres; `degraded` means Qdrant
   or Redis.
3. Tempo: `{ resource.service.name = "docairag-api" && status = error }` over the
   incident window. Open a few traces: the failing child span (SQLAlchemy, httpx to Qdrant
   or Cohere, a `rag.*` stage) and its `error.type` point at the dependency.
4. Logs: filter `level=ERROR` for the same window and follow `trace_id` to the trace.
5. Check whether the start of the burn matches a deploy (GitHub Actions / Space build
   history) or a provider status page (Neon/Supabase, Qdrant Cloud, Cloudflare).

## Mitigation

- **Bad deploy**: roll back to the previous Space revision or revert the commit, then
  confirm on "5xx error ratio".
- **Postgres**: check the provider console for suspended or over-quota projects and
  connection limits; restart the Space to drop leaked connections.
- **Qdrant**: check the cluster state in Qdrant Cloud. A free cluster that was suspended
  for inactivity must be resumed by hand.
- **Memory**: restart the Space, then look for the leak (ingesting large files in the API
  process, unbounded caches).
- The page clears by itself within about 5 minutes of recovery (short window).

## Escalation

The owner is the only on-call. If the cause is a provider outage you cannot fix, open the
provider's status page or support ticket, post a short notice in the README or demo
banner, and declare a SEV2 (SEV1 if the whole demo is down for more than 30 minutes; see
`docs/incidents/README.md`).

## Record

Write a postmortem from `docs/postmortem-template.md` in `docs/incidents/` when more than
20% of the monthly budget was spent or it was SEV1/SEV2. Include the start and end time,
the failing routes, the budget spent (from "Availability budget left") and the trace ids
of example failures.
