"""Celery app: Redis broker (Upstash in production), no result backend.

Upstash's free tier bills every Redis command, and an idle Celery worker is the biggest
consumer, so the settings below keep idle chatter to roughly one command per
``CELERY_BROKER_POLLING_INTERVAL_SECONDS``:

* ``polling_interval`` (transport option): kombu's Redis transport uses it as the BRPOP
  timeout, i.e. how long one blocking pop waits on an empty queue. The default (1 s) is
  ~86k commands/day per idle worker; 30 s is ~2.9k. It does not delay pickup: BRPOP
  returns as soon as a task is pushed.
* ``visibility_timeout``: an unacked task (``acks_late``) is redelivered after this long,
  so it must exceed the longest ingestion run; kept at kombu's 1 h default, explicit.
* ``socket_keepalive``: lets the OS detect dead TLS connections without Redis commands.
* ``worker_prefetch_multiplier=1``: one reserved task per process; long ingestion tasks
  are not hoarded by one worker (and nothing extra sits unacked in Redis).
* No result backend + ``task_ignore_result``: no result keys written or polled.
* ``worker_enable_remote_control=False``: no pidbox (broadcast) queue, which the worker
  would otherwise consume; ``celery inspect``/``control`` are unavailable as a result.
* ``worker_send_task_events`` / ``task_send_sent_event`` off: no event messages.
* ``broker_pool_limit``: few producer connections (Upstash also caps connections).

Gossip, mingle and heartbeat are worker command-line switches, not settings; their
traffic (worker heartbeat events every 2 s, startup sync, peer gossip) only helps
multi-worker clusters. Start the worker with them off (see ``WORKER_ARGS`` and the README):

    celery -A app.worker.celery_app worker --without-gossip --without-mingle --without-heartbeat

Observability: the worker logs JSON lines (``app.logging_config``; handling Celery's
``setup_logging`` signal also stops Celery from replacing the root handlers) and, when
an OTLP endpoint is configured, sets up tracing in every worker process after the fork
(``worker_process_init``, sent by the prefork and solo pools). The Celery instrumentation
extracts the ``traceparent`` header the API injected on publish, so each task span is a
child of the request that enqueued it.
"""

from typing import Any

from celery import Celery, signals

from app import telemetry
from app.config import get_settings
from app.logging_config import configure_logging

# Command-line switches the worker should be started with (see module docstring).
WORKER_ARGS = ("--without-gossip", "--without-mingle", "--without-heartbeat")
SERVICE_NAME = "docairag-worker"

_settings = get_settings()

celery_app = Celery(
    "docairag", broker=_settings.redis_url, backend=None, include=["app.worker.tasks"]
)
celery_app.conf.update(
    task_always_eager=_settings.celery_always_eager,
    task_eager_propagates=False,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    task_ignore_result=True,
    worker_prefetch_multiplier=1,
    task_serializer="json",
    accept_content=["json"],
    broker_connection_retry_on_startup=True,
    broker_pool_limit=4,
    broker_transport_options={
        "polling_interval": _settings.celery_broker_polling_interval_seconds,
        "visibility_timeout": _settings.celery_visibility_timeout_seconds,
        "socket_keepalive": True,
    },
    worker_enable_remote_control=False,
    worker_send_task_events=False,
    task_send_sent_event=False,
)


@signals.setup_logging.connect
def _setup_worker_logging(**_: Any) -> None:
    configure_logging(SERVICE_NAME)


@signals.worker_process_init.connect
def _setup_worker_telemetry(**_: Any) -> None:
    # after the fork: the span processor's export thread must start in the child
    telemetry.setup_telemetry(SERVICE_NAME)
