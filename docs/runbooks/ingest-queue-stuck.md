# IngestQueueStuck

Severity: **page**.

## Symptom

`queue_depth{queue="celery"} > 0` (tasks waiting in the broker) and no ingestion run of
any outcome finished for 30 minutes, sustained for another 15 minutes.

## Impact

Uploads and URL ingests stay `pending` or `processing` and never become searchable. Chat
keeps working on the documents already indexed.

## Dashboards and queries

- **CiteRoute / Ingestion**: "Queue depth", "Ingestion runs / min by outcome",
  "Ingestion duration".
- ```promql
  max(queue_depth{job="docairag"})
  sum by (outcome) (increase(ingest_duration_seconds_count{job="docairag"}[1h]))
  ```
- **First check whether the worker's metrics are visible at all.** If
  `ingest_duration_seconds_count` has never existed for this target, the API and the
  worker do not share `PROMETHEUS_MULTIPROC_DIR` (README "Metrics"), and this alert fires
  as soon as anything is queued. That is a monitoring setup problem, not a stuck queue.

## Likely causes

1. **The worker process is not running**: a supervisord program crashed or was never
   started, or there was an OOM kill in the container.
2. **The worker is stuck on one task**: concurrency is 1, so a very large document, a
   hanging HTTP call without a timeout, or a deadlock blocks the queue.
3. **The worker cannot reach the broker**: an Upstash Redis outage, wrong `REDIS_URL` for
   the worker, or exhausted Upstash command quota (the worker polls every
   `CELERY_BROKER_POLLING_INTERVAL_SECONDS`).
4. **Embedding quota**: tasks keep retrying with backoff, with `EmbeddingUnavailable`
   being retried rather than failed. Retries count as finished runs
   (`outcome="retry"`), so a pure retry loop does not fire this alert. Look for no runs
   at all.

## Diagnosis

1. Is the worker alive? Check the container or supervisord logs for the
   `celery ... worker` program. In the logs, look for `service=docairag-worker` lines in
   the last 30 minutes.
2. Tempo: `{ resource.service.name = "docairag-worker" }` for the last hour. If the last
   task span started long ago and never ended, the worker is stuck in it, and its child
   spans show the call that hangs.
3. Redis: `/healthz/deep` reports Redis, and the Upstash console shows command usage and
   errors.
4. List the queued documents: `GET /documents`, with status `pending` or `processing` and
   the oldest `created_at`.

## Mitigation

- **Worker down**: restart it (restart the Space, or `supervisorctl restart` for the
  worker program).
- **Worker stuck on a task**: restart it. The task is redelivered after
  `CELERY_VISIBILITY_TIMEOUT_SECONDS`. If the same document blocks it again, delete that
  document and fix the cause (add a timeout, cap the size).
- **Broker**: fix `REDIS_URL` or wait for Upstash to recover. If the command quota is
  exhausted, raise `CELERY_BROKER_POLLING_INTERVAL_SECONDS`.
- **Missing worker metrics**: set `PROMETHEUS_MULTIPROC_DIR` for both programs and clear
  the directory at container start. Until then, silence this alert in Alertmanager or
  Grafana with a comment.

## Escalation

Owner on-call. SEV2 if uploads have been blocked for more than 2 hours, SEV3 otherwise.

## Record

The queue depth over time, how long the queue was blocked, the stuck document (if any),
the cause, and whether a timeout or size limit was added.
