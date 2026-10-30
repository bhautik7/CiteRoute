from app.worker.celery_app import WORKER_ARGS, celery_app


def test_celery_configured_for_low_frequency_broker_polling() -> None:
    conf = celery_app.conf
    opts = conf.broker_transport_options
    assert opts["polling_interval"] >= 10  # BRPOP timeout: one idle command per interval
    assert opts["visibility_timeout"] >= 3600
    assert conf.worker_prefetch_multiplier == 1
    assert conf.task_ignore_result is True
    assert conf.result_backend is None
    assert conf.worker_enable_remote_control is False
    assert conf.worker_send_task_events is False
    assert set(WORKER_ARGS) == {"--without-gossip", "--without-mingle", "--without-heartbeat"}
