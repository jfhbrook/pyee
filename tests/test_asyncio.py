import asyncio
from asyncio import Future, get_running_loop, sleep, wait_for
from typing import NoReturn

import pytest
import pytest_asyncio.plugin  # noqa

try:
    from asyncio.exceptions import TimeoutError  # type: ignore
except ImportError:
    from concurrent.futures import TimeoutError  # type: ignore

from pyee.asyncio import AsyncIOEventEmitter


class PyeeTestError(Exception):
    pass


@pytest.mark.asyncio
async def test_emit() -> None:
    """Test that AsyncIOEventEmitter can handle wrapping
    coroutines
    """

    ee = AsyncIOEventEmitter(loop=get_running_loop())

    should_call: Future[bool] = Future(loop=get_running_loop())

    @ee.on("event")
    async def event_handler() -> None:
        should_call.set_result(True)

    ee.emit("event")

    result = await wait_for(should_call, 0.1)

    assert result is True

    await asyncio.sleep(0)
    assert ee.complete


@pytest.mark.asyncio
async def test_awaitable_result() -> None:
    """Track a custom awaitable returned by a synchronous handler."""
    ee = AsyncIOEventEmitter()
    error = PyeeTestError()
    errors: list[Exception] = []

    async def work() -> None:
        await sleep(0)
        raise error

    class Result:
        def __await__(self):
            return work().__await__()

    ee.on("event", Result)
    ee.on("error", errors.append)
    ee.emit("event")
    assert not ee.complete
    await ee.wait_for_complete()
    assert errors == [error]
    assert ee.complete


@pytest.mark.asyncio
async def test_once_emit() -> None:
    """Test that AsyncIOEventEmitter also wrap coroutines when
    using once
    """

    ee = AsyncIOEventEmitter(loop=get_running_loop())

    should_call: Future[bool] = Future(loop=get_running_loop())

    @ee.once("event")
    async def event_handler():
        should_call.set_result(True)

    ee.emit("event")

    result = await wait_for(should_call, 0.1)

    assert result is True


@pytest.mark.asyncio
async def test_error() -> None:
    """Test that AsyncIOEventEmitter can handle errors when
    wrapping coroutines
    """
    ee = AsyncIOEventEmitter(loop=get_running_loop())

    should_call: Future[bool] = Future(loop=get_running_loop())

    @ee.on("event")
    async def event_handler() -> NoReturn:
        raise PyeeTestError()

    @ee.on("error")
    def handle_error(exc):
        should_call.set_result(exc)

    ee.emit("event")

    result = await wait_for(should_call, 0.1)

    assert isinstance(result, PyeeTestError)


@pytest.mark.asyncio
async def test_future_canceled() -> None:
    """Test that AsyncIOEventEmitter can handle canceled Futures"""

    cancel_me: Future[bool] = Future(loop=get_running_loop())
    should_not_call: Future[None] = Future(loop=get_running_loop())

    ee = AsyncIOEventEmitter(loop=get_running_loop())

    @ee.on("event")
    async def event_handler() -> None:
        cancel_me.cancel()

    @ee.on("error")
    def handle_error(exc) -> None:
        should_not_call.set_result(None)

    ee.emit("event")

    try:
        await wait_for(should_not_call, 0.1)
    except TimeoutError:
        pass
    else:
        raise PyeeTestError()


@pytest.mark.asyncio
async def test_event_emitter_canceled() -> None:
    """Test that all running handlers in AsyncIOEventEmitter can be canceled"""

    ee = AsyncIOEventEmitter(loop=get_running_loop())

    should_not_call: Future[bool] = Future(loop=get_running_loop())

    @ee.on("event")
    async def event_handler():
        await sleep(1)
        should_not_call.set_result(True)

    ee.emit("event")

    await sleep(0)

    # event_handler should still be running
    assert not ee.complete

    # cancel all pending tasks, including event_handler
    ee.cancel()

    await sleep(0)

    # event_handler should be canceled
    assert ee.complete


@pytest.mark.asyncio
async def test_wait_for_complete() -> None:
    """Test waiting for all pending tasks in an AsyncIOEventEmitter to
    complete
    """

    ee = AsyncIOEventEmitter(loop=get_running_loop())

    @ee.on("event")
    async def event_handler():
        await sleep(0.1)

    ee.emit("event")

    await sleep(0)

    # event_handler should still be running
    assert not ee.complete

    # wait for event_handler to complete execution
    await ee.wait_for_complete()

    # event_handler should have finished execution
    assert ee.complete


