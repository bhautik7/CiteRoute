# Incidents

One file per incident: `YYYY-MM-DD-<slug>.md`, copied from
`docs/postmortem-template.md`. Postmortems are blameless, and every action item has an
owner and a GitHub issue. SLOs and alert policy are in `docs/slos.md`; the per-alert
runbooks are in `docs/runbooks/`.

## Severity levels

CiteRoute has one on-call (the owner), so severity sets urgency and paperwork, not who
gets woken up.

| Level | Definition | Examples | Response | Postmortem |
| --- | --- | --- | --- | --- |
| **SEV1** | The product is unusable for everyone, or data is lost or exposed. | API down or not starting for more than 30 min (`ApiTargetDown`); one workspace can read another's documents; documents deleted or corrupted. | Start now and work until mitigated. Post a notice on the demo/README. | Required, within 5 working days. |
| **SEV2** | A core feature is broken or badly degraded, and the product is still reachable. | Every LLM provider down, so chat is sources-only (`LLMAllProvidersDown`); no ingestion possible for more than 1 h; availability or latency page alerts burning more than 20% of a budget. | Start within 1 h during waking hours. | Required when more than 20% of an error budget was spent; otherwise recommended. |
| **SEV3** | Partial or minor degradation with a workaround, or a monitoring-only failure. | One provider's breaker flapping (`LLMCircuitOpen`); sparse-only retrieval; rate-limit surge; scrape failing while the API is healthy; ticket-level burn alerts. | Within 1-2 working days. | Not required. A GitHub issue labelled `incident` is enough. |

How alerts map to severity: `severity: page` alerts start at SEV2 and become SEV1 when
the definition above is met. `severity: ticket` alerts are SEV3 unless they turn out to
hide something bigger. Raise the severity as soon as the impact is clearer; lowering it
later is fine.

## Process

1. **Detect**: an alert (Discord or email) or a user report.
2. **Triage**: open the alert's runbook and set a severity.
3. **Mitigate first**: roll back, restart, or switch providers. Find the root cause
   after the impact stops.
4. **Record as you go**: note the times and actions in the incident file's timeline.
5. **Close**: confirm recovery on the dashboards, write the postmortem (SEV1/SEV2), and
   file the action items as issues.

## Log

| Date | Severity | Title | Postmortem |
| --- | --- | --- | --- |
| 2026-10-30 | SEV2 (game day) | GAME DAY: Qdrant down makes chat fail silently | [link](2026-10-30-gameday-qdrant-down.md) |
| 2026-10-30 | SEV3 (game day) | GAME DAY: Redis down hides failed uploads | [link](2026-10-30-gameday-redis-down.md) |
| 2026-10-30 | SEV2 (game day) | GAME DAY: every LLM provider failing | [link](2026-10-30-gameday-llm-chaos.md) |

Game-day entries are planned exercises (`docs/gameday-01.md`), not real outages.
