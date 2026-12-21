"""Exercise uncertain event and registration cleanup against the Service."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_client
from aw_sdk import AwError, Task
from aw_sdk._cleanup import shutdown
from aw_sdk.control import Controller
from aw_sdk.transport import rpc


class CleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.fixture = test_client.Lifecycle()
        await self.fixture.asyncSetUp()
        self.addAsyncCleanup(self.fixture.asyncTearDown)
        await self.fixture.start()
        self.instance = self.fixture.instance(availability="required")
        await self.instance.connect()
        self.task = await self.instance.task()

    async def test_listener_recovers_released_registration_in_same_service(self) -> None:
        instance = self.instance
        instance.reconnect_ms = 100
        instance.listen(automatic=True)
        await self.fixture.until(lambda: instance.application_id)
        for _ in range(2):
            previous = instance.connection
            # Release the root at the Service only, leaving the listener's handle stale.
            await instance._release_registration(previous.copy())
            await self.fixture.until(
                lambda: instance.state == "ready" and instance.connection is not previous
            )
            self.assertEqual(instance.connection["identity"], previous["identity"])
            self.assertNotEqual(instance.connection["handle"], previous["handle"])
            async with await instance.task() as task:
                self.assertTrue(task._active_scope())
        self.assertFalse(self.task._active_scope())
        await self.task.close()
        status = await rpc(self.fixture.endpoint, None, {"method": "status"}, 500)
        self.assertEqual(status["result"]["bindings"], 1)

    async def test_late_poll_timeout_preserves_replacement_task(self) -> None:
        instance = self.instance
        instance.reconnect_ms = 100
        instance.listen(automatic=True)
        await self.fixture.until(lambda: instance.application_id)
        call = instance.controller.call
        task = next_poll = None

        async def late_timeout(command):
            nonlocal task, next_poll
            reply = await call(command)
            if command["action"] == "poll":
                if task is not None:
                    next_poll = command
                elif command["handle"] is None:
                    # The application reconnects before the old poll reports its timeout.
                    await instance.connect()
                    task = await instance.task()
                    raise AwError("ETIMEDOUT", unavailable=True, request_sent=True)
            return reply

        with patch.object(instance.controller, "call", late_timeout):
            await instance._release_registration(instance.connection.copy())
            await self.fixture.until(lambda: next_poll is not None)
        self.assertEqual(next_poll["handle"], task.connection["handle"])
        self.assertIs(instance.connection, task.connection)
        self.assertTrue(task._active_scope())
        await task.call({"method": "status"})
        await task.close()

    async def test_listener_confirms_terminal_state_for_the_current_handle(self) -> None:
        instance = self.instance
        connection = instance.connection
        with patch.object(Controller, "loop", return_value=None):
            instance.listen(automatic=True)
        controller = instance.controller
        await controller.cycle()
        for snapshot in (
            {"state": "closing", "handle": connection["handle"]},
            {"state": "released", "handle": {"wrong": "registration"}},
        ):
            with (
                patch.object(controller, "call", side_effect=AwError("sdk_control_not_ready")),
                patch.object(instance, "_registration", return_value=snapshot),
                self.assertRaisesRegex(AwError, "^sdk_control_not_ready$"),
            ):
                await controller.poll()
            self.assertIs(instance.connection, connection)
            self.assertTrue(self.task._active_scope())

    async def test_pending_detach_precedes_recovery_of_released_registration(self) -> None:
        await self.task.close()
        instance = self.instance
        # Drive each poll explicitly so the detach arrives between two polls.
        with patch.object(Controller, "loop", return_value=None):
            instance.listen(automatic=True)
        controller = instance.controller
        await controller.cycle()
        await instance._release_registration(instance.connection.copy())
        await controller.call({
            "action": "request",
            "application_id": instance.application_id,
            "request_id": "detach",
            "intent": "detach",
            "timeout_ms": 3000,
        })
        await controller.cycle()
        await controller.cycle()
        self.assertFalse(controller.enabled)
        self.assertEqual(instance.state, "detached")
        self.assertIsNone(instance.connection)

    async def test_failed_event_drain_fences_only_its_task(self) -> None:
        sibling = await self.instance.task()
        original = ValueError("native failure")
        with (
            patch.object(self.task, "_invoke_step", side_effect=original),
            patch.object(self.task, "close_event", side_effect=AwError("event_reply_unavailable")),
            self.assertRaises(ValueError) as raised,
        ):
            await self.task.invoke_native({}, {})
        self.assertIs(raised.exception, original)
        self.assertFalse(self.task._active_scope())
        with self.assertRaises(AwError):
            await self.task.call({"method": "status"})
        self.assertTrue(sibling._active_scope())
        await sibling.call({"method": "status"})

    async def test_event_cleanup_transport_failure_preserves_healthy_siblings_on_service(self) -> None:
        import os

        sibling = await self.instance.task()
        hook = self.task.routes["hooks"][0]
        payload = {**test_client.FIXTURE["native_before"], "cwd": os.getcwd()}
        offline = f"{self.fixture.endpoint}.offline"
        os.rename(self.fixture.endpoint, offline)
        try:
            with self.assertLogs("aw_sdk.client", level="WARNING"):
                await self.task.abort_event(hook, payload)
        finally:
            os.rename(offline, self.fixture.endpoint)
        self.assertFalse(self.task._active_scope())
        with self.assertRaises(AwError) as fenced:
            await self.task.call({"method": "status"})
        self.assertTrue(fenced.exception.unavailable)
        self.assertEqual(self.instance.state, "ready")
        self.assertTrue(sibling._active_scope())
        self.assertIsNone(sibling.connection_error)
        code, _, _ = await sibling.invoke_native(hook, payload)
        self.assertEqual(code, 0)
        await asyncio.gather(self.task.close(), sibling.close())

    async def test_rejected_input_never_opened_an_event(self) -> None:
        with patch.object(self.task, "close_event", side_effect=AwError("sdk_input_invalid")):
            await self.task.abort_event({}, {})
        self.assertTrue(self.task._active_scope())

    async def test_root_drains_children_after_repeated_release_failure(self) -> None:
        sibling = await self.instance.task()
        failed = self.task.binding["instance_id"]
        attempts = []

        async def unavailable(endpoint, identity, operation, timeout_ms):
            if operation["method"] == "release_instance":
                attempts.append(operation["instance_id"])
                if attempts[-1] == failed:
                    raise AwError("event_reply_unavailable")
            return await rpc(endpoint, identity, operation, timeout_ms)

        with patch("aw_sdk.client.rpc", unavailable):
            await self.task.close_attachment()
            await self.instance.close()
        self.assertCountEqual(attempts, [failed, failed, sibling.binding["instance_id"]])
        self.assertTrue(self.task.closed and sibling.closed)
        self.assertFalse(self.instance.tasks)
        self.assertFalse(self.instance._releases)
        self.assertEqual(self.instance.state, "closed")
        status = await rpc(self.fixture.endpoint, None, {"method": "status"}, 500)
        self.assertEqual(status["result"]["bindings"], 0)

    async def test_unconfirmed_root_keeps_its_handle_and_pending_child_for_retry(self) -> None:
        connection = self.instance.connection
        with patch("aw_sdk.client.rpc", side_effect=AwError("event_reply_unavailable")):
            await self.task.close_attachment()
            for reply in (
                {"state": "closing", "handle": connection["handle"]},
                {"state": "released", "handle": {"wrong": "registration"}},
            ):
                # The earlier child failure stays unresolved and precedes the root.
                with patch.object(self.instance, "_registration", return_value=reply):
                    with (
                        self.assertRaisesRegex(AwError, "event_reply_unavailable"),
                        self.assertLogs("aw_sdk._cleanup", level="WARNING") as logs,
                    ):
                        await self.instance.close()
                self.assertIn("cause=release_not_confirmed", logs.output[-1])
        self.assertFalse(connection.get("released"))
        self.assertIn(self.task, self.instance.tasks)
        self.assertIn(self.task, self.instance._releases)
        await self.instance.close()
        self.assertTrue(connection["released"])
        self.assertTrue(self.task.closed)

    async def test_lost_root_acknowledgement_is_retried_with_original_handle(self) -> None:
        release = self.instance._registration
        connection = self.instance.connection

        async def lost(identity, command):
            await release(identity, command)
            raise AwError("ETIMEDOUT", unavailable=True, request_sent=True)

        with (
            patch.object(self.instance, "_registration", lost),
            self.assertLogs(level="WARNING"),
        ):
            await self.instance.close()
        self.assertFalse(connection.get("released"))
        await self.instance.close()
        self.assertTrue(connection["released"])

    async def test_shutdown_cancellation_survives_child_failure_and_root_drain(self) -> None:
        entered, resume = asyncio.Event(), asyncio.Event()

        async def delayed(endpoint, identity, operation, timeout_ms):
            if operation["method"] == "release_instance":
                entered.set()
                await resume.wait()
                raise AwError("event_reply_unavailable")
            return await rpc(endpoint, identity, operation, timeout_ms)

        with patch("aw_sdk.client.rpc", delayed):
            closing = asyncio.create_task(self.instance.close())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                closing.cancel("native cancellation")
            finally:
                resume.set()
            with self.assertRaisesRegex(asyncio.CancelledError, "native cancellation"):
                await closing
        self.assertTrue(self.task.closed)
        self.assertFalse(self.instance.tasks)

    async def test_failed_event_drain_does_not_confirm_a_lost_child_release(self) -> None:
        with patch.object(self.task, "close_event", side_effect=AwError("event_reply_unavailable")):
            await self.task.abort_event({}, {})
        with patch("aw_sdk.client.rpc", side_effect=AwError("ETIMEDOUT", unavailable=True)):
            await self.task.close_attachment()
        self.assertFalse(self.task.closed)
        self.assertIn(self.task, self.instance._releases)
        await self.instance.retry_release()
        self.assertTrue(self.task.closed)

    async def test_concurrent_task_and_instance_close(self) -> None:
        instance, task = self.instance, self.task
        release = instance._registration
        root_releases = 0

        async def count_root_release(identity, command):
            nonlocal root_releases
            if command["action"] == "release":
                root_releases += 1
            return await release(identity, command)

        with patch.object(instance, "_registration", count_root_release):
            async with asyncio.timeout(5):
                results = await asyncio.gather(
                    task.close(),
                    task.__aexit__(None, None, None),
                    instance.close(),
                    instance.close(),
                    return_exceptions=True,
                )
        self.assertEqual(results, [None, None, None, None])
        self.assertTrue(task.closed)
        self.assertNotIn(task, instance.tasks)
        self.assertEqual(root_releases, 1)
        await task.close()

    async def test_acknowledged_task_cannot_outlive_instance_close(self) -> None:
        instance = self.instance
        acknowledged = asyncio.Event()
        resume = asyncio.Event()

        async def delay_acknowledgement(endpoint, identity, operation, timeout_ms):
            response = await rpc(endpoint, identity, operation, timeout_ms)
            if operation["method"] == "acknowledge_scope":
                acknowledged.set()
                await resume.wait()
            return response

        with patch("aw_sdk.client.rpc", delay_acknowledgement):
            opening = asyncio.create_task(instance.task())
            await asyncio.wait_for(acknowledged.wait(), 2)
            await instance.close()
            resume.set()
            with self.assertRaisesRegex(AwError, "instance_closed"):
                await opening

    async def test_transient_endpoint_identity_converges_and_rejects_mismatched_peer(self) -> None:
        import os

        sibling = await self.instance.task()
        os.chmod(self.fixture.endpoint, 0o666)
        try:
            await self.task.close_attachment()
        finally:
            os.chmod(self.fixture.endpoint, 0o600)
        self.assertFalse(self.task.closed)
        self.assertIn(self.task, self.instance._releases)
        await self.fixture.until(lambda: not self.instance._releases)
        self.assertTrue(self.task.closed)
        status = await rpc(self.fixture.endpoint, None, {"method": "status"}, 500)
        self.assertEqual(status["result"]["bindings"], 2)

        # If a pending release wakes against a different Service generation, never send release_instance.
        other = await self.instance.task()
        os.chmod(self.fixture.endpoint, 0o666)
        try:
            await other.close_attachment()
        finally:
            os.chmod(self.fixture.endpoint, 0o600)
        await self.instance.stop()
        sent_releases = []

        async def mismatched_peer(_endpoint, _identity, operation, _timeout):
            if operation["method"] == "release_instance":
                sent_releases.append(operation)
            return {"identity": {"generation": "new-gen", "config_revision": "c1"}, "result": {}}

        with patch("aw_sdk.client.rpc", mismatched_peer):
            await self.instance.retry_release()
        self.assertEqual(sent_releases, [])
        self.assertTrue(other.closed)
        self.assertFalse(self.instance._releases)
        self.assertEqual(self.instance.state, "unavailable")
        await sibling.close()

    async def test_slow_pending_releases_do_not_block_controller_polling(self) -> None:
        self.instance.reconnect_ms = 100
        polls = []
        release_attempts = 0
        loop = asyncio.get_running_loop()

        async def slow_release(endpoint, identity, operation, timeout_ms):
            nonlocal release_attempts
            if operation["method"] == "release_instance":
                release_attempts += 1
                await asyncio.sleep(0.15)
                raise AwError("ETIMEDOUT", unavailable=True)
            if operation["method"] == "sdk_control" and operation["command"]["action"] == "poll":
                polls.append(loop.time())
            return await rpc(endpoint, identity, operation, timeout_ms)

        extra = [await self.instance.task() for _ in range(5)]
        with patch("aw_sdk.client.rpc", slow_release), patch("aw_sdk.control.rpc", slow_release):
            for item in [self.task, *extra]:
                await item.close_attachment()
            release_attempts = 0
            self.instance.listen(automatic=False)
            try:
                await self.fixture.until(lambda: len(polls) >= 4 and release_attempts >= 1)
            finally:
                await self.instance.stop()
        for prev, curr in zip(polls, polls[1:4]):
            self.assertLess(curr - prev, 0.35)

    async def test_stop_pauses_and_start_or_listen_rearms_pending_releases(self) -> None:
        self.instance.reconnect_ms = 100
        for resume in ("start", "listen"):
            task = await self.instance.task()
            fail_remaining = 2
            attempts = 0

            async def flaky_release(endpoint, identity, operation, timeout_ms):
                nonlocal attempts, fail_remaining
                if operation["method"] == "release_instance":
                    attempts += 1
                    if fail_remaining > 0:
                        fail_remaining -= 1
                        raise AwError("instance_release_timeout")
                return await rpc(endpoint, identity, operation, timeout_ms)

            with patch("aw_sdk.client.rpc", flaky_release):
                await task.close_attachment()
                self.assertEqual(attempts, 1)
                self.assertIn(task, self.instance._releases)
                await self.instance.stop()
                await asyncio.sleep(0.25)
                self.assertEqual(attempts, 1)
                self.assertIn(task, self.instance._releases)

                if resume == "start":
                    self.instance.start()
                else:
                    self.instance.listen(automatic=False)
                try:
                    await asyncio.wait_for(
                        self.fixture.until(lambda: not self.instance._releases and task.closed),
                        timeout=0.45,
                    )
                    self.assertEqual(attempts, 3)
                finally:
                    await self.instance.stop()

    async def test_late_status_timeout_does_not_requeue_already_closed_task(self) -> None:
        import os

        self.instance.reconnect_ms = 80
        sibling = await self.instance.task()
        with patch("aw_sdk.client.rpc", side_effect=AwError("ETIMEDOUT", unavailable=True)):
            await self.task.close_attachment()
        await self.instance.stop()
        self.assertIn(self.task, self.instance._releases)

        status_started = asyncio.Event()
        release_status = asyncio.Event()
        status_calls = 0

        async def delayed_status(endpoint, identity, operation, timeout_ms):
            nonlocal status_calls
            if operation["method"] == "status" and identity is None:
                status_calls += 1
                if status_calls == 1:
                    status_started.set()
                    await release_status.wait()
                    raise AwError("ETIMEDOUT", unavailable=True)
            return await rpc(endpoint, identity, operation, timeout_ms)

        with patch("aw_sdk.client.rpc", delayed_status):
            retrying = asyncio.create_task(self.instance.retry_release())
            await status_started.wait()
            await self.task.close()
            self.assertTrue(self.task.closed)
            self.assertFalse(self.instance._releases)

            release_status.set()
            await retrying
            self.assertTrue(self.task.closed)
            self.assertFalse(self.instance._releases)

            self.instance.start()
            try:
                await asyncio.sleep(0.22)
            finally:
                await self.instance.stop()
        self.assertEqual(status_calls, 1)
        self.assertFalse(self.instance._releases)
        hook = sibling.routes["hooks"][0]
        code, _, _ = await sibling.invoke_native(
            hook, {**test_client.FIXTURE["native_before"], "cwd": os.getcwd()}
        )
        self.assertEqual(code, 0)
        await sibling.close()

    async def test_fenced_task_repeated_failures_retain_zero_requests_or_tracebacks(self) -> None:
        import gc
        import os
        import weakref

        hook = self.task.routes["hooks"][0]
        base = {**test_client.FIXTURE["native_before"], "cwd": os.getcwd()}
        offline = f"{self.fixture.endpoint}.offline"
        os.rename(self.fixture.endpoint, offline)
        try:
            with self.assertLogs("aw_sdk.client", level="WARNING"):
                await self.task.abort_event(hook, base)
        finally:
            os.rename(offline, self.fixture.endpoint)
        self.assertIsNotNone(self.task.connection_error)
        self.assertIsNone(self.task.connection_error.__traceback__)

        class RequestBox(dict):
            pass

        refs = []
        for index in range(100):
            req = RequestBox(base, call_id=f"call-{index}")
            refs.append(weakref.ref(req))
            with self.assertRaises(AwError):
                await self.task.invoke_native(hook, req)
            del req
        gc.collect()
        self.assertEqual([ref() for ref in refs if ref() is not None], [])
        self.assertIsNone(self.task.connection_error.__traceback__)
        await self.task.close()


    async def test_service_rejected_input_fails_only_its_own_callback(self) -> None:
        import os

        sibling = await self.instance.task()
        hook = self.task.routes["hooks"][0]
        base = {**test_client.FIXTURE["native_before"], "cwd": os.getcwd()}
        code, _, _ = await self.task.invoke_native(hook, base)
        self.assertEqual(code, 0)
        attempts = []

        def recording(endpoint, identity, operation, timeout_ms):
            attempts.append(operation.get("close"))
            return rpc(endpoint, identity, operation, timeout_ms)

        # Out-of-range integers, and a lone surrogate such as os.listdir()
        # yields for a non-UTF-8 file name.
        for probe in (1 << 64, -(1 << 63) - 1, 10**400, "caf\udce9.txt"):
            attempts.clear()
            with patch("aw_sdk.client.rpc", recording), self.assertRaises(AwError) as raised:
                await self.task.invoke_native(hook, {**base, "probe": probe})
            self.assertEqual(raised.exception.code, "sdk_input_invalid")
            self.assertFalse(raised.exception.unavailable)
            # The Service answered both the callback and its abort close_event.
            self.assertEqual(attempts, [False, True])
        self.assertEqual(self.instance.state, "ready")
        self.assertIsNone(self.task.connection_error)
        self.assertIsNone(sibling.connection_error)
        self.assertTrue(self.task._active_scope())
        for _ in range(2):
            code, _, _ = await self.task.invoke_native(hook, base)
            self.assertEqual(code, 0)
        code, _, _ = await sibling.invoke_native(hook, base)
        self.assertEqual(code, 0)
        await asyncio.gather(self.task.close(), sibling.close())

    async def test_real_connection_drop_on_callback_still_retires_the_registration(self) -> None:
        import os
        from pathlib import Path

        hook = self.task.routes["hooks"][0]
        base = {**test_client.FIXTURE["native_before"], "cwd": os.getcwd()}

        async def drop(reader, writer) -> None:
            writer.close()

        # A peer that accepts and closes without replying, standing in at the Service endpoint.
        endpoint = self.fixture.endpoint
        os.rename(endpoint, f"{endpoint}.real")
        try:
            stub = await asyncio.start_unix_server(drop, endpoint)
            Path(endpoint).chmod(0o600)
            with self.assertRaises(AwError) as raised:
                await self.task.invoke_native(hook, base)
            stub.close()
            await stub.wait_closed()
        finally:
            if os.path.exists(endpoint):
                os.unlink(endpoint)
            os.rename(f"{endpoint}.real", endpoint)
        self.assertTrue(raised.exception.unavailable)
        self.assertEqual(self.instance.state, "unavailable")
        self.assertTrue(self.task.connection_error.unavailable)
        with self.assertRaises(AwError) as fenced:
            await self.task.call({"method": "status"})
        self.assertTrue(fenced.exception.unavailable)


class CleanupUnitTests(unittest.IsolatedAsyncioTestCase):
    async def test_root_failure_preserves_an_earlier_cleanup_error(self) -> None:
        class FakeInstance:
            _connecting = None
            tasks = []
            state = "ready"

            async def stop(self):
                raise ValueError("stop-failed")

            def _registration_to_release(self):
                return {"released": False}

            async def _release_registration(self, _connection):
                raise AwError("release_not_confirmed")

        with self.assertRaisesRegex(ValueError, "stop-failed"):
            await shutdown(FakeInstance())

    async def test_cleanup_reports_cancellation_then_earliest_unresolved_stage(self) -> None:
        stop, child, root = ValueError("stop"), AwError("child_failed"), AwError("root_failed")
        cancelled = asyncio.CancelledError("native cancellation")

        def fake(stop_error=None, child_error=None, root_error=None, shared=True):
            connection = {"released": False}

            class Child:
                closed = False

                def __init__(self):
                    self.connection = connection if shared else {}

                async def close(self):
                    # A drained child closes locally once its root is released.
                    if child_error and not connection["released"]:
                        raise child_error

            class FakeInstance:
                _connecting = None
                tasks = [Child()]
                state = "ready"

                async def stop(self):
                    if stop_error:
                        raise stop_error

                def _registration_to_release(self):
                    return connection

                async def _release_registration(self, value):
                    if root_error:
                        raise root_error
                    value["released"] = True

            return FakeInstance()

        cases = [
            ((stop, child, root), stop),
            ((None, child, root), child),
            ((stop, cancelled, root), cancelled),
        ]
        with self.assertLogs("aw_sdk._cleanup", level="WARNING") as logs:
            for errors, expected in cases:
                with self.assertRaises(BaseException) as raised:
                    await shutdown(fake(*errors))
                if isinstance(expected, asyncio.CancelledError):
                    # gather() reports a cancelled child as a fresh CancelledError.
                    self.assertIsInstance(raised.exception, asyncio.CancelledError)
                else:
                    self.assertIs(raised.exception, expected)
        self.assertIn("cause=root_failed", "\n".join(logs.output))
        # A confirmed root release resolves a child on the same registration only.
        await shutdown(fake(child_error=child))
        with self.assertRaises(AwError) as raised:
            await shutdown(fake(child_error=child, shared=False))
        self.assertIs(raised.exception, child)

    async def test_controller_finishes_after_a_stop_waiter_is_cancelled(self) -> None:
        controller = object.__new__(Controller)
        controller.instance = SimpleNamespace(control_key=None)
        controller.stopping = None
        controller.stopped = False
        controller.finished = False
        controller.identity = None
        controller.wake = asyncio.Event()
        resume = asyncio.Event()
        controller.running = asyncio.create_task(resume.wait())
        stopping = asyncio.create_task(controller.stop())
        await asyncio.sleep(0)
        stopping.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await stopping
        resume.set()
        await controller.stopping
        self.assertTrue(controller.finished)

    async def test_stale_service_call_notifies_instance_loss(self) -> None:
        connection = {"identity": {}}
        instance = SimpleNamespace(
            closed=False,
            _releases={},
            endpoint="unused",
            timeout_ms=1000,
            cwd="/tmp",
            environment={},
            lost=Mock(),
        )
        task = Task(instance, connection)
        error = AwError("stale_service")

        async def stale_service(*_args):
            raise error

        with patch("aw_sdk.client.rpc", stale_service):
            with self.assertRaises(AwError) as raised:
                await task.call({"method": "status"})
        self.assertIs(raised.exception, error)
        instance.lost.assert_called_once_with(connection, error)
