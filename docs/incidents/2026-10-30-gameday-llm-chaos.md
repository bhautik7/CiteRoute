# Postmortem: GAME DAY: every LLM provider failing (100% and 50%)

> **GAME DAY exercise, not a real outage.** Failures were injected with
> `CHAOS_LLM_FAIL_RATE` on the local production stack (`docs/gameday-01.md`, scenarios
> 3 and 4). No users were affected and no provider quota was spent on injected failures.

| Field | Value |
| --- | --- |
| Date | 2026-10-30 |
| Severity | SEV2 at 100% (simulated: chat is sources-only); none at 50% |
| Status | reviewed; action items open |
| Duration | ~20:04 → ~20:09 UTC (approx.), both rates |
| Detected by | `LLMAllProvidersDown` expression true at 100% (evaluated by hand, not observed firing) |
| Author(s) | owner (game day) |

## Summary

At a 100% injected failure rate every chat degraded to a sources-only answer with
citations and a normal `done`; both circuit breakers opened. At 50%, one chat in four
degraded and the rest were answered by the weak Groq model after retries and fallback.
The system behaved as designed; the gaps are in alerting on chaos itself.

## Impact

- Users affected (simulated): every chat at 100% (4/4 probes sources-only); 1/4 at 50%.
- What they saw: retrieved passages without a generated answer; no errors.
- SLOs: availability untouched (200s); latency untouched (sources-only answers do not
  observe `chat_ttft_seconds`).
- Data: none.

## Timeline

| Time (UTC, approx.) | Event |
| --- | --- |
| 20:04 | `llm_429.py --rate 1.0` (API container recreated, healthy in ~20 s) |
| 20:05 | 4 chats sources-only; `llm_errors_total{kind="chaos"}` 4 per provider; both `llm_circuit_open` = 1 |
| 20:05 | `LLMAllProvidersDown` expression true (`increase(rag_degraded_total{reason="all_providers_down"}[10m])` = 4 >= 3, and all circuits open); would fire after `for: 2m` |
| 20:07 | `llm_429.py --rate 0.5`; 1/4 sources-only, 3/4 answered; circuits closed |
| 20:09 | `llm_429.py --restore`; deep health `ok`, no `CHAOS_LLM_FAIL_RATE` in the container env |

## Root cause

Intended: the injected 503s are retryable health failures, so the client retried, fell
back along the chain, opened breakers, and the chat endpoint served sources-only. The
injected errors were labelled `kind="chaos"`, never `server_error`, so they cannot be
mistaken for a real provider outage when reading the errors panel.

## Detection

- `LLMAllProvidersDown` (page) is the right alert for 100%; its runbook already lists
  `kind="chaos"` and the fix (`CHAOS_LLM_FAIL_RATE=0`, restart).
- `RAGDegradedAnswersHigh` needs >= 5 chats in 15 min and `LLMCircuitOpen` needs a
  breaker open more than half of 15 min: both too slow for a 2-minute drill, correct for
  production.
- Missing: an alert that chaos is on at all. If the setting leaked into production at a
  low rate, it would surface only as slightly slower answers.

## Response and recovery

`llm_429.py --restore` (production: unset `CHAOS_LLM_FAIL_RATE` and restart).
Recreating the container also resets breakers and in-process counters.

## What went well

- Clean degradation with citations, no error events, no duplicated text.
- Metrics separate chaos from real provider failures.
- No quota spent on injected failures.

## What went badly

- The weak chain has two targets only, so it degrades sooner than the strong chain at
  the same failure rate (accepted design; now documented in `docs/gameday-01.md`).

## Where we got lucky

- Real Groq 429s were already happening under the baseline load; the drill did not have
  to compete with them because injected failures stop before the provider call.

## Action items

| # | Action | Type | Owner | Due | Issue |
| --- | --- | --- | --- | --- | --- |
| 1 | Ticket alert: `increase(llm_errors_total{kind="chaos"}[10m]) > 0` | process | owner | 2026-11-13 | to file |
| 2 | Next game day with `make up-obs` so `LLMAllProvidersDown` is observed firing and resolving | process | owner | next game day | to file |

## Lessons and follow-ups

Fault injection that is indistinguishable in the metrics would have made this drill
confusing; the `chaos` label paid for itself.
