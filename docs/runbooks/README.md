# Runbooks

There is one runbook per alert in `infra/grafana/alerts.yaml`. Each file is named after
the alert in kebab-case, and each alert links to its file through `runbook_url`.
`infra/validate.sh` fails CI if an alert has no runbook or a runbook is missing a section.

| Alert | Severity | Runbook |
| --- | --- | --- |
| SLOAvailabilityBurnPage | page | [slo-availability-burn-page.md](slo-availability-burn-page.md) |
| SLOAvailabilityBurnTicket | ticket | [slo-availability-burn-ticket.md](slo-availability-burn-ticket.md) |
| SLOLatencyBurnPage | page | [slo-latency-burn-page.md](slo-latency-burn-page.md) |
| SLOLatencyBurnTicket | ticket | [slo-latency-burn-ticket.md](slo-latency-burn-ticket.md) |
| SLOIngestBurnPage | page | [slo-ingest-burn-page.md](slo-ingest-burn-page.md) |
| SLOIngestBurnTicket | ticket | [slo-ingest-burn-ticket.md](slo-ingest-burn-ticket.md) |
| ApiTargetDown | page | [api-target-down.md](api-target-down.md) |
| LLMAllProvidersDown | page | [llm-all-providers-down.md](llm-all-providers-down.md) |
| LLMCircuitOpen | ticket | [llm-circuit-open.md](llm-circuit-open.md) |
| RAGDegradedAnswersHigh | ticket | [rag-degraded-answers-high.md](rag-degraded-answers-high.md) |
| IngestQueueStuck | page | [ingest-queue-stuck.md](ingest-queue-stuck.md) |
| RateLimitSurge | ticket | [rate-limit-surge.md](rate-limit-surge.md) |

## Common tools

- **Dashboards** (Grafana folder "CiteRoute"): Overview, RAG pipeline, Routing and cost,
  Ingestion. The local stack is at http://localhost:3300 (`make up-obs`).
- **Traces** (Grafana > Explore > Tempo). Use TraceQL with the span names
  `rag.retrieve`, `rag.rewrite`, `rag.rerank`, `rag.route` and `rag.generate`, and the
  services `docairag-api`, `docairag-worker` and `docairag-web`. Failed spans have
  `status = error` and an `error.type` attribute. For example:
  `{ resource.service.name = "docairag-api" && name = "rag.generate" && status = error }`.
- **Logs.** One JSON object per line with `trace_id`. Search for a trace id to move
  between a log line and its trace (in Loki, the `trace_id` derived field links to
  Tempo).
- **Health.** `curl -s https://<space>/healthz/deep` returns `ok | degraded | down`
  for Postgres, Qdrant and Redis.
- **Every incident** gets an entry in `docs/incidents/` (copy
  `docs/postmortem-template.md`). The severity levels are in `docs/incidents/README.md`.
