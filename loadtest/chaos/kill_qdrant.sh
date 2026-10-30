#!/usr/bin/env bash
# Game-day fault: stop the qdrant container of a local docairag-* compose project.
# Usage: CHAOS_CONFIRM=1 [CHAOS_PROJECT=docairag-prod] loadtest/chaos/kill_qdrant.sh [down|restore|status]
# restore = docker start (data volume is untouched); always run it after the scenario.
# shellcheck source=loadtest/chaos/_guard.sh
source "$(dirname "$0")/_guard.sh" qdrant
case "${1:-down}" in
  down)    docker stop "$CONTAINER" >/dev/null && echo "stopped $CONTAINER (restore: $0 restore)" ;;
  restore) docker start "$CONTAINER" >/dev/null && echo "started $CONTAINER" ;;
  status)  docker inspect -f '{{.Name}} {{.State.Status}}' "$CONTAINER" ;;
  *) echo "usage: $0 [down|restore|status]" >&2; exit 2 ;;
esac
