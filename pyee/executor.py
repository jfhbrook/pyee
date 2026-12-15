from collections.abc import Callable, Iterator
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from contextlib import contextmanager
from threading import Condition, local
from types import TracebackType
from typing import Any, Self

from pyee.base import EventEmitter

__all__ = ["ExecutorEventEmitter"]


_executor_context = local()


@contextmanager
def _handler_context(emitter_id: int) -> Iterator[None]:
    previous = getattr(_executor_context, "emitters", ())
    _executor_context.emitters = (*previous, emitter_id)
    try:
        yield
    finally:
        _executor_context.emitters = previous


def _run_handler(
    emitter_id: int,
    f: Callable,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    # A module-level callable keeps ProcessPoolExecutor's pickle requirements.
    with _handler_context(emitter_id):
        return f(*args, **kwargs)


class ExecutorEventEmitter(EventEmitter):
    """An event emitter class which runs handlers in a `concurrent.futures`
    executor.

    By default, this class creates a default `ThreadPoolExecutor`, but
    a custom executor may also be passed in explicitly to, for instance,
    use a `ProcessPoolExecutor` instead.

    This class runs all emitted events on the configured executor. Errors
    captured by the resulting Future are automatically emitted on the
    `error` event. This is unlike the EventEmitter, which have no error
    handling.

    The underlying executor may be shut down by calling the `shutdown`
    method. Alternately you can treat the event emitter as a context manager:

    ```py
    with ExecutorEventEmitter() as ee:
        # Underlying executor open

        @ee.on('data')
        def handler(data):
            print(data)

        ee.emit('event')

    # Underlying executor closed
    ```

    Since the function call is scheduled on an executor, emit is always
    non-blocking.

    No effort is made to ensure thread safety, beyond using an executor.

    Args:
        executor: Executor that runs handlers. `None` creates a
            `ThreadPoolExecutor`.
    """

    def __init__(self: Self, executor: Executor | None = None) -> None:
        super().__init__()
        if executor is not None:
            self._executor: Executor = executor
        else:
            self._executor = ThreadPoolExecutor()
        self._condition = Condition()
        self._pending = 0
        self._shutdown_requested = False

    def _emit_run(
        self: Self,
        f: Callable,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> None:
        with self._condition:
            if self._shutdown_requested and id(self) not in getattr(
                _executor_context, "emitters", ()
            ):
                raise RuntimeError("cannot schedule new futures after shutdown")
            self._pending += 1

        try:
            future: Future = self._executor.submit(
                _run_handler, id(self), f, args, kwargs
            )
        except BaseException:
            self._finish_handler()
            raise

        @future.add_done_callback
        def _callback(f: Future) -> None:
            try:
                with _handler_context(id(self)):
                    if f.cancelled():
                        return
                    exc: BaseException | None = f.exception()
                    if isinstance(exc, Exception):
                        self.emit("error", exc)
                    elif exc is not None:
                        raise exc
            finally:
                # A completed Future can still be dispatching an error handler.
                self._finish_handler()

    def _finish_handler(self: Self) -> None:
        with self._condition:
            self._pending -= 1
            if self._pending == 0:
                self._condition.notify_all()

    def shutdown(self: Self, wait: bool = True) -> None:
        """Call `shutdown` on the internal executor.

        Args:
            wait: Passed through to `Executor.shutdown`. `True` waits until
                handlers and their completion callbacks, including emitted
                errors and cascaded events, finish before closing the executor.
                `False` closes it immediately without waiting. Defaults to
                `True`.

        Raises:
            RuntimeError: A handler cannot wait for its own completion by
                calling `shutdown(wait=True)`. This requests non-waiting
                shutdown before raising.
        """
        if wait and id(self) in getattr(_executor_context, "emitters", ()):
            self.shutdown(wait=False)
            raise RuntimeError("cannot wait for shutdown from an event handler")

        with self._condition:
            self._shutdown_requested = True
            if wait:
                while self._pending:
                    self._condition.wait()

        self._executor.shutdown(wait=wait)

    def __enter__(self: Self) -> Self:
        return self

    def __exit__(
        self: Self,
        type: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        self.shutdown()
        return None
