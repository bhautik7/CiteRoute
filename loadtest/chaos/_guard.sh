# shellcheck shell=bash
# Sourced by the chaos scripts. Refuses to act unless CHAOS_CONFIRM=1 and the target
# compose project is a local docairag-* project; sets CONTAINER for "$1" (service name).
set -euo pipefail
PROJECT="${CHAOS_PROJECT:-docairag-prod}"
if [ "${CHAOS_CONFIRM:-}" != "1" ]; then
  echo "refusing: set CHAOS_CONFIRM=1 to inject faults into project '$PROJECT'" >&2; exit 2
fi
case "$PROJECT" in
  docairag-*) ;;
  *) echo "refusing: project '$PROJECT' is not in the docairag-* allowlist" >&2; exit 2 ;;
esac
service="$1"
CONTAINER="$(docker ps -a --filter "label=com.docker.compose.project=$PROJECT" \
  --filter "label=com.docker.compose.service=$service" --format '{{.Names}}' | head -n1)"
if [ -z "$CONTAINER" ]; then
  echo "no '$service' container in compose project '$PROJECT'" >&2; exit 2
fi
