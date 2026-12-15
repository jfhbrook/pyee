from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event, Thread
from time import sleep
from typing import Any
from unittest.mock import Mock

from pytest import LogCaptureFixture, mark, raises

from pyee.executor import ExecutorEventEmitter


class PyeeTestError(Exception):
    pass


def test_executor_emit():
    """Test that ExecutorEventEmitters can emit events."""
    with ExecutorEventEmitter() as ee:
        should_call = Mock()

        @ee.on("event")
        def event_handler():
            should_call(True)

        ee.emit("event")
        sleep(0.1)

        should_call.assert_called_once()


def test_executor_once():
    """Test that ExecutorEventEmitters also emit events for once."""
    with ExecutorEventEmitter() as ee:
        should_call = Mock()

        @ee.once("event")
        def event_handler():
            should_call(True)

        ee.emit("event")
        sleep(0.1)

        should_call.assert_called_once()


def test_executor_error():
    """Test that ExecutorEventEmitters handle errors."""
    with ExecutorEventEmitter() as ee:
        should_call = Mock()

        @ee.on("event")
        def event_handler():
            raise PyeeTestError()

        @ee.on("error")
        def handle_error(e):
            should_call(e)

        ee.emit("event")

        sleep(0.1)

        should_call.assert_called_once()


def test_executor_canceled_future(caplog: LogCaptureFixture) -> None:
    """Canceling a queued handler should not log a callback failure."""
    started = Event()
    release = Event()
    should_not_call = Mock()
    should_not_error = Mock()
    executor = ThreadPoolExecutor(max_workers=1)

    def block_worker() -> None:
        started.set()
        release.wait()

    try:
        executor.submit(block_worker)
        assert started.wait(timeout=5)

        ee = ExecutorEventEmitter(executor)
        ee.on("event", should_not_call)
        ee.on("error", should_not_error)
        assert ee.emit("event")

        executor.shutdown(wait=False, cancel_futures=True)
    finally:
        release.set()
        executor.shutdown(wait=True)

    should_not_call.assert_not_called()
    should_not_error.assert_not_called()
    assert not caplog.records


class FalseValuedExecutor(ThreadPoolExecutor):
    def __bool__(self) -> bool:
        return False


class EmptyExecutor(ThreadPoolExecutor):
    def __len__(self) -> int:
        return 0


class UntestableExecutor(ThreadPoolExecutor):
    def __bool__(self) -> bool:
        raise AssertionError("Executor truth value should not be tested")


@mark.parametrize(
    "executor_type", [FalseValuedExecutor, EmptyExecutor, UntestableExecutor]
)
def test_executor_preserves_supplied_executor(executor_type) -> None:
    executor = executor_type(max_workers=1)
    called = Event()
    try:
        with ExecutorEventEmitter(executor) as ee:
            assert ee._executor is executor
            ee.on("event", called.set)
            assert ee.emit("event")
            assert called.wait(timeout=5)
        with raises(RuntimeError):
            executor.submit(called.set)
    finally:
        executor.shutdown(wait=True)


class ObservedShutdownExecutor(ThreadPoolExecutor):
    """Observe the public shutdown call without requiring it before release."""

    def __init__(self, max_workers: int):
        super().__init__(max_workers=max_workers)
        self.closing = Event()

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        super().shutdown(wait=False, cancel_futures=cancel_futures)
        self.closing.set()
        if wait:
            super().shutdown(wait=True, cancel_futures=cancel_futures)


def start_shutdown(ee, method, entered, returned, errors):
    def close():
        entered.set()
        try:
            if method == "context":
                with ee:
                    pass
            elif method == "default":
                ee.shutdown()
            else:
                ee.shutdown(wait=method)
        except Exception as exc:
            errors.append(exc)
            raise
        finally:
            returned.set()

    thread = Thread(target=close, daemon=True)
    thread.start()
    return thread


