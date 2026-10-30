# Observability: Traces, Metrics and Alerts

Observability answers the question "how would we know this is broken, and why?" before users have to report it. DocAIRAG's observability design uses the three standard signals: traces, metrics and logs.

## Traces with OpenTelemetry

OpenTelemetry instruments each chat request as a trace made of spans: query rewriting, hybrid retrieval, reranking, routing, and the LLM call. A slow answer can be broken down to show which stage took the time, for example a reranker timeout followed by the local fallback. The trace id is also written into log lines so that logs and traces for one request can be joined.

## Metrics with Prometheus

The API exposes metrics in the Prometheus format. Request metrics follow the **RED method**:

- **Rate** - requests per second, by endpoint.
- **Errors** - failed requests per second, by endpoint and error code.
- **Duration** - latency histograms, including time to first token for chat.

Domain metrics add RAG-specific signals: which reranker served each request, which routing tier was chosen, LLM fallbacks and circuit breaker openings, ingestion outcomes by status, and estimated LLM cost.

## Dashboards with Grafana

Grafana dashboards show the RED metrics, the share of questions routed to each tier, the rate of degraded (retrieval-only) answers, and the cost saved by routing compared with always using the strong tier.

## Service level objectives

Two example SLOs for the chat endpoint:

- **Availability:** 99% of chat requests complete without an error event over a rolling 28 days.
- **Latency:** 95% of chat requests deliver their first token within 3 seconds.

The error budget is the allowed failure fraction, here 1%. Alerts fire on **burn rate**, meaning how fast the budget is being consumed, rather than on single errors. A fast burn (for example, the budget for a month being used up in a few hours) pages someone; a slow burn opens a ticket.

## Runbooks

Every alert links to a runbook: a short document that explains what the alert means, how to confirm it, and the first steps to mitigate it. For example, the runbook for "LLM providers degraded" starts by checking which circuit breakers are open and whether an API key was rotated.

## Logs

Logs are structured, with the request id and trace id on every line. Secrets such as API keys and tokens are never logged, and exception text from providers is not forwarded to users.
