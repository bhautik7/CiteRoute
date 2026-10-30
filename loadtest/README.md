# Load tests and chaos scenarios

`locustfile.py` drives the API with three kinds of fake users; `chaos/` injects faults into
a **local** compose stack for game days (`docs/gameday-01.md`).

## Users

| User | Weight (env) | Does | Needs |
| --- | --- | --- | --- |
| `BrowseUser` | 6 (`BROWSE_WEIGHT`) | demo token, `/documents`, `/chat/sessions`, `/admin/routing-stats`, `/healthz`; waits 2-8 s | nothing (keyless) |
| `ChatUser` | 3 (`CHAT_WEIGHT`) | own demo token, asks a corpus question, reads the SSE stream; waits 6-15 s | real LLM + embedding keys on the API |
| `UploaderUser` | 1 (`UPLOAD_WEIGHT`) | owner login, uploads a unique small markdown file, polls until `ready`, deletes it; waits 20-40 s | `OWNER_PASSWORD` env, embedding key |

Each demo user gets its own token, so per-visitor chat rate-limit buckets stay separate.
The chat think time keeps a visitor under the 10 req/min chat limit; a 429 is still
counted as success and tagged `chat:rate_limited` (it is the limiter doing its job).

## Running locally

```bash
python3 -m venv .venv-load && .venv-load/bin/pip install -r loadtest/requirements.txt
# OWNER_PASSWORD only for UploaderUser; read it from your env file without echoing it
export OWNER_PASSWORD="$(grep '^OWNER_PASSWORD=' .env.prodlocal | cut -d= -f2-)"
CHAT_WEIGHT=2 .venv-load/bin/locust -f loadtest/locustfile.py --headless \
  -H http://localhost:7860 -u 10 -r 2 -t 90s \
  --csv /tmp/lt/run --html /tmp/lt/report.html --max-error-rate 0.01 --max-ttft-p95-ms 5000
```

- Pick user classes by name (`locust -f loadtest/locustfile.py BrowseUser ...`) or set a
  weight to 0.
- `LOAD_SHAPE=stages USERS=20 DURATION=120` replaces `-u/-r/-t` with ramp up / hold /
  ramp down thirds.
- The demo-token limit is 20 per IP per hour: more than ~20 demo users from one machine in
  an hour stop with `demo token: HTTP 429`. Space out the runs, or raise
  `RATE_LIMIT_DEMO_REQUESTS` on a local API.
- Free-tier LLM quotas are tight: keep `ChatUser` small (2-3 users). Fallbacks across
  Gemini and Groq absorb some 429s; that is part of what the test measures.
- Safety: any host other than localhost/127.0.0.1/[::1] is refused unless
  `ALLOW_REMOTE_LOADTEST=1`.

## Reading the numbers

Besides the per-endpoint rows, the report has custom rows (excluded from the error gate):

| Row | Meaning |
| --- | --- |
| `TTFT /chat/stream` | request start to the first `token` event (client side; the SLO is p95 <= 5 s, `docs/slos.md`) |
| `SSE chat:answered` / `chat:sources_only` | completed streams, split by whether a model answered or every provider was down (route tier `none`); the share of `sources_only` is the degraded share |
| `SSE chat:rate_limited` | chat 429s |
| `INGEST ingest time_to_ready` | upload to `ready`; a failure means it ended `failed` or timed out (`INGEST_POLL_TIMEOUT`, 120 s) |

`/chat/stream` fails on an `error` event or a stream without `done`. The run prints one
`gate:` line and exits 1 when real requests fail above `--max-error-rate` (default 1%),
when TTFT p95 is above `--max-ttft-p95-ms` (0 = off), or when nothing ran.

## CI

`.github/workflows/nightly-load.yml` (nightly + manual) builds the production image,
starts Postgres/Redis/Qdrant, migrates, and runs **BrowseUser only** (10 users, 90 s):
the API has no fake LLM/embedding mode at runtime and CI has no keys, so chat and upload
stay local. It also checks that a demo-token burst turns into 429s, never 5xx, and
uploads the CSV/HTML report and API log as the `nightly-load-report` artifact.

## Chaos scenarios (`chaos/`)

All scripts refuse to run unless `CHAOS_CONFIRM=1`; the shell scripts only touch
containers labelled with a `docairag-*` compose project (`CHAOS_PROJECT`, default
`docairag-prod`), and `llm_429.py` only a `docairag-*` container.

| Script | Injects | Restore |
| --- | --- | --- |
| `kill_qdrant.sh [down\|restore\|status]` | stops the Qdrant container | `kill_qdrant.sh restore` |
| `kill_redis.sh [down\|restore\|status]` | stops the Redis container | `kill_redis.sh restore` |
| `llm_429.py --env-file F --rate R` | recreates the API container with `CHAOS_LLM_FAIL_RATE=R` | `llm_429.py --env-file F --restore` |
| `probe.py --env-file F --chats N` | nothing (read-only): deep health, N chats, alert-relevant `/metrics` series | |

`llm_429.py` was chosen over a fake provider because the client already supports the
toggle: injected failures are retryable 503s raised before the provider call (no real
quota spent), they retry, fall back and trip breakers like a real 429/5xx, and they are
labelled `llm_errors_total{kind="chaos"}`. Recreating the container resets in-process
counters and breakers.

### run_scenario

```bash
export CHAOS_CONFIRM=1
python3 loadtest/chaos/probe.py --env-file .env.prodlocal --chats 0   # baseline
loadtest/chaos/kill_qdrant.sh down                                    # inject
python3 loadtest/chaos/probe.py --env-file .env.prodlocal --chats 2   # observe
# optional: run locust at the same time to see the user-facing error rate
loadtest/chaos/kill_qdrant.sh restore                                 # restore
curl -s localhost:7860/healthz/deep                                   # all "ok"
```

`/healthz/deep` caches its result for a few seconds, so wait before trusting it. To see
alerts actually evaluate, run `make up-obs` against the same API; otherwise compare the
probe's series with the expressions in `infra/grafana/alerts.yaml`.