@mark.parametrize("method", ["default", True, "context"])
@mark.parametrize("max_workers", [1, 2])
def test_executor_shutdown_reports_pending_error(method, max_workers):
    executor = ObservedShutdownExecutor(max_workers=max_workers)
    ee = ExecutorEventEmitter(executor)
    started, release, entered, returned = Event(), Event(), Event(), Event()
    failure = ValueError("worker failure")
    received: list[ValueError] = []
    shutdown_errors: list[Exception] = []

    @ee.on("event")
    def handler():
        started.set()
        assert release.wait(timeout=5)
        raise failure

    ee.on("error", received.append)
    thread = None
    try:
        assert ee.emit("event")
        assert started.wait(timeout=2)
        thread = start_shutdown(ee, method, entered, returned, shutdown_errors)
        assert entered.wait(timeout=2)
        # Original code closes the pool first; a repair may drain handlers first.
        # In both cases release is controlled here, not by the implementation.
        executor.closing.wait(timeout=0.2)
        release.set()
        assert returned.wait(timeout=2)
        thread.join(timeout=2)
        assert not thread.is_alive()
        assert shutdown_errors == []
        assert received == [failure]
    finally:
        release.set()
        if thread is not None:
            thread.join(timeout=2)
        executor.shutdown(wait=False)


class CallbackGatedExecutor(ObservedShutdownExecutor):
    def __init__(self):
        super().__init__(max_workers=1)
        self.callback_ready = Event()
        self.callback_release = Event()
        self.submitted_future: Future[Any] | None = None

    def submit(self, fn: Callable, /, *args: Any, **kwargs: Any) -> Future[Any]:
        future = super().submit(fn, *args, **kwargs)

        def pause_callback(_future):
            self.callback_ready.set()
            assert self.callback_release.wait(timeout=5)

        future.add_done_callback(pause_callback)
        self.submitted_future = future
        return future


def test_executor_shutdown_waits_for_completed_future_error_callback():
    executor = CallbackGatedExecutor()
    ee = ExecutorEventEmitter(executor)
    started, release, entered, returned = Event(), Event(), Event(), Event()
    failure = ValueError("completed future failure")
    received: list[ValueError] = []
    shutdown_errors: list[Exception] = []

    @ee.on("event")
    def handler():
        started.set()
        assert release.wait(timeout=5)
        raise failure

    ee.on("error", received.append)
    thread = None
    try:
        assert ee.emit("event")
        assert started.wait(timeout=2)
        release.set()
        assert executor.callback_ready.wait(timeout=2)
        assert executor.submitted_future is not None
        assert executor.submitted_future.done()
        assert received == []
        thread = start_shutdown(ee, True, entered, returned, shutdown_errors)
        assert entered.wait(timeout=2)
        executor.closing.wait(timeout=0.2)
        executor.callback_release.set()
        assert returned.wait(timeout=2)
        thread.join(timeout=2)
        assert not thread.is_alive()
        assert shutdown_errors == []
        assert received == [failure]
    finally:
        release.set()
        executor.callback_release.set()
        if thread is not None:
            thread.join(timeout=2)
        executor.shutdown(wait=False)


def test_executor_shutdown_waits_for_error_handler_cascade():
    executor = ObservedShutdownExecutor(max_workers=1)
    ee = ExecutorEventEmitter(executor)
    error_started, release, entered, returned = Event(), Event(), Event(), Event()
    child_finished = Event()
    failure = ValueError("cascade failure")
    received: list[ValueError] = []
    shutdown_errors: list[Exception] = []

    @ee.on("event")
    def handler():
        raise failure

    @ee.on("error")
    def on_error(exc):
        received.append(exc)
        error_started.set()
        assert release.wait(timeout=5)
        ee.emit("child")

    ee.on("child", child_finished.set)
    thread = None
    try:
        assert ee.emit("event")
        assert error_started.wait(timeout=2)
        thread = start_shutdown(ee, True, entered, returned, shutdown_errors)
        assert entered.wait(timeout=2)
        executor.closing.wait(timeout=0.2)
        release.set()
        assert returned.wait(timeout=2)
        thread.join(timeout=2)
        assert not thread.is_alive()
        assert shutdown_errors == []
        assert received == [failure]
        assert child_finished.is_set()
    finally:
        release.set()
        if thread is not None:
            thread.join(timeout=2)
        executor.shutdown(wait=False)


