from asyncio import AbstractEventLoop, Future, ensure_future, wait
from collections.abc import Callable
from inspect import isawaitable
from typing import Any, Self

from pyee.base import EventEmitter

__all__ = ["AsyncIOEventEmitter"]


class AsyncIOEventEmitter(EventEmitter):
    """An event emitter class which can run asyncio coroutines in addition to
    synchronous blocking functions. For example:

    ```py
    @ee.on('event')
    async def async_handler(*args, **kwargs):
        await returns_a_future()
    ```

    On emit, the event emitter schedules coroutines and other awaitables using
    `asyncio.ensure_future` and the configured event loop (defaults to
    `asyncio.get_event_loop()`).

    Unlike the case with the EventEmitter, all exceptions raised by
    event handlers are automatically emitted on the `error` event. This is
    important for asyncio coroutines specifically but is also handled for
    synchronous functions for consistency.

    When `loop` is specified, the supplied event loop will be used when
    scheduling work with `ensure_future`. Otherwise, the default asyncio
    event loop is used.

    For asyncio coroutine event handlers, calling emit is non-blocking.
    In other words, you do not have to await any results from emit, and the
    coroutine is scheduled in a fire-and-forget fashion.

    Args:
        loop: Optional event loop passed to `asyncio.ensure_future` when scheduling
            coroutine handlers.
    """

    def __init__(self: Self, loop: AbstractEventLoop | None = None) -> None:
        super().__init__()
        self._loop: AbstractEventLoop | None = loop
        self._waiting: set[Future] = set()

    def emit(
        self: Self,
        event: str,
        *args: Any,
        **kwargs: Any,
    ) -> bool:
        """Emit `event`, passing `*args` and `**kwargs` to each attached
        function or coroutine. Returns `True` if any functions are attached to
        `event`; otherwise returns `False`.

        Example:

        ```py
        ee.emit('data', '00101001')
        ```

        Assuming `data` is an attached function, this will call
        `data('00101001')'`.

        When executing coroutine handlers, their respective futures will be
        stored in a "waiting" state. These futures may be waited on or
        canceled with `wait_for_complete` and `cancel`, respectively; and
        their status may be checked via the `complete` property.

        Args:
            event: Event name to emit.
            args: Positional arguments passed to each handler.
            kwargs: Keyword arguments passed to each handler.

        Returns:
            `True` if any handlers are attached to `event`, otherwise
                `False`.

        Raises:
            Exception: When `event` is `"error"` and no handlers are
                attached, the first positional argument is raised if it is
                an `Exception`.
            PyeeError: When `event` is `"error"`, no handlers are attached,
                and the first positional argument is missing or is not an
                `Exception`.
        """
        return super().emit(event, *args, **kwargs)

    def _emit_run(
        self: Self,
        f: Callable,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> None:
        try:
            result: Any = f(*args, **kwargs)
        except Exception as exc:  # noqa
            self.emit("error", exc)
        else:
            if isinstance(result, Future):
                fut = result
            elif isawaitable(result):
                fut = ensure_future(result, loop=self._loop)
            else:
                return

            def callback(f: Future) -> None:
                self._waiting.discard(f)

                if f.cancelled():
                    return

                exc: BaseException | None = f.exception()
                if exc is not None:
                    self.emit("error", exc)

            fut.add_done_callback(callback)
            self._waiting.add(fut)

    async def wait_for_complete(self: Self) -> None:
        """Waits for all pending tasks to complete. For example:

        ```py
        @ee.on('event')
        async def async_handler(*args, **kwargs):
            await returns_a_future()

        # Triggers execution of async_handler
        ee.emit('data', '00101001')

        await ee.wait_for_complete()

        # async_handler has completed execution
        ```

        This is useful if you're attempting a graceful shutdown of your
        application and want to ensure all coroutines have completed execution
        beforehand.
        """
        while self._waiting:
            await wait(self._waiting)

    def cancel(self: Self) -> None:
        """
        Request cancellation of all pending tasks. For example:

        ```py
        @ee.on('event')
        async def async_handler(*args, **kwargs):
            await returns_a_future()

        # Triggers execution of async_handler
        ee.emit('data', '00101001')

        ee.cancel()

        await ee.wait_for_complete()

        # async_handler has finished cancellation cleanup
        ```

        This is useful if you're attempting to shut down your application and
        attempts at a graceful shutdown via `wait_for_complete` have failed.
        Tasks may perform asynchronous cleanup or suppress cancellation. They
        remain tracked until they finish, so `wait_for_complete` can await them
        and `complete` remains `False` while they are still running.
        """
        for fut in self._waiting:
            if not fut.done() and not fut.cancelled():
                fut.cancel()

    @property
    def complete(self: Self) -> bool:
        """
        When true, there are no pending tasks, and execution is complete.
        For example:

        ```py
        @ee.on('event')
        async def async_handler(*args, **kwargs):
            await returns_a_future()

        # Triggers execution of async_handler
        ee.emit('data', '00101001')

        # async_handler is still running, so this prints False
        print(ee.complete)

        await ee.wait_for_complete()

        # async_handler has completed execution, so this prints True
        print(ee.complete)
        ```

        Returns:
            `True` when no handler futures are pending, otherwise `False`.
        """
        # Cancelled futures are already finished and their callbacks cannot
        # schedule error handlers. Keep other futures tracked until their
        # callbacks have run, since those may schedule more work.
        return all(fut.cancelled() for fut in self._waiting)
