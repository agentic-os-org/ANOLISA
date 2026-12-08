"""Tests for daemon handler timeout enforcement and thread offload.

Every registered handler is a plain sync function doing blocking
SQLite/filesystem work. Running it inline on the event-loop thread makes
asyncio.wait_for unable to preempt it: an over-budget handler returns success
long after its advertised timeout and stalls every concurrent connection.
Sync handlers are now offloaded to a worker thread so timeout_ms is real.
"""

import asyncio
import threading
import time

from agent_sec_cli.daemon.protocol import DaemonRequest
from agent_sec_cli.daemon.registry import (
    HandlerResult,
    MethodRegistry,
    MethodSpec,
    dispatch_request,
)


def _registry(handler, *, timeout_ms):
    registry = MethodRegistry()
    registry.register(
        MethodSpec(
            method="test.method",
            handler=handler,
            lifecycle="test",
            timeout_ms=timeout_ms,
        )
    )
    return registry


def _request():
    return DaemonRequest(request_id="req-1", method="test.method")


def test_sync_handler_over_budget_returns_timeout():
    worker_finished = threading.Event()

    def slow_handler(_request, _runtime):
        time.sleep(0.6)
        worker_finished.set()
        return {"too": "late"}

    async def scenario():
        started = time.monotonic()
        response = await dispatch_request(
            _request(), _registry(slow_handler, timeout_ms=100), object()
        )
        return response, time.monotonic() - started, worker_finished.is_set()

    response, elapsed, worker_done_at_response = asyncio.run(scenario())

    assert response.ok is False
    assert response.error is not None
    assert response.error["code"] == "timeout"
    # The caller gets its deadline response while the worker thread keeps running:
    # a timeout bounds the response, not the underlying blocking call.
    assert elapsed < 0.4
    assert worker_done_at_response is False


def test_sync_handler_within_budget_succeeds():
    def fast_handler(_request, _runtime):
        return HandlerResult(data={"fine": True})

    response = asyncio.run(
        dispatch_request(_request(), _registry(fast_handler, timeout_ms=5000), object())
    )

    assert response.ok is True
    assert response.data == {"fine": True}


def test_sync_handler_runs_off_the_event_loop_thread():
    loop_thread = threading.get_ident()
    seen = {}

    def handler(_request, _runtime):
        seen["thread"] = threading.get_ident()
        return {"ok": True}

    runtime = object()
    response = asyncio.run(
        dispatch_request(_request(), _registry(handler, timeout_ms=5000), runtime)
    )

    assert response.ok is True
    assert seen["thread"] != loop_thread


def test_async_handler_is_awaited_on_the_event_loop():
    async def async_handler(_request, _runtime):
        return {"async": True}

    registry = _registry(async_handler, timeout_ms=5000)
    response = asyncio.run(dispatch_request(_request(), registry, object()))

    assert response.ok is True
    assert response.data == {"async": True}


def test_sync_handler_returning_awaitable_is_awaited():
    def handler(_request, _runtime):
        async def compute():
            await asyncio.sleep(0)
            return {"deferred": True}

        return compute()

    response = asyncio.run(
        dispatch_request(_request(), _registry(handler, timeout_ms=5000), object())
    )

    assert response.ok is True
    assert response.data == {"deferred": True}


def test_slow_sync_handler_does_not_block_concurrent_requests():
    def slow_handler(_request, _runtime):
        time.sleep(0.6)
        return {"slow": True}

    def fast_handler(_request, _runtime):
        return {"fast": True}

    registry = MethodRegistry()
    registry.register(
        MethodSpec(
            method="slow", handler=slow_handler, lifecycle="test", timeout_ms=100
        )
    )
    registry.register(
        MethodSpec(
            method="fast", handler=fast_handler, lifecycle="test", timeout_ms=1000
        )
    )

    async def scenario():
        slow_task = asyncio.create_task(
            dispatch_request(
                DaemonRequest(request_id="slow", method="slow"), registry, object()
            )
        )
        await asyncio.sleep(0.02)
        started = time.monotonic()
        fast_response = await dispatch_request(
            DaemonRequest(request_id="fast", method="fast"), registry, object()
        )
        fast_elapsed = time.monotonic() - started
        slow_response = await slow_task
        return fast_response, fast_elapsed, slow_response

    fast_response, fast_elapsed, slow_response = asyncio.run(scenario())

    assert fast_response.ok is True
    assert fast_elapsed < 0.3
    assert slow_response.ok is False
    assert slow_response.error is not None
    assert slow_response.error["code"] == "timeout"
