"""supervisord event listener: stop the container when a program cannot stay up.

supervisord restarts programs on its own, so a broken program could otherwise loop forever
inside a container that looks healthy to the platform. This listener shuts supervisord
down (SIGTERM, so the other program still stops gracefully) when

* a program goes FATAL: it exited before ``startsecs`` ``startretries`` times in a row
  (for example a missing secret making the API refuse to start), or
* a program exited unexpectedly ``FLAP_MAX_EXITS`` times (default 5) within
  ``FLAP_WINDOW_SECONDS`` (default 600) after having started, i.e. it keeps crashing.

Before signalling it writes ``/tmp/supervisor-fatal``; infra/docker-entrypoint.sh then
exits 1, so the platform sees a failed container (Hugging Face shows a runtime error with
the logs; ``docker run --restart on-failure`` restarts it).

Speaks the supervisor event-listener protocol on stdin/stdout; logs to stderr.
Standard library only.
"""

import os
import signal
import sys
import time
from collections import defaultdict, deque

MARKER = "/tmp/supervisor-fatal"
FLAP_MAX_EXITS = int(os.environ.get("FLAP_MAX_EXITS", "5"))
FLAP_WINDOW_SECONDS = float(os.environ.get("FLAP_WINDOW_SECONDS", "600"))


def log(msg: str) -> None:
    print(f"[fatal_listener] {msg}", file=sys.stderr, flush=True)


def parse(line: str) -> dict[str, str]:
    return dict(token.split(":", 1) for token in line.split() if ":" in token)


def shutdown(reason: str) -> None:
    log(f"{reason}; stopping supervisord")
    with open(MARKER, "w") as f:
        f.write(reason)
    os.kill(os.getppid(), signal.SIGTERM)


def main() -> None:
    exits: dict[str, deque[float]] = defaultdict(deque)
    stopping = False
    while True:
        sys.stdout.write("READY\n")
        sys.stdout.flush()
        header = parse(sys.stdin.readline())
        payload = parse(sys.stdin.read(int(header.get("len", "0"))).split("\n", 1)[0])
        event = header.get("eventname", "")
        name = payload.get("processname", "?")
        if not stopping and event == "PROCESS_STATE_FATAL":
            stopping = True
            shutdown(f"program {name} entered FATAL (could not start)")
        elif not stopping and event == "PROCESS_STATE_EXITED" and payload.get("expected") == "0":
            now = time.monotonic()
            window = exits[name]
            window.append(now)
            while window and now - window[0] > FLAP_WINDOW_SECONDS:
                window.popleft()
            log(f"program {name} exited unexpectedly ({len(window)} in the window)")
            if len(window) >= FLAP_MAX_EXITS:
                stopping = True
                shutdown(f"program {name} exited {len(window)} times in {FLAP_WINDOW_SECONDS:.0f}s")
        sys.stdout.write("RESULT 2\nOK")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
