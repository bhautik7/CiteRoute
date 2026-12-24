# Service level objectives

CiteRoute has three SLOs, each measured over a rolling 30-day window from the Prometheus
metrics in `apps/api/app/metrics.py`. The recording rules and alerts are in
`infra/grafana/alerts.yaml`, the SLO panels are at the top of the **CiteRoute / Overview**
dashboard, and every alert has a runbook in `docs/runbooks/`.

| SLO | Objective (30 days) | Error budget |
| --- | --- | --- |
| Availability | 99% of user-facing API requests do not fail with a 5xx | 1% of requests |
| Answer latency | 95% of chat answers show the first token within 5 s | 5% of answers |
| Ingest success | 99% of finished ingestions end with the document `ready` | 1% of ingestions |

## 1. Availability

**SLI.** The share of user-facing requests that did not return a 5xx.

```promql
1 - sum(rate(http_requests_total{job="docairag",route!="unmatched",status=~"5.."}[30d]))
  / sum(rate(http_requests_total{job="docairag",route!="unmatched"}[30d]))
```

- **What counts.** All requests to API routes: chat, documents, sessions and auth. The
  API never counts `/metrics` or `/healthz*`, so probes and scrapes cannot inflate the
  SLI. Requests that match no route (`route="unmatched"`: scanners, typos, CORS
  preflights) are excluded too, because they are not product traffic.
- **What is good.** Any status below 500. A 4xx (bad input, 401, 404, 429) is the
  client's problem or intended behaviour. Rate limiting has its own alert.
- **Blind spots.** A chat stream that fails after the `200` has been sent is not a 5xx.
  The stream ends with an `error` event, and a sources-only answer is a `200` too.
  `RAGDegradedAnswersHigh` and `LLMAllProvidersDown` cover these cases. Requests that never
  reach the API (a sleeping Space, a proxy 502) are not counted at all. `ApiTargetDown` and
  the keep-alive workflow cover them. A synthetic probe, such as Grafana Cloud Synthetic
  Monitoring, would be the next step.
- **Why 99%.** The API runs on free tiers: one Hugging Face Space container, the
  Postgres, Qdrant and Upstash Redis free plans, and free LLM quotas. None of these
  publishes an SLA, and a single restart or a dependency's maintenance window can take
  minutes. 99% allows about 7 hours of total outage a month. That target is realistic for
  this setup and still strict enough to notice a regression.

## 2. Answer latency (time to first token)

**SLI.** The share of chat answers whose first model token arrived within 5 s of the
request starting. It uses `chat_ttft_seconds`, not `http_request_duration_seconds`: the
duration of `/chat/stream` runs to the end of the SSE stream, so it measures answer length
rather than responsiveness.

```promql
sum(rate(chat_ttft_seconds_bucket{job="docairag",le="5.0"}[30d]))
  / sum(rate(chat_ttft_seconds_count{job="docairag"}[30d]))
```

This is the threshold form of "p95 TTFT <= 5 s". It counts good and bad events directly,
so burn rates can be computed from it. A p95 computed from buckets cannot be used that way.
`le="5.0"` is an existing bucket boundary (`TTFT_BUCKETS` in `app/metrics.py`), so the
SLI is exact rather than interpolated.

**Why 5 s.** A chat answer goes through the steps below before its first token. The
times are planning estimates for the free tiers, not measurements from this deployment:

| Step | Typical | Slow but healthy |
| --- | --- | --- |
| Query embedding (Gemini; a cache hit skips it) | 0.2-0.5 s | 1 s |
| Hybrid search (Qdrant Cloud free tier) | 0.05-0.3 s | 0.5 s |
| Rerank (Cohere trial key) | 0.2-0.6 s | 1 s |
| Routing (heuristic, in process) | < 10 ms | < 10 ms |
| LLM time to first token (Groq / Gemini Flash, free quotas) | 0.3-2 s | 3 s |

A warm request takes about 1-3 s. A cold one (idle connection pools, a free-tier model
that is slow to start) or one with a single fallback, where the first provider returns 429
or 5xx and the next target in the chain answers, takes about 3-5 s. Five seconds therefore
covers one fallback and the free tiers' cold paths, and it is still short enough for a
user to see the answer start. 95% rather than 99% because free-tier providers have
long-tail latency that we cannot control. The limits enforced in code are a 20 s
first-token timeout and one retry per target.