def test_executor_shutdown_waits_for_pending_success():
    executor = ObservedShutdownExecutor(max_workers=1)
    ee = ExecutorEventEmitter(executor)
    started, release, entered, returned = Event(), Event(), Event(), Event()
    received: list[str] = []
    shutdown_errors: list[Exception] = []

    @ee.on("event")
    def handler(value):
        started.set()
        assert release.wait(timeout=5)
        received.append(value)

    thread = None
    try:
        assert ee.emit("event", "queued result")
        assert started.wait(timeout=2)
        thread = start_shutdown(ee, True, entered, returned, shutdown_errors)
        assert entered.wait(timeout=2)
        assert not returned.is_set()
        executor.closing.wait(timeout=0.2)
        release.set()
        assert returned.wait(timeout=2)
        thread.join(timeout=2)
        assert not thread.is_alive()
        assert shutdown_errors == []
        assert received == ["queued result"]
    finally:
        release.set()
        if thread is not None:
            thread.join(timeout=2)
        executor.shutdown(wait=False)


def test_executor_shutdown_wait_false_remains_nonblocking():
    executor = ThreadPoolExecutor(max_workers=1)
    ee = ExecutorEventEmitter(executor)
    started, release, entered, returned = Event(), Event(), Event(), Event()
    finished = Event()
    shutdown_errors: list[Exception] = []

    @ee.on("event")
    def handler():
        started.set()
        assert release.wait(timeout=5)
        finished.set()

    thread = None
    try:
        assert ee.emit("event")
        assert started.wait(timeout=2)
        thread = start_shutdown(ee, False, entered, returned, shutdown_errors)
        assert returned.wait(timeout=2)
        assert not finished.is_set()
        assert shutdown_errors == []
        with raises(RuntimeError):
            ee.emit("event")
    finally:
        release.set()
        if thread is not None:
            thread.join(timeout=2)
        executor.shutdown(wait=True)
    assert finished.is_set()


def test_executor_shutdown_keeps_unhandled_error_reporting(caplog):
    executor = ObservedShutdownExecutor(max_workers=1)
    ee = ExecutorEventEmitter(executor)
    started, release, entered, returned = Event(), Event(), Event(), Event()
    failure = ValueError("unhandled failure")
    shutdown_errors: list[Exception] = []

    @ee.on("event")
    def handler():
        started.set()
        assert release.wait(timeout=5)
        raise failure

    thread = None
    try:
        assert ee.emit("event")
        assert started.wait(timeout=2)
        thread = start_shutdown(ee, True, entered, returned, shutdown_errors)
        assert entered.wait(timeout=2)
        executor.closing.wait(timeout=0.2)
        release.set()
        assert returned.wait(timeout=2)
        thread.join(timeout=2)
        assert not thread.is_alive()
        assert shutdown_errors == []
        assert any(
            record.exc_info and record.exc_info[1] is failure
            for record in caplog.records
        )
    finally:
        release.set()
        if thread is not None:
            thread.join(timeout=2)
        executor.shutdown(wait=False)


def test_executor_reentrant_shutdown_does_not_wait_for_its_handler():
    executor = ThreadPoolExecutor(max_workers=1)
    ee = ExecutorEventEmitter(executor)
    finished = Event()
    shutdown_errors: list[RuntimeError] = []

    @ee.on("event")
    def handler():
        try:
            ee.shutdown()
        except RuntimeError as exc:
            shutdown_errors.append(exc)
        finally:
            finished.set()

    try:
        assert ee.emit("event")
        assert finished.wait(timeout=2)
        assert len(shutdown_errors) == 1
        ee.shutdown()
    finally:
        executor.shutdown(wait=False)
