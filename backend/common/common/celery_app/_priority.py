from enum import IntEnum

# tasselo
# Priority levels a quorum queue dispatches in, `[0, BROKER_PRIORITY_LEVELS - 1]`. A
# value outside the range is clamped to it rather than rejected, which would silently
# merge two bands.
# https://www.rabbitmq.com/docs/quorum-queues
BROKER_PRIORITY_LEVELS = 32


class TaskPriority(IntEnum):
    """Band a task message rides in, higher dispatched ahead of lower.

    Quorum queues are the only kind loom declares, and on the RabbitMQ
    `RABBIT_IMAGE_VERSION` pins in `Rabbit/Dockerfile` they carry
    `BROKER_PRIORITY_LEVELS` strict priority levels. Strict means exactly that: there is
    no interleaving, so a sustained stream in a higher band delays every lower one for
    as long as it lasts. `x-max-priority` is what opts a *classic* queue into priorities
    and is ignored by quorum queues, so the number on the message is the whole
    mechanism.

    The bands fall into two groups. LOW, MEDIUM and HIGH are where work nobody asked
    for is ranked: the decision model answers in them for every intake object and every
    extracted file, and MEDIUM is what anything unranked falls back to. BULK_ACTION and
    INTERACTIVE_ACTION are above all three because somebody pressed something to
    produce them, and a press outranks a guess.

    MEDIUM is also what a publisher naming no band gets: it is `task_default_priority`,
    and `_send_persisting_task` passes it explicitly on the `app.send_task` path that
    setting does not reach. It therefore sits a step above the bottom rather than on it,
    so an unranked message outranks one the model ranked LOW. The rest are spaced four
    apart to leave room for a band between any two.

    Who is entitled to which band is written down in `Documentation/performance.md`.
    """

    LOW = 0
    MEDIUM = 4
    HIGH = 8
    BULK_ACTION = 12
    INTERACTIVE_ACTION = 16
