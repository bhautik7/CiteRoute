"""Locust load test for the CiteRoute API (see loadtest/README.md).

Users (weights from BROWSE_WEIGHT / CHAT_WEIGHT / UPLOAD_WEIGHT, default 6/3/1):

* ``BrowseUser``: demo visitor; lists documents and sessions, opens the routing dashboard,
  checks /healthz. Needs no LLM/embedding keys (the CI subset).
* ``ChatUser``: demo visitor with its own token (so rate-limit buckets are per visitor),
  thinks 6-15 s between questions (stays under the 10 req/min chat limit), parses the SSE
  stream: records time-to-first-token as ``TTFT /chat/stream``, fails on an ``error`` event
  or a missing ``done``, and tags sources-only (all-providers-down) answers as
  ``chat:sources_only`` instead of an error.
* ``UploaderUser``: owner (``OWNER_PASSWORD`` env, skipped when unset); uploads a small
  unique markdown file (so dedupe never hides work), polls until ready, records
  ``ingest time_to_ready``, then deletes it.

Custom rows (request types ``TTFT``, ``SSE``, ``INGEST``) appear in the CSV/HTML report but
are excluded from the error-rate gate. Exit code 1 when the error rate of real requests
exceeds ``--max-error-rate`` (default 0.01) or the TTFT p95 exceeds ``--max-ttft-p95-ms``
(0 disables).

Safety: refuses any host other than localhost/127.0.0.1/[::1] unless
ALLOW_REMOTE_LOADTEST=1.
"""

import json
import os
import random
import time
import uuid
from urllib.parse import urlparse

from locust import HttpUser, LoadTestShape, between, events, task
from locust.exception import StopUser

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
CUSTOM_TYPES = {"TTFT", "SSE", "INGEST"}
QUESTIONS = [
    "How does the LLM fallback chain work?",
    "What happens when every LLM provider is down?",
    "How are documents chunked before embedding?",
    "What does the circuit breaker do?",
    "How is the chat rate limit enforced?",
    "Which metrics does the API export?",
    "How does hybrid retrieval combine dense and sparse search?",
    "What is the availability SLO?",
]


def _weight(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, default)))
    except ValueError:
        return default


@events.init_command_line_parser.add_listener
def _args(parser) -> None:  # type: ignore[no-untyped-def]
    parser.add_argument("--max-error-rate", type=float, default=0.01, help="fail above (0..1)")
    parser.add_argument("--max-ttft-p95-ms", type=float, default=0, help="fail above; 0=off")


@events.init.add_listener
def _guard(environment, **_kw) -> None:  # type: ignore[no-untyped-def]
    host = urlparse(environment.host or "").hostname or ""
    if host not in LOCAL_HOSTS and os.environ.get("ALLOW_REMOTE_LOADTEST") != "1":
        raise SystemExit(
            f"refusing to load-test non-local host {host!r}; set ALLOW_REMOTE_LOADTEST=1"
        )


def _fire(environment, kind: str, name: str, ms: float, exc: Exception | None = None) -> None:  # type: ignore[no-untyped-def]
    environment.events.request.fire(
        request_type=kind,
        name=name,
        response_time=ms,
        response_length=0,
        exception=exc,
        context={},
    )


@events.quitting.add_listener
def _gate(environment, **_kw) -> None:  # type: ignore[no-untyped-def]
    stats = environment.stats
    real = [e for e in stats.entries.values() if e.method not in CUSTOM_TYPES]
    total = sum(e.num_requests for e in real)
    failed = sum(e.num_failures for e in real)
    rate = failed / total if total else 0.0
    opts = environment.parsed_options
    reasons = []
    if total == 0:
        reasons.append("no requests were made")
    if rate > opts.max_error_rate:
        reasons.append(f"error rate {rate:.2%} > {opts.max_error_rate:.2%}")
    ttft = stats.entries.get(("TTFT /chat/stream", "TTFT"))
    if ttft and ttft.num_requests and opts.max_ttft_p95_ms:
        p95 = ttft.get_response_time_percentile(0.95)
        if p95 > opts.max_ttft_p95_ms:
            reasons.append(f"TTFT p95 {p95:.0f} ms > {opts.max_ttft_p95_ms:.0f} ms")
    summary = f"gate: {total} requests, {failed} failed ({rate:.2%})"
    if ttft and ttft.num_requests:
        summary += (
            f"; TTFT p50={ttft.get_response_time_percentile(0.5):.0f} ms"
            f" p95={ttft.get_response_time_percentile(0.95):.0f} ms (n={ttft.num_requests})"
        )
    print(summary + ("; FAIL: " + ", ".join(reasons) if reasons else "; PASS"))
    if reasons:
        environment.process_exit_code = 1


class _DemoVisitor(HttpUser):
    abstract = True
    token = ""

    def on_start(self) -> None:
        with self.client.post("/auth/demo", name="/auth/demo", catch_response=True) as r:
            if r.status_code != 200:
                r.failure(f"demo token: HTTP {r.status_code}")
                raise StopUser()
            self.token = r.json()["token"]
            r.success()

    @property
    def auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}


