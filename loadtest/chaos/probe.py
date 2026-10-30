#!/usr/bin/env python3
"""Observe the API during a game-day scenario (stdlib only, read-only).

Prints /healthz/deep, the outcome of N chat questions as a fresh demo visitor (HTTP
status, route tier, error code, done, TTFT), and the alert-relevant series from /metrics.
METRICS_TOKEN is read from the environment (or --env-file, parsed in-process and never
printed).

  python3 loadtest/chaos/probe.py --env-file .env.prodlocal --chats 2
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

SERIES = re.compile(
    r"^(rag_degraded_total|llm_errors_total|llm_fallbacks_total|llm_circuit_open|"
    r"rate_limited_total|queue_depth|cache_\w+|http_requests_total\{[^}]*status=\"5"
    r"|http_requests_total\{[^}]*route=\"/chat/stream\")"
)


def req(
    url: str,
    method: str = "GET",
    body: dict | None = None,
    headers: dict | None = None,
    timeout: float = 60,
):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json", **(headers or {})}
    r = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        return urllib.request.urlopen(r, timeout=timeout)
    except urllib.error.HTTPError as e:
        return e


def token_from(env_file: str | None) -> str:
    if os.environ.get("METRICS_TOKEN"):
        return os.environ["METRICS_TOKEN"]
    if env_file:
        with open(env_file) as fh:
            for line in fh:
                if line.startswith("METRICS_TOKEN="):
                    return line.split("=", 1)[1].strip()
    return ""


def chat(base: str, auth: dict, question: str) -> str:
    start = time.perf_counter()
    r = req(f"{base}/chat/stream", "POST", {"message": question}, auth, timeout=120)
    if r.status != 200:
        return f"HTTP {r.status} {r.read()[:120]!r}"
    event, tier, err, done, ttft = "", "?", "", False, None
    for raw in r:
        line = raw.decode().rstrip("\n")
        if line.startswith("event:"):
            event = line[6:].strip()
            done = done or event == "done"
        elif line.startswith("data:"):
            d = json.loads(line[5:])
            if event == "route":
                tier = f"{d.get('tier')}/{d.get('model')}"
            elif event == "token" and ttft is None:
                ttft = time.perf_counter() - start
            elif event == "error":
                err = d.get("code", "?")
    t = f"{ttft:.1f}s" if ttft is not None else "-"
    return f"HTTP 200 route={tier} error={err or '-'} done={done} ttft={t}"


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--base", default="http://127.0.0.1:7860")
    p.add_argument("--env-file")
    p.add_argument("--chats", type=int, default=1)
    p.add_argument("--question", default="What does the circuit breaker do?")
    a = p.parse_args()
    if urlparse(a.base).hostname not in {"localhost", "127.0.0.1", "::1"}:
        sys.exit("refusing: probe only targets a local API")
    r = req(f"{a.base}/healthz/deep", timeout=15)
    print(f"healthz/deep: HTTP {r.status} {r.read().decode()[:200]}")
    if a.chats:
        r = req(f"{a.base}/auth/demo", "POST", timeout=15)
        if r.status != 200:
            print(f"demo token: HTTP {r.status}")
        else:
            auth = {"Authorization": f"Bearer {json.loads(r.read())['token']}"}
            for i in range(a.chats):
                print(f"chat {i + 1}: {chat(a.base, auth, a.question)}")
    tok = token_from(a.env_file)
    r = req(f"{a.base}/metrics", headers={"Authorization": f"Bearer {tok}"} if tok else {})
    if r.status != 200:
        print(f"metrics: HTTP {r.status}")
        return 0
    for line in r.read().decode().splitlines():
        if SERIES.match(line):
            print("  " + line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