These numbers come from estimates, not data. After the first 30 days, check them against
`histogram_quantile(0.95, sum by (le) (rate(chat_ttft_seconds_bucket[30d])))`. The
buckets at 3 s and 8 s let the target move either way without a code change. Sources-only
answers (every LLM down) have no first token and are not in this SLI. They are covered
by `LLMAllProvidersDown`.

## 3. Ingest success

**SLI.** The share of finished ingestions that did not fail, not counting failures caused
by unparseable uploads.

```promql
1 - sum(rate(ingest_failures_total{job="docairag",reason!="parse_error"}[30d]))
  / sum(rate(ingest_duration_seconds_count{job="docairag",outcome=~"ready|failed"}[30d]))
```

- **Events.** Each document that ingestion marks failed increments `ingest_failures_total`
  once. The same task run observes `ingest_duration_seconds{outcome="failed"}`. A run that
  will be retried (`outcome="retry"`) or that was skipped because the document was deleted
  (`skipped`) is not finished, so it is not in the denominator.
- **`parse_error` is excluded from the bad events** because a corrupt or unsupported
  upload is the uploader's problem, not the service's. It stays in the denominator. That
  is conservative only within the share of unparseable uploads, and it keeps the
  expression to two metrics. `missing_original`, `embedding_rejected`,
  `store_misconfigured` and `retries_exhausted` all count as bad: each one is the service
  failing a valid document.
- **Why 99%.** Ingestion retries transient errors (three retries with backoff, and
  embedding quota errors are retried rather than failed), so a valid document should
  almost never end as failed.
- **Prerequisite.** The worker's metrics reach Prometheus only through the API's
  `/metrics` with `PROMETHEUS_MULTIPROC_DIR` shared by both processes (README "Metrics").
  Without it, this SLI has no data.

## Error budgets

A budget is the share of events allowed to be bad in 30 days: 1% of requests, 5% of
answers and 1% of ingestions. At an illustrative 1,000 requests a month, the availability
budget is 10 failed requests. The Overview dashboard shows the budget left:
`1 - (bad ratio over 30d) / budget`.

**Policy.** While a budget is spent (100% or more consumed):

1. Reliability work comes before features for that service area (API, chat pipeline or
   ingestion) until the 30-day window recovers.
2. Risky changes (dependency upgrades, model or provider switches, router changes) wait.
3. Every page that spent more than 20% of a budget gets a postmortem
   (`docs/postmortem-template.md`, saved in `docs/incidents/`).

## Alerting: multi-window, multi-burn-rate

The alerts follow the Google SRE Workbook, chapter 5 ("Alerting on SLOs").

**Burn rate** is how fast the budget is being spent, relative to spending it exactly over
the window:

```
burn rate = error ratio over a window / error budget
```

A burn rate of 1 spends the whole budget in exactly 30 days. Burning at rate `b` for a
window `w` spends `b * w / 30d` of the budget.

| Alert | Severity | Long window | Short window | Burn rate | Budget spent when it fires | Budget gone in |
| --- | --- | --- | --- | --- | --- | --- |
| `*BurnPage`, fast | page | 1 h | 5 min | 14.4 | 14.4 * 1 h / 720 h = **2%** | 720 / 14.4 = 50 h |
| `*BurnPage`, slow | page | 6 h | 30 min | 6 | 6 * 6 h / 720 h = **5%** | 720 / 6 = 120 h (5 days) |
| `*BurnTicket` | ticket | 3 d | 6 h | 1 | 1 * 72 h / 720 h = **10%** | 30 days |

The error-ratio thresholds follow from `burn rate * budget`:

| SLO (budget) | 14.4x | 6x | 1x |
| --- | --- | --- | --- |
| Availability (0.01) | 14.4% of requests 5xx | 6% | 1% |
| Latency (0.05) | 72% of answers over 5 s | 30% | 5% |
| Ingest (0.01) | 14.4% of ingestions fail | 6% | 1% |