class BrowseUser(_DemoVisitor):
    weight = _weight("BROWSE_WEIGHT", 6)
    wait_time = between(2, 8)

    @task(4)
    def list_documents(self) -> None:
        self.client.get("/documents", headers=self.auth, name="/documents")

    @task(2)
    def dashboard(self) -> None:
        self.client.get(
            "/admin/routing-stats?days=7", headers=self.auth, name="/admin/routing-stats"
        )

    @task(2)
    def sessions(self) -> None:
        self.client.get("/chat/sessions", headers=self.auth, name="/chat/sessions")

    @task(1)
    def health(self) -> None:
        self.client.get("/healthz", name="/healthz")


class ChatUser(_DemoVisitor):
    weight = _weight("CHAT_WEIGHT", 3)
    wait_time = between(6, 15)

    @task
    def ask(self) -> None:
        body = {"message": random.choice(QUESTIONS)}
        start = time.perf_counter()
        first_token: float | None = None
        events_seen: list[str] = []
        sources_only = False
        error = ""
        with self.client.post(
            "/chat/stream",
            json=body,
            headers=self.auth,
            stream=True,
            name="/chat/stream",
            catch_response=True,
        ) as r:
            if r.status_code == 429:  # visitor over its own budget: designed behaviour
                r.success()
                _fire(self.environment, "SSE", "chat:rate_limited", 0)
                return
            if r.status_code != 200:
                r.failure(f"HTTP {r.status_code}")
                return
            event = ""
            try:
                for raw in r.iter_lines(decode_unicode=True):
                    line = raw or ""
                    if line.startswith("event:"):
                        event = line[6:].strip()
                        events_seen.append(event)
                    elif line.startswith("data:"):
                        data = line[5:].strip()
                        if event == "route" and json.loads(data).get("tier") == "none":
                            sources_only = True
                        elif event == "token" and first_token is None:
                            first_token = time.perf_counter()
                        elif event == "error":
                            error = json.loads(data).get("code", "unknown")
            except Exception as exc:  # broken stream
                r.failure(f"stream broke: {type(exc).__name__}")
                return
            if error:
                r.failure(f"error event: {error}")
            elif "done" not in events_seen:
                r.failure("stream ended without done")
            else:
                r.success()
        if error or "done" not in events_seen:
            return
        if first_token is not None:
            _fire(self.environment, "TTFT", "TTFT /chat/stream", (first_token - start) * 1000)
        tag = "chat:sources_only" if sources_only else "chat:answered"
        _fire(self.environment, "SSE", tag, (time.perf_counter() - start) * 1000)


class UploaderUser(HttpUser):
    weight = _weight("UPLOAD_WEIGHT", 1)
    wait_time = between(20, 40)
    poll_timeout = float(os.environ.get("INGEST_POLL_TIMEOUT", "120"))

    def on_start(self) -> None:
        password = os.environ.get("OWNER_PASSWORD", "")
        if not password:
            raise StopUser()  # owner flows need the password; skipped, not failed
        with self.client.post(
            "/auth/login", json={"password": password}, name="/auth/login", catch_response=True
        ) as r:
            if r.status_code != 200:
                r.failure(f"login: HTTP {r.status_code}")
                raise StopUser()
            self.auth = {"Authorization": f"Bearer {r.json()['token']}"}
            r.success()

    @task
    def upload_poll_delete(self) -> None:
        marker = uuid.uuid4().hex
        text = (
            f"# Load test note {marker}\n\nThis temporary note {marker} exists only to "
            "measure ingestion latency under load. It is deleted right after.\n"
        )
        files = {"file": (f"loadtest-{marker[:8]}.md", text.encode(), "text/markdown")}
        start = time.perf_counter()
        r = self.client.post(
            "/documents", files=files, headers=self.auth, name="/documents [upload]"
        )
        if r.status_code != 202:
            return
        doc_id = r.json()["id"]
        status = "pending"
        while time.perf_counter() - start < self.poll_timeout:
            time.sleep(2)
            p = self.client.get(f"/documents/{doc_id}", headers=self.auth, name="/documents/{id}")
            status = p.json().get("status", "?") if p.status_code == 200 else "?"
            if status in ("ready", "failed"):
                break
        elapsed = (time.perf_counter() - start) * 1000
        exc = None if status == "ready" else RuntimeError(f"ingest ended {status}")
        _fire(self.environment, "INGEST", "ingest time_to_ready", elapsed, exc)
        self.client.delete(
            f"/documents/{doc_id}", headers=self.auth, name="/documents/{id} [delete]"
        )


if os.environ.get("LOAD_SHAPE") == "stages":

    class StagesShape(LoadTestShape):
        """Ramp 0 -> USERS over 1/3 of DURATION, hold, then ramp down (overrides -u/-r/-t)."""

        users = int(os.environ.get("USERS", "10"))
        duration = int(os.environ.get("DURATION", "120"))

        def tick(self):  # type: ignore[no-untyped-def]
            t = self.get_run_time()
            third = self.duration / 3
            if t > self.duration:
                return None
            if t < third:
                return max(1, round(self.users * t / third)), 2
            if t < 2 * third:
                return self.users, 2
            return max(1, round(self.users * (self.duration - t) / third)), 2