@pytest.mark.asyncio
async def test_wait_for_complete_drains_cascading_handlers() -> None:
    """
    If a handler emits on another handler, we want those handlers to also complete
    before ee.wait_for_complete() returns.
    """

    ee = AsyncIOEventEmitter(loop=get_running_loop())

    child_started = asyncio.Event()
    release_child = asyncio.Event()
    child_done: Future[bool] = Future(loop=get_running_loop())

    @ee.on("parent")
    async def event_handler() -> None:
        # #mit the "child" event
        ee.emit("child")

    @ee.on("child")
    async def child_handler() -> None:
        # Notify the test that the child started
        child_started.set()

        # Await an asyncio event that allows the handler to complete
        await release_child.wait()

        # Mark as done
        child_done.set_result(True)

    # Since nothing is running, we should currently be "complete"
    assert ee.complete

    # Wait for all handlers to complete
    waiter = asyncio.create_task(ee.wait_for_complete())

    try:
        # Emit the parent event
        ee.emit("parent")

        # Wait for the child to start executing
        await child_started.wait()

        # process.nextTick lol
        await sleep(0)

        # The child should still be executing
        assert not waiter.done()

        # Should not yet be complete
        assert not ee.complete

        # Allow the child to complete execution
        release_child.set()

        # Now the waiter task should complete
        await waiter
    finally:
        # In an error scenario, close out blocking coroutines and wait for everything
        # manually
        release_child.set()
        ee.cancel()

        await asyncio.gather(waiter, return_exceptions=True)
        await sleep(0)

    # Child should have executed successfully
    assert child_done.done()
    assert child_done.result() is True

    # Assert the "complete" property is truthy
    assert ee.complete


@pytest.mark.asyncio
async def test_wait_for_complete_drains_async_error_handlers() -> None:
    """
    When an event raises an exception, the error handler should also complete before
    wait_for_complete returns
    """

    ee = AsyncIOEventEmitter(loop=get_running_loop())
    error_started = asyncio.Event()
    release_error = asyncio.Event()
    error_done: Future[Exception] = Future(loop=get_running_loop())

    @ee.on("event")
    async def event_handler() -> NoReturn:
        # Raise the error
        raise PyeeTestError()

    @ee.on("error")
    async def handle_error(exc: Exception) -> None:
        # Notify the test that the error handler started executing
        error_started.set()

        # Await an asyncio event that allows the handler to complete
        await release_error.wait()

        # Mark as done
        error_done.set_result(exc)

    # Since nothing is running, we should currently be "complete"
    assert ee.complete

    # Wait for all handlers, including error handlers, to complete
    waiter = asyncio.create_task(ee.wait_for_complete())

    try:
        # Emit the event
        ee.emit("event")

        # Wait for the error handler to start executing
        await error_started.wait()

        # process.nextTick lol
        await sleep(0)

        # The error handler should still be executing
        assert not waiter.done()

        # Should not yet be complete
        assert not ee.complete

        # Allow the error handler to complete execution
        release_error.set()

        # Now the waiter task should complete
        await waiter
    finally:
        # In an error scenario, close out blocking coroutines and wait for everything
        # manually
        release_error.set()
        ee.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        await sleep(0)

    # Error handler should have executed successfully
    assert error_done.done()
    assert isinstance(error_done.result(), PyeeTestError)

    # Assert the "complete" property is truthy
    assert ee.complete


@pytest.mark.asyncio
async def test_sync_error() -> None:
    """Test that regular functions have the same error handling as coroutines"""
    ee = AsyncIOEventEmitter(loop=get_running_loop())

    should_call: Future[Exception] = Future(loop=get_running_loop())

    @ee.on("event")
    def sync_handler():
        raise PyeeTestError()

    @ee.on("error")
    def handle_error(exc):
        should_call.set_result(exc)

    ee.emit("event")

    result = await wait_for(should_call, 0.1)

    assert isinstance(result, PyeeTestError)


@pytest.mark.asyncio
@pytest.mark.parametrize("raises_on_bool", [False, True])
@pytest.mark.parametrize("returns_future", [False, True])
async def test_error_does_not_check_exception_truthiness(
    raises_on_bool: bool, returns_future: bool
) -> None:
    class UntruthfulError(Exception):
        def __bool__(self) -> bool:
            if raises_on_bool:
                raise AssertionError("exception truthiness must not be evaluated")
            return False

    ee = AsyncIOEventEmitter()
    error = UntruthfulError("handler failed")
    received: list[Exception] = []
    ee.on("error", received.append)

    if returns_future:
        failed: Future[None] = Future(loop=get_running_loop())
        failed.set_exception(error)
        ee.on("event", lambda: failed)
    else:

        @ee.on("event")
        async def event_handler() -> NoReturn:
            raise error

    ee.emit("event")
    await ee.wait_for_complete()

    assert len(received) == 1
    assert received[0] is error
    assert ee.complete