- **Both windows must exceed the threshold.** The long window makes the alert
  significant: a brief spike does not page. The short window, 1/12 of the long one, makes
  the alert stop within minutes of recovery instead of staying red for an hour.
- **Detection time.** In a total outage (100% errors), the 1-hour availability ratio
  reaches 14.4% after 0.144 * 60 = about 8.6 minutes. The 5-minute ratio is already at
  100%, so the page fires after about 9 minutes plus the 2-minute `for`. A 20% error rate
  takes 0.144 / 0.2 * 60 = about 43 minutes on the 1-hour window. Burns slower than 6x
  are left to the ticket.
- **Event floors.** CiteRoute is a low-traffic demo, and the ratio of a handful of
  requests is noise: two failures out of five requests is "40% errors". Each window pair
  needs a minimum number of events in its long window before it can alert:
  availability 20 per 1 h, 50 per 6 h and 100 per 3 d; latency 10, 30 and 50; ingest 10,
  20 and 50. Below the floor, the 3-day ticket still catches a sustained problem. The
  cost is that the page does not catch a total outage of a nearly idle service, so
  `ApiTargetDown` and `LLMAllProvidersDown` cover that case.
- **`for`.** 2 minutes on pages (one or two more evaluations to ride out a scrape gap)
  and 15 minutes on tickets.
- **Recording rules.** `slo:<sli>:ratio_rate<window>` holds the error ratio for each
  window (5m, 30m, 1h and 6h every 30 s; 3d every 5 minutes), so the alerts stay readable
  and cheap to evaluate. They are in the same file and load into Grafana Cloud with it.

`infra/grafana/alerts.test.yaml` unit-tests the thresholds, the floors and the
`parse_error` exclusion with `promtool test rules` (`make validate-infra`).

### Symptom alerts

The SLOs see some failures late or not at all, so these alerts page or open a ticket on
the cause directly:

| Alert | Severity | Fires when |
| --- | --- | --- |
| `ApiTargetDown` | page | `up{job="docairag"} == 0` for 5 min: the API is down, asleep or rejecting the metrics token. Every other alert is blind meanwhile. |
| `LLMAllProvidersDown` | page | 3 or more sources-only answers in 10 min, or every provider's circuit breaker open. |
| `IngestQueueStuck` | page | Tasks are waiting and no ingestion run has finished for 30 min, sustained for 15 min (45 min in total; long documents are slow at concurrency 1). |
| `LLMCircuitOpen` | ticket | A provider's breaker was open more than half of the last 15 min (it flaps while half-open, hence the average). |
| `RAGDegradedAnswersHigh` | ticket | More than 10% of chat answers degraded (sources-only or sparse-only search) over 15 min, with at least 5 answers. |
| `RateLimitSurge` | ticket | More than 30 rejections by one limit (login, demo or chat) in 10 min. |

There is no alert on the Postgres, Qdrant or Redis deep-health checks: `/healthz/deep`
reports them as JSON and does not export a metric. Their failures show up as 5xx
(Postgres), `sparse_only` degradation or retrieval errors (Qdrant and the embedder), and
fail-open behaviour (Redis). Exporting the deep-health result as a gauge would be the
next step.

## Alert routing

Every alert carries `severity: page | ticket`, and SLO alerts also carry `slo`.

- **Grafana Cloud (production).** The rules run in the stack's hosted Prometheus ruler
  (README "Grafana Cloud"). Set up contact points in Grafana Cloud Alerting, then a
  notification policy on the Mimir/Prometheus Alertmanager:
  - `severity="page"`: Discord `#docairag-alerts` (webhook) and email. `group_wait` 30 s,
    `repeat_interval` 1 h.
  - `severity="ticket"`: email only. `repeat_interval` 12 h. Open a GitHub issue labelled
    `incident` when it fires.
  - Inhibition: a page for an SLO silences the ticket for the same `slo`.
- **Local stack.** `infra/alertmanager.yml` has the same routes and inhibition, with
  receivers that do nothing. Fired alerts show in Prometheus (`/alerts`), in Alertmanager
  and in Grafana > Alerting. The comment in the file explains how to add a Discord webhook.

Severity levels for incidents (SEV1-3) are defined in `docs/incidents/README.md`.
