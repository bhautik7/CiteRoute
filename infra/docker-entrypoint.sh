#!/bin/sh
# Entrypoint of the production image (apps/api/Dockerfile).
#
# 1. Recreates PROMETHEUS_MULTIPROC_DIR empty. The API and the Celery worker both write
#    their metrics there and the API's /metrics merges them; values left over from a
#    previous run would corrupt the counters (README "Metrics").
# 2. With RUN_MIGRATIONS=1, runs `alembic upgrade head` once before anything starts
#    (retried a few times: a suspended Neon database can take seconds to wake). The
#    migration takes a Postgres advisory lock (alembic/env.py), so a concurrent manual run
#    waits instead of racing. A failure exits non-zero and the container does not start.
# 3. Runs the command (default: supervisord with the API and the worker) as a child, so
#    its exit status can be turned into the container's: when a program keeps crashing,
#    infra/supervisor_fatal_listener.py stops supervisord and leaves a marker, and the
#    container then exits 1 for the platform to restart or flag it.
#
# Any other command runs directly, e.g. a one-off `alembic upgrade head` or
# `python -m scripts.seed_demo` (docs/deploy.md).
set -eu

FATAL_MARKER=/tmp/supervisor-fatal

prepare_metrics_dir() {
  dir=${PROMETHEUS_MULTIPROC_DIR:-}
  [ -n "$dir" ] || return 0
  case "$dir" in
    /tmp/?*|/home/user/?*) ;;
    *) echo "entrypoint: refusing to clear PROMETHEUS_MULTIPROC_DIR=$dir (use /tmp/...)" >&2; exit 1 ;;
  esac
  rm -rf "$dir"
  mkdir -p "$dir"
}

run_migrations() {
  attempts=${MIGRATION_ATTEMPTS:-5}
  n=1
  while :; do
    echo "entrypoint: alembic upgrade head (attempt $n/$attempts)"
    if alembic upgrade head; then
      return 0
    fi
    if [ "$n" -ge "$attempts" ]; then
      echo "entrypoint: migrations failed after $attempts attempts" >&2
      exit 1
    fi
    n=$((n + 1))
    sleep 5
  done
}

if [ "$#" -eq 0 ]; then
  set -- supervisord -c /home/user/supervisor/supervisord.conf
fi

if [ "$1" != supervisord ]; then
  # one-off commands (seed_demo, ...) record metrics too: make sure the directory exists,
  # without clearing it (a running API/worker may share it)
  if [ -n "${PROMETHEUS_MULTIPROC_DIR:-}" ]; then
    mkdir -p "$PROMETHEUS_MULTIPROC_DIR"
  fi
  exec "$@"
fi

prepare_metrics_dir
rm -f "$FATAL_MARKER"
if [ "${RUN_MIGRATIONS:-0}" = 1 ]; then
  run_migrations
fi

"$@" &
child=$!
trap 'kill -TERM "$child" 2>/dev/null' TERM INT
status=0
wait "$child" || status=$?
# a trapped signal interrupts wait while supervisord is still shutting down: wait again
if kill -0 "$child" 2>/dev/null; then
  status=0
  wait "$child" || status=$?
fi
if [ -f "$FATAL_MARKER" ]; then
  echo "entrypoint: $(cat "$FATAL_MARKER"); exiting 1" >&2
  exit 1
fi
exit "$status"
