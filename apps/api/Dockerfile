# syntax=docker/dockerfile:1
#
# Production image: the FastAPI app (uvicorn, one worker) and the Celery ingestion worker
# in one container under supervisord, as a Hugging Face Docker Space expects (one port,
# 7860, non-root uid 1000, writable paths under /home/user and /tmp only).
#
# Build context is the REPOSITORY ROOT (the root .dockerignore whitelists what is sent):
#
#   docker build -f apps/api/Dockerfile -t docairag-api .        # or: make prod-image
#
# The Space repository gets the same layout from infra/hf-space/assemble.sh (this file as
# its root Dockerfile), so the image built here is the one the Space builds.
# Nothing secret is baked in: every key comes from the environment at run time
# (docs/deploy.md lists them).

ARG PYTHON_IMAGE=python:3.12-slim-trixie

# ---- build: resolve and install the runtime dependencies into a venv ----------------
FROM ${PYTHON_IMAGE} AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
COPY apps/api/pyproject.toml apps/api/requirements.lock /tmp/build/
# Runtime dependencies only (no dev extras, no optional fastembed), held to the lock.
RUN python - <<'PY' > /tmp/build/requirements.txt
import tomllib
project = tomllib.load(open("/tmp/build/pyproject.toml", "rb"))["project"]
print("\n".join(project["dependencies"] + ["supervisor"]))
PY
RUN pip install -r /tmp/build/requirements.txt -c /tmp/build/requirements.lock \
    && pip check
# Optional local cross-encoder reranker (fastembed + ONNX model download at first use,
# about +100 MB). Off by default: build with --build-arg EXTRAS=rerank-local to add it.
ARG EXTRAS=""
RUN if [ -n "$EXTRAS" ]; then \
      python -c "import sys, tomllib; o = tomllib.load(open('/tmp/build/pyproject.toml', 'rb'))['project']['optional-dependencies']; print('\n'.join(d for e in sys.argv[1].split(',') for d in o[e.strip()]))" "$EXTRAS" > /tmp/build/extras.txt \
      && pip install -r /tmp/build/extras.txt -c /tmp/build/requirements.lock && pip check; \
    fi
# Bake the chunker's tokenizer vocabulary in, so ingestion never downloads it at run time.
ENV TIKTOKEN_CACHE_DIR=/opt/tiktoken-cache
RUN python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')"

# ---- runtime ------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime
# Hugging Face runs Docker Spaces as uid 1000; use the same user locally.
RUN useradd --create-home --uid 1000 --shell /bin/bash user
COPY --from=build /opt/venv /opt/venv
COPY --from=build /opt/tiktoken-cache /opt/tiktoken-cache
ENV PATH=/opt/venv/bin:$PATH \
    HOME=/home/user \
    PYTHONPATH=/home/user/app \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TIKTOKEN_CACHE_DIR=/opt/tiktoken-cache \
    APP_ENV=production \
    PORT=7860 \
    PROMETHEUS_MULTIPROC_DIR=/tmp/prometheus \
    LOCAL_STORAGE_DIR=/tmp/docairag-objects \
    DEMO_CORPUS_DIR=/home/user/app/demo-corpus
WORKDIR /home/user/app
COPY --chown=user:user apps/api/alembic.ini apps/api/pyproject.toml ./
COPY --chown=user:user apps/api/alembic ./alembic
COPY --chown=user:user apps/api/app ./app
COPY --chown=user:user apps/api/scripts ./scripts
COPY --chown=user:user docs/demo-corpus ./demo-corpus
COPY --chown=user:user infra/supervisord.conf infra/supervisor_fatal_listener.py /home/user/supervisor/
COPY --chown=user:user --chmod=0755 infra/docker-entrypoint.sh /home/user/docker-entrypoint.sh
USER user
EXPOSE 7860
# Liveness only (/healthz touches no dependency). Hugging Face uses its own probe on the
# port; this one serves `docker run` and `docker ps`.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT', '7860'), timeout=4)" || exit 1
ENTRYPOINT ["/home/user/docker-entrypoint.sh"]
CMD ["supervisord", "-c", "/home/user/supervisor/supervisord.conf"]
