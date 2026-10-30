# Postmortem: <short title>

<!--
Copy to docs/incidents/YYYY-MM-DD-<slug>.md. Blameless: describe what the system and
the process allowed to happen, not who made a mistake. People acted on the information
they had at the time; if that information was wrong or missing, that is a finding.
Write it within 5 working days, while memory and data are fresh.
-->

| Field | Value |
| --- | --- |
| Date | YYYY-MM-DD |
| Severity | SEV1 / SEV2 / SEV3 (`docs/incidents/README.md`) |
| Status | draft / reviewed / action items done |
| Duration | start → end (UTC), total |
| Detected by | alert name / user report / owner noticed |
| Author(s) | |

## Summary

Two or three sentences: what broke, for whom, for how long, and how it was fixed.

## Impact

- Users affected: owner / demo visitors / both; approximate number of requests or
  sessions.
- What they saw: errors, sources-only answers, slow answers, stuck uploads.
- SLOs: error budget spent per SLO (Overview dashboard "budget left" before and after).
- Data: any documents lost, failed or needing re-ingestion; any data exposed.

## Timeline

All times UTC. Include when the problem started (not only when it was noticed).

| Time | Event |
| --- | --- |
| hh:mm | Triggering change or event |
| hh:mm | First user impact |
| hh:mm | Alert fired (name) / detected |
| hh:mm | Acknowledged, investigation started |
| hh:mm | Mitigation applied |
| hh:mm | Recovery confirmed (metric/panel) |

## Root cause

The chain of causes: the trigger, why it caused the failure, and why safeguards
(timeouts, breakers, fallbacks, retries, tests, the eval gate) did not stop it. Ask "why"
until you reach something that can be changed. Link the evidence: graphs, trace ids,
log lines.

## Detection

- How was it detected, and how long after the impact started (time to detect)?
- Did the right alert fire, at the right severity? Did its runbook help?
- What would have detected it sooner (a missing metric, SLI blind spot or alert)?

## Response and recovery

What was tried, in order, and what worked. Time to mitigate and time to resolve.

## What went well

-

## What went badly

-

## Where we got lucky

-

## Action items

Each item is concrete, has one owner and a due date, and is tracked as a GitHub issue.
Prefer items that prevent the class of problem over items that fix this one instance.

| # | Action | Type (prevent / detect / mitigate / process) | Owner | Due | Issue |
| --- | --- | --- | --- | --- | --- |
| 1 | | | | | |

## Lessons and follow-ups

Anything to change in `docs/slos.md`, the runbooks, the dashboards or the alert
thresholds. Update the affected runbook in the same PR as this postmortem.
