"""The broker-facing limits `init_celery_app` sets, which nothing else holds
together."""

from common.celery_app import TaskPriority, init_celery_app


def test_a_stuck_task_is_terminated_by_the_worker_rather_than_the_broker():
    """A delivery the broker reclaims on consumer_timeout does not count towards the
    queue's x-delivery-limit, so a task left to it is redelivered without end. The hard
    limit is what stops that, and the soft limit is only worth having if it fires inside
    it.

    consumer_timeout is the third term in the ordering and is rendered in
    `charts/templates/rabbit/configMap.yaml`, out of this test's reach.
    """
    conf = init_celery_app().conf

    assert conf.task_time_limit is not None
    assert 0 < conf.task_soft_time_limit < conf.task_time_limit


def test_a_publisher_naming_no_band_gets_the_middle_one():
    """Celery leaves `priority` unset otherwise and kombu publishes that as `0`, which
    is `LOW` -- the band that starves under strict dispatch."""
    assert init_celery_app().conf.task_default_priority == TaskPriority.MEDIUM


# sova
def test_the_control_mailbox_is_built_durable():
    """RabbitMQ denies transient non-exclusive queues, so the pidbox mailbox has to be
    declared durable or the whole control protocol fails.

    Reading `app.control` is what builds the `Mailbox`, and it takes
    `control_queue_durable` from the configuration at that moment -- so asserting on the
    mailbox rather than on the setting is what catches the assignment drifting below the
    first use of `app.control`.
    """
    app = init_celery_app()

    assert app.control.mailbox.queue_durable is True
    assert app.conf.event_queue_durable is True
