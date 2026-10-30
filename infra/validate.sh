#!/bin/sh
# Validate the observability-as-code under infra/ and docs/runbooks/.
#
#   infra/validate.sh            # static checks (python3 + PyYAML)
#   PROMTOOL=docker infra/validate.sh   # also promtool check config/rules + rule unit tests
#
# Static checks (infra/validate.py): YAML/JSON parse, every alert has severity, summary,
# description and a runbook_url to an existing docs/runbooks/<alert>.md with all sections,
# and every metric/label used in dashboards, alerts and recording rules exists in
# apps/api/app/metrics.py. promtool runs when PROMTOOL is set: "docker" (uses the pinned
# prom/prometheus image), or a path to a promtool binary; a promtool on PATH is used too.
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
PYTHON=${PYTHON:-python3}
# keep in sync with the prometheus image in infra/docker-compose.yml
PROM_IMAGE=${PROM_IMAGE:-prom/prometheus:v3.13.5}

# STATIC=0 skips the python checks (make validate-infra runs them in the dev image)
if [ "${STATIC:-1}" != 0 ]; then
  "$PYTHON" "$ROOT/infra/validate.py"
fi

if [ -z "${PROMTOOL:-}" ] && command -v promtool >/dev/null 2>&1; then
  PROMTOOL=promtool
fi

if [ -n "${PROMTOOL:-}" ]; then
  if [ "$PROMTOOL" = docker ]; then
    run_promtool() {
      docker run --rm -v "$ROOT/infra:/infra:ro" --entrypoint promtool "$PROM_IMAGE" "$@"
    }
    dir=/infra
  else
    run_promtool() { "$PROMTOOL" "$@"; }
    dir=$ROOT/infra
  fi
  # --syntax-only: the scrape config's credentials file only exists inside the container
  run_promtool check config --syntax-only "$dir/prometheus.yml"
  run_promtool check rules "$dir/grafana/alerts.yaml"
  (cd "$ROOT/infra/grafana" && run_promtool test rules "$dir/grafana/alerts.test.yaml")
else
  echo "validate: promtool not run (set PROMTOOL=docker or install promtool)"
fi
echo "validate: all checks passed"
