from functools import wraps
from typing import TYPE_CHECKING, Any, Callable

from celery.canvas import Signature

if TYPE_CHECKING:
    from celery import Celery


def build_noop_task_decorator(
    get_app: Callable[[], "Celery[Any]"],
) -> Callable[..., Any]:
    """Build the stand-in for `app.task` that the mocked dependencies install.

    The app is read at signature-building time rather than bound here, because the
    task modules are decorated once at import while the mocked app is replaced for
    every test.

    Binding it at all is what keeps a dispatch task's `.s(...).delay()` on the mock
    instead of on a broker: a signature naming a task the app does not know falls
    back to `app.send_task(name, args, kwargs)`, which is where a test reads the
    fan-out off.
    """

    def noop_decorator(*_, **__):
        def wrap(func):
            @wraps(func)
            def wrapper(*args, **kwargs):
                return func(*args, **kwargs)

            name = f"{func.__module__}.{func.__qualname__}"

            # A task that dispatches a canvas calls `.s()` on its stages, so the
            # stand-in has to answer with something a chain or chord can be built from.
            def build_signature(*a, **kw) -> Signature:
                return Signature(task=name, args=a, kwargs=kw, app=get_app())

            wrapper.name = name  # type: ignore[attr-defined]
            wrapper.s = build_signature  # type: ignore[attr-defined]
            return wrapper

        return wrap

    return noop_decorator