@pytest.mark.asyncio
async def test_cancel_waits_for_handler_cleanup() -> None:
    ee = AsyncIOEventEmitter(loop=get_running_loop())
    handler_started = asyncio.Event()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_finished = asyncio.Event()
    waiter_started = asyncio.Event()

    @ee.on("event")
    async def event_handler() -> None:
        try:
            handler_started.set()
            await asyncio.Event().wait()
        finally:
            cleanup_started.set()
            await release_cleanup.wait()
            cleanup_finished.set()

    async def wait_for_handlers() -> None:
        waiter_started.set()
        await ee.wait_for_complete()

    waiter = None
    try:
        ee.emit("event")
        await wait_for(handler_started.wait(), 1)
        ee.cancel()
        await wait_for(cleanup_started.wait(), 1)

        complete_during_cleanup = ee.complete
        waiter = asyncio.create_task(wait_for_handlers())
        await wait_for(waiter_started.wait(), 1)

        assert (complete_during_cleanup, waiter.done()) == (False, False)

        release_cleanup.set()
        await wait_for(waiter, 1)
        assert cleanup_finished.is_set()
        assert ee.complete
    finally:
        release_cleanup.set()
        await wait_for(cleanup_finished.wait(), 1)
        if waiter is not None:
            await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancel_tracks_handler_that_suppresses_cancellation() -> None:
    ee = AsyncIOEventEmitter(loop=get_running_loop())
    handler_started = asyncio.Event()
    cancellation_observed = asyncio.Event()
    release_handler = asyncio.Event()
    handler_finished = asyncio.Event()
    waiter_started = asyncio.Event()

    @ee.on("event")
    async def event_handler() -> None:
        try:
            handler_started.set()
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellation_observed.set()
            await release_handler.wait()
            handler_finished.set()

    async def wait_for_handlers() -> None:
        waiter_started.set()
        await ee.wait_for_complete()

    waiter = None
    try:
        ee.emit("event")
        await wait_for(handler_started.wait(), 1)
        ee.cancel()
        await wait_for(cancellation_observed.wait(), 1)

        complete_during_handler = ee.complete
        waiter = asyncio.create_task(wait_for_handlers())
        await wait_for(waiter_started.wait(), 1)

        assert (complete_during_handler, waiter.done()) == (False, False)

        release_handler.set()
        await wait_for(waiter, 1)
        assert handler_finished.is_set()
        assert ee.complete
    finally:
        release_handler.set()
        await wait_for(handler_finished.wait(), 1)
        if waiter is not None:
            await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancel_drains_async_error_handler() -> None:
    ee = AsyncIOEventEmitter(loop=get_running_loop())
    handler_started = asyncio.Event()
    error_started = asyncio.Event()
    release_error = asyncio.Event()
    error_finished = asyncio.Event()
    waiter_started = asyncio.Event()
    received: list[Exception] = []
    error = PyeeTestError("cleanup failed")

    @ee.on("event")
    async def event_handler() -> None:
        try:
            handler_started.set()
            await asyncio.Event().wait()
        finally:
            raise error

    @ee.on("error")
    async def handle_error(exc: Exception) -> None:
        error_started.set()
        await release_error.wait()
        received.append(exc)
        error_finished.set()

    async def wait_for_handlers() -> None:
        waiter_started.set()
        await ee.wait_for_complete()

    waiter = None
    try:
        ee.emit("event")
        await wait_for(handler_started.wait(), 1)
        ee.cancel()

        # The task has failed, but its completion callback still has to emit
        # the error and schedule the asynchronous error handler.
        await sleep(0)
        complete_before_error_callback = ee.complete
        await wait_for(error_started.wait(), 1)
        complete_during_error_handler = ee.complete

        waiter = asyncio.create_task(wait_for_handlers())
        await wait_for(waiter_started.wait(), 1)
        assert (
            complete_before_error_callback,
            complete_during_error_handler,
            waiter.done(),
        ) == (False, False, False)

        release_error.set()
        await wait_for(waiter, 1)
        assert received == [error]
        assert ee.complete
    finally:
        release_error.set()
        await wait_for(error_finished.wait(), 1)
        if waiter is not None:
            await asyncio.gather(waiter, return_exceptions=True)
