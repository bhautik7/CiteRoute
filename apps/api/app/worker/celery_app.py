from celery import Celery

from app.config import get_settings

_settings = get_settings()

celery_app = Celery(
    "docairag", broker=_settings.redis_url, backend=None, include=["app.worker.tasks"]
)
celery_app.conf.update(
    task_always_eager=_settings.celery_always_eager,
    task_eager_propagates=False,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_serializer="json",
    accept_content=["json"],
    broker_connection_retry_on_startup=True,
)
