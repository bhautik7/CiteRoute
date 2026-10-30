#!/bin/sh
# Assemble the Hugging Face Space repository contents in OUT_DIR:
#
#   infra/hf-space/assemble.sh OUT_DIR
#
# The Space builds `Dockerfile` at its root with the Space root as the build context, so
# the tree mirrors the repository paths the production Dockerfile copies from
# (apps/api/..., infra/..., docs/demo-corpus), plus:
#   Dockerfile     <- apps/api/Dockerfile
#   .dockerignore  <- .dockerignore (repo root)
#   README.md      <- infra/hf-space/README.md (Space front matter: sdk docker, port 7860)
# The repository README is not shipped. Used by .github/workflows/deploy.yml and the CI
# docker-build job (which builds the image from this tree, as the Space will).
set -eu

if [ "$#" -ne 1 ]; then
  echo "usage: $0 OUT_DIR" >&2
  exit 2
fi
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
OUT=$1
if [ -e "$OUT" ] && [ -n "$(ls -A "$OUT" 2>/dev/null)" ]; then
  echo "assemble: $OUT exists and is not empty" >&2
  exit 1
fi
mkdir -p "$OUT/apps/api" "$OUT/infra" "$OUT/docs"

cp "$ROOT/apps/api/Dockerfile" "$OUT/Dockerfile"
cp "$ROOT/.dockerignore" "$OUT/.dockerignore"
cp "$ROOT/infra/hf-space/README.md" "$OUT/README.md"

for f in pyproject.toml requirements.lock alembic.ini; do
  cp "$ROOT/apps/api/$f" "$OUT/apps/api/$f"
done
for d in alembic app scripts; do
  cp -R "$ROOT/apps/api/$d" "$OUT/apps/api/$d"
done
cp -R "$ROOT/docs/demo-corpus" "$OUT/docs/demo-corpus"
cp "$ROOT/infra/supervisord.conf" "$ROOT/infra/supervisor_fatal_listener.py" \
  "$ROOT/infra/docker-entrypoint.sh" "$OUT/infra/"
chmod 0755 "$OUT/infra/docker-entrypoint.sh"

# no caches or local artefacts in the Space repository
find "$OUT" \( -name __pycache__ -o -name .mypy_cache -o -name .pytest_cache \
  -o -name .ruff_cache \) -type d -prune -exec rm -rf {} +
find "$OUT" \( -name '*.pyc' -o -name .DS_Store \) -type f -delete

echo "assemble: Space tree written to $OUT ($(find "$OUT" -type f | wc -l | tr -d ' ') files)"
