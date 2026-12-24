# Resilient LLM Calls

Free-tier LLM providers are rate limited and occasionally unavailable. CiteRoute's LLM client is built so that one provider failing does not take the chat down.

## Fallback chains

Each routing tier has an ordered chain of targets (provider plus model). For every request the client walks the chain:

1. Skip the target if its provider has no API key configured or its circuit breaker is open.
2. Call it with a time-to-first-token timeout of 20 seconds, which includes connecting.
3. On HTTP 429, a 5xx status, a timeout or a transport error, retry with backoff (by default once, `LLM_MAX_RETRIES=1`). A `Retry-After` header is honoured but clamped to at most 5 seconds.
4. Any other error moves straight to the next target.

If every target fails, the client raises an "all providers down" error.

## No retries after the first token

Once the first token has been sent to the user, the target is committed. Retrying at that point would make the user see the start of an answer twice, or two different answers spliced together. A later failure, including a gap of more than 30 seconds between tokens, ends the stream with an `llm_stream_interrupted` error event, and the partial answer is saved with status `incomplete`.

## Circuit breakers

Each provider has its own circuit breaker. After **2** consecutive failures the breaker opens and the provider is skipped for **30 seconds**, so requests stop waiting on a provider that is clearly down. Authentication failures (HTTP 401 or 403) open the breaker for **10 minutes**, because a bad API key will not fix itself in 30 seconds. After the cooldown, one trial request is allowed through; success closes the breaker again.

## Timeouts at every stage

The client distinguishes several timeouts: connection (5 seconds), time to first token (20 seconds), idle gap between tokens (30 seconds) and a total budget for the whole answer (45 seconds). Separate timeouts make failures fast and their causes clear.

## Degraded answers

When every provider is down before the first token, the chat does not show an error. Instead it returns a retrieval-only answer that lists the most relevant passages with their citations, and the route event reports the tier `none` and the model `retrieval-only`. Users still get useful information during an outage.

## Chaos testing

The setting `CHAOS_LLM_FAIL_RATE` makes a fraction of LLM calls fail before reaching the provider. It is used to verify, on purpose, that fallbacks, breakers and degraded answers behave as designed.
