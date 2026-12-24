# RateLimitSurge

Severity: **ticket**.

## Symptom

More than 30 requests in 10 minutes were rejected with `429` by one limit
(`rate_limited_total{route}`): `login` (per client IP), `demo` (demo sign-ins per IP) or
`chat` (per user).

## Impact

The rejected clients cannot log in, start a demo session or chat until their window
resets. If the limit is doing its job (abuse), there is no user impact. If real users hit
it, the limits are too low or many users share one IP.

## Dashboards and queries

- **CiteRoute / Overview**: "Rate-limited (1h)", "Responses / s by status" (429 band).
- ```promql
  sum by (route) (increase(rate_limited_total{job="docairag"}[10m]))
  sum by (route, status) (rate(http_requests_total{job="docairag",route=~"/auth/.*|/chat/stream"}[5m]))
  ```
- On `login`, a surge after a run of `401`s on `/auth/login` is the signature of password
  guessing.

## Likely causes

1. **Password guessing** on the owner login (`login`).
2. **Scripted demo abuse**: a bot creating demo sessions (`demo`) or flooding chat
   (`chat`) to burn the free LLM quota.
3. **A misbehaving client**: the web app retrying in a loop (a bug), or a load test
   pointed at production.
4. **Shared IP**: behind a proxy with `TRUSTED_PROXY_HOPS` unset, every visitor shares
   the proxy's IP, so a handful of real users trip the per-IP limits.
5. Limits set too low for legitimate traffic (`RATE_LIMIT_*`).

## Diagnosis

1. Which limit? `login` and `demo` are per IP; `chat` is per user.
2. Logs: uvicorn access lines for the window. Look for one source, or many sources with
   the same user agent. Metrics never carry client IPs.
3. Tempo: `{ resource.service.name = "docairag-api" && span.http.status_code = 429 }`
   to see the request pattern over time.
4. If all 429s come from one IP that matches the hosting proxy, check `TRUSTED_PROXY_HOPS`.

## Mitigation

- **Guessing or abuse**: the limits are already blocking it. Make sure `OWNER_PASSWORD`
  is long and random, and block the source at the hosting layer if it continues. Rotate
  `JWT_SECRET` only if a token may have leaked (it signs out every session).
- **Client bug**: fix the retry loop and respect `Retry-After`.
- **Shared IP**: set `TRUSTED_PROXY_HOPS` to the number of proxies in front of the API.
- **Limits too low**: raise the relevant `RATE_LIMIT_*_REQUESTS`, after checking the LLM
  quota headroom.

## Escalation

None (ticket). If abuse is exhausting the LLM quota, `LLMAllProvidersDown` or
`LLMCircuitOpen` will fire. Treat that as a SEV2.

## Record

GitHub issue labelled `incident`: which limit, the pattern (one source or distributed),
the action taken, and whether any limit or setting changed.
