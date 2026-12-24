# ApiTargetDown

Severity: **page**.

## Symptom

`up{job="docairag"} == 0` for 5 minutes: Prometheus (local) or Grafana Cloud's scraper
cannot read the API's `/metrics`.

## Impact

If the API is down, the whole product is down: chat, library and demo. If only the
scrape fails, the product may be fine but **every other alert is blind**, because the
SLO and symptom alerts all depend on these metrics.

## Dashboards and queries

- **CiteRoute / Overview**: the "Scrape" stat. When it is DOWN, every other panel goes
  stale.
- The scrape error: Prometheus > Status > Targets (local: http://localhost:9190/targets),
  or the Grafana Cloud integration's status page.
- `up{job="docairag"}` and `scrape_duration_seconds{job="docairag"}`.
- From outside: `curl -s -o /dev/null -w '%{http_code}\n' https://<space>/healthz`.

## Likely causes

1. **The Space is asleep or restarting.** Free Spaces sleep without traffic, and the
   keep-alive workflow (`.github/workflows/keepalive.yml`) may be disabled after 60 days
   without repository activity, or `KEEPALIVE_URL` may be unset.
2. **The API crashed at startup**: a bad deploy, or a missing or placeholder secret
   (`JWT_SECRET`, `DATABASE_URL`). `validate_secrets` refuses to start.
3. **Metrics auth mismatch**: the scrape gets `401` because `METRICS_TOKEN` was rotated
   on one side only, or `404` because `METRICS_ENABLED=false` or the token is unset in a
   non-dev environment.
4. **Network or DNS**: the Space URL changed, or there is a host.docker.internal problem
   locally.
5. **A slow scrape**: `/metrics` exceeds the scrape timeout (Redis `LLEN` is guarded and
   cached, so this is unlikely).

## Diagnosis

1. Read the target's last error: `connection refused` / `no such host` (down or asleep),
   `401` (token), `404` (metrics disabled or no token configured), or timeout.
2. `curl https://<space>/healthz`. If it answers 200, the API is up and the problem is
   the scrape itself (go to step 4).
3. If it does not answer, check the Space's status and build/runtime logs on Hugging
   Face: startup exceptions, OOM kills, "Sleeping".
4. Token: `curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN" https://<space>/metrics`
   with the token from the secret store. A `200` means the scraper holds a stale token.
5. Locally: is the API running on port 8000, and was `METRICS_TOKEN` exported before
   `make up-obs` (the compose secret is read when the container starts)?

## Mitigation

- **Asleep**: open the Space URL to wake it, and re-enable the keep-alive workflow and
  check `KEEPALIVE_URL`.
- **Crash**: roll back to the previous revision, or fix the secret and restart the Space.
- **Token**: set the same `METRICS_TOKEN` in the Space secrets and in the scraper
  (Grafana Cloud Metrics Endpoint or Alloy credentials, or the local `.env`), then
  restart the scraper. Locally, run `make down-obs && make up-obs`.
- While the scrape is down, watch the product by hand (`/healthz/deep`, a test chat).

## Escalation

Owner on-call. If the API itself is down for more than 30 minutes, this is SEV1 (the
whole demo is down). A scrape-only failure is SEV3, but fix it the same day, because
alerting is blind until then.

## Record

Start and end times, whether users were affected (API down) or only monitoring (scrape
failure), the root cause, and any keep-alive or secret-rotation follow-ups.
