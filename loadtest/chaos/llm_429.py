#!/usr/bin/env python3
"""Game-day fault: make a fraction of LLM calls fail by setting CHAOS_LLM_FAIL_RATE.

The API reads the rate at start-up, so this recreates the local API container (same
image, network, port bindings and --env-file) with ``-e CHAOS_LLM_FAIL_RATE=<rate>``.
Injected failures are synthetic retryable 503s raised before the provider is called (no
real Gemini/Groq quota is used for them): they retry, fall back and trip the circuit
breakers exactly like a provider returning 429/5xx, but count as
``llm_errors_total{kind="chaos"}``.

Usage (stdlib only):
  CHAOS_CONFIRM=1 python3 loadtest/chaos/llm_429.py --env-file .env.prodlocal --rate 1.0
  CHAOS_CONFIRM=1 python3 loadtest/chaos/llm_429.py --env-file .env.prodlocal --restore

Refuses unless CHAOS_CONFIRM=1 and the container name starts with ``docairag-``. The env
file is passed to docker by path; its contents are never read or printed here.
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request


def sh(*args: str) -> str:
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout.strip()


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--container", default="docairag-prod")
    p.add_argument("--env-file", required=True)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--rate", type=float, help="0..1 fraction of LLM attempts to fail")
    g.add_argument("--restore", action="store_true", help="recreate with the rate unset (0)")
    a = p.parse_args()
    if os.environ.get("CHAOS_CONFIRM") != "1":
        sys.exit("refusing: set CHAOS_CONFIRM=1")
    if not a.container.startswith("docairag-"):
        sys.exit(f"refusing: container {a.container!r} is not in the docairag-* allowlist")
    rate = 0.0 if a.restore else a.rate
    if rate is None or not 0.0 <= rate <= 1.0:
        sys.exit("--rate must be within 0..1")
    if not os.path.isfile(a.env_file):
        sys.exit(f"env file {a.env_file!r} not found")

    info = json.loads(sh("docker", "inspect", a.container))[0]
    image = info["Config"]["Image"]
    network = info["HostConfig"]["NetworkMode"]
    ports: list[str] = []
    for cport, binds in (info["HostConfig"].get("PortBindings") or {}).items():
        for b in binds or []:
            host = f"{b['HostIp']}:" if b.get("HostIp") else ""
            ports += ["-p", f"{host}{b['HostPort']}:{cport.split('/')[0]}"]
    port = next(
        (
            b["HostPort"]
            for bs in (info["HostConfig"].get("PortBindings") or {}).values()
            for b in bs or []
        ),
        "7860",
    )

    print(f"recreating {a.container} ({image}) with CHAOS_LLM_FAIL_RATE={rate}")
    sh("docker", "stop", "-t", "75", a.container)
    sh("docker", "rm", a.container)
    cmd = [
        "docker",
        "run",
        "-d",
        "--name",
        a.container,
        "--network",
        network,
        "--env-file",
        a.env_file,
        *ports,
        image,
    ]
    if rate > 0:
        cmd[3:3] = ["-e", f"CHAOS_LLM_FAIL_RATE={rate}"]
    sh(*cmd)

    url = f"http://127.0.0.1:{port}/healthz"
    for _ in range(90):
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    print(f"{a.container} healthy; chaos rate {rate}")
                    return 0
        except OSError:
            pass
        time.sleep(2)
    print(f"{a.container} did not become healthy; check `docker logs {a.container}`")
    return 1


if __name__ == "__main__":
    sys.exit(main())
