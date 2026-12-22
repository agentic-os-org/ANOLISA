"""Check host outcomes across Python profile startup, release and shutdown."""

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from textwrap import dedent
from unittest.mock import AsyncMock, patch

import aw_sdk
from aw_sdk import AwError
from aw_sdk.deployment import SDK_PROFILE
from aw_sdk.profile_source import ProfileSource
from test_profile_eval import capability, document, field, target
from test_profile_source import CONTINUE, ProfileFixture, tool_target


class RequestOutcomeTests(ProfileFixture):
    async def test_fallback_teardown_times_out_before_session_close(self) -> None:
        started, release = asyncio.Event(), asyncio.Event()

        async def close() -> None:
            started.set()
            await release.wait()

        async def run(payload: dict) -> str:
            return "native result"

        self.module.run = run
        profile = ProfileSource.for_deployment(
            document(tool_target()), binding=None, availability="native_fallback"
        )
        await profile.activate(
            self.fake_language(profile, AsyncMock(return_value=CONTINUE), None)
        )
        try:
            async with profile.request() as session:
                session.task.close = close
                result = await self.module.run({})
            self.assertEqual(result, "native result")
            await asyncio.wait_for(started.wait(), 1)
            self.assertFalse(profile._cleanup_unconfirmed)
            with self.assertRaisesRegex(AwError, "source_cleanup_unconfirmed"):
                await profile.teardown(20)
            self.assertFalse(profile._poisoned)
        finally:
            release.set()
            await self.drain_requests(profile)
        with self.assertRaisesRegex(AwError, "source_cleanup_unconfirmed"):
            await profile.teardown()

    async def test_fallback_teardown_reports_pending_owned_source_close(self) -> None:
        async def run(payload: dict) -> dict:
            return payload

        self.module.run = run
        profile = ProfileSource.for_deployment(
            document(tool_target()), binding=None, availability="native_fallback"
        )
        pending = AwError("source_close_pending")
        with patch("aw_sdk.profile_source.LanguageSource.connect", return_value=True):
            source = await profile.activate(endpoint="/unused/aw.sock", target="app")
        source.close = AsyncMock(side_effect=pending)
        with self.assertRaisesRegex(AwError, "source_cleanup_unconfirmed") as caught:
            await profile.teardown()
        self.assertIs(caught.exception.__cause__, pending)
        self.assertTrue(profile._cleanup_unconfirmed)
        self.assertFalse(profile._poisoned)

    async def test_release_failure_preserves_native_result_and_exception(self) -> None:
        native_error = ValueError("native failure")

        async def run(payload: dict) -> str:
            if payload["fail"]:
                raise native_error
            return "native result"

        self.module.run = run

        async def serve(fail: bool) -> str:
            async with profile.request() as session:
                session.task.close = AsyncMock(side_effect=AwError("release_failed"))
                return await self.module.run({"fail": fail})

        for availability in ("required", "native_fallback"):
            with self.subTest(availability=availability):
                profile = ProfileSource.for_deployment(
                    document(tool_target()), binding=None, availability=availability
                )
                await profile.activate(
                    self.fake_language(profile, AsyncMock(return_value=CONTINUE), None)
                )
                try:
                    self.assertEqual(await serve(False), "native result")
                    with self.assertRaises(ValueError) as caught:
                        await serve(True)
                    self.assertIs(caught.exception, native_error)
                finally:
                    with self.assertRaisesRegex(AwError, "source_cleanup_unconfirmed"):
                        await profile.teardown()
        for task in self.tasks:
            task.close.assert_awaited_once()

    async def test_release_timeout_keeps_ownership_until_drain(self) -> None:
        started, release = asyncio.Event(), asyncio.Event()

        async def close() -> None:
            started.set()
            await release.wait()

        async def run(payload: dict) -> str:
            return "native result"

        self.module.run = run
        profile = ProfileSource.for_deployment(
            document(tool_target()), binding=None, availability="native_fallback"
        )
        await profile.activate(
            self.fake_language(profile, AsyncMock(return_value=CONTINUE), None),
            timeout_ms=100,
        )

        async def serve() -> str:
            async with profile.request() as session:
                session.task.close = close
                return await self.module.run({})

        try:
            self.assertEqual(await asyncio.wait_for(serve(), 1), "native result")
            await asyncio.wait_for(started.wait(), 1)
            session = next(iter(profile._source._sessions))
            with self.assertRaisesRegex(AwError, "source_close_pending"):
                await session.close(timeout_ms=200)
            self.assertTrue(profile._requests)
            with self.assertRaisesRegex(AwError, "source_cleanup_unconfirmed"):
                await profile.teardown(20)
        finally:
            release.set()
            with self.assertRaisesRegex(AwError, "source_cleanup_unconfirmed"):
                await profile.teardown()


class PreloadOutcomeTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        shim = self.root / "shim"
        shim.mkdir()
        aw = Path(__file__).resolve().parents[3]
        shutil.copyfile(
            aw / "crates/aw-adapter/native/sdk/profile_sitecustomize.py",
            shim / "sitecustomize.py",
        )
        dist = self.root / "profile_demo-1.4.dist-info"
        dist.mkdir()
        (dist / "METADATA").write_text("Name: profile-demo\nVersion: 1.4\n")
        (self.root / "profile_demo.py").write_text("def run(text): return text\n")
        self.profile = document(
            target(
                hooks={"input.submit": capability()}, fields={"prompt": field("arg.0")}
            )
        )
        self.bootstrap = {
            "target": "app",
            "endpoint": str(self.root / "missing.sock"),
            "profile": self.profile,
            "availability": "native_fallback",
        }

    def launch(self, script: str, *, shim: bool = True) -> subprocess.CompletedProcess:
        bootstrap = self.root / "bootstrap.json"
        bootstrap.write_text(json.dumps(self.bootstrap))
        bootstrap.chmod(0o600)
        paths = [
            str(self.root),
            str(Path(aw_sdk.__file__).resolve().parents[1]),
            str(Path(__file__).resolve().parent),
        ]
        if shim:
            paths.insert(0, str(self.root / "shim"))
        return subprocess.run(
            [sys.executable, "-B", "-c", dedent(script)],
            check=False,
            cwd=self.root,
            env=dict(
                os.environ,
                AW_PROFILE_BOOTSTRAP=str(bootstrap),
                PYTHONPATH=os.pathsep.join(paths),
            ),
            text=True,
            capture_output=True,
            timeout=4,
        )

    def test_borrowed_session_can_close_immediately_after_return(self) -> None:
        (self.root / "profile_demo.py").write_text("async def run(): return 'native'\n")
        result = self.launch(
            """
            import asyncio
            import profile_demo
            from unittest.mock import AsyncMock
            from aw_sdk.profile_source import ProfileSource
            from source_fixture import fake_source
            from test_profile_eval import document, target

            async def main():
                profile = ProfileSource.for_deployment(
                    document(target(call="async")), binding=None, availability="required"
                )
                language, _ = fake_source(AsyncMock(), events=["session.start"])
                language.connect = AsyncMock(return_value=True)
                await profile.activate(language)
                async with language.session() as session:
                    await session.prepare()
                    session.task.routes["hooks"] = []
                    async with profile.request(session):
                        print(await profile_demo.run())
                assert session.task.closed
                await profile.teardown()

            asyncio.run(main())
            """,
            shim=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "native\n")

    def test_implicit_sync_and_async_calls_return_before_release(self) -> None:
        self.bootstrap.update(
            cooperative=True,
            profile=document(target(), target(qualname="send", call="async")),
        )
        (self.root / "profile_demo.py").write_text(
            "def run(): return 'sync'\nasync def send(): return 'async'\n"
        )
        result = self.launch(
            """
            import asyncio
            import profile_demo
            from aw_sdk.profile_preload import preloaded_profile_source as source
            from aw_sdk.sources import SourceSession

            release = asyncio.Event()
            close = SourceSession.close

            async def stalled(self, **options):
                await release.wait()
                await close(self, **options)

            SourceSession.close = stalled
            print(profile_demo.run())
            print(asyncio.run(profile_demo.send()))
            source._loop.call_soon_threadsafe(release.set)
            """
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "sync\nasync\n")
        self.assertEqual(result.stderr, "")

    def test_missing_socket_respects_availability(self) -> None:
        script = "import profile_demo; print(profile_demo.run('native'))"
        result = self.launch(script)
        self.assertEqual(
            (result.returncode, result.stdout, result.stderr), (0, "native\n", "")
        )
        Path(self.bootstrap["endpoint"]).touch()
        result = self.launch(script)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("endpoint_identity", result.stderr)
        Path(self.bootstrap["endpoint"]).unlink()
        self.bootstrap["availability"] = "required"
        result = self.launch(script)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("ENOENT", result.stderr)

    def test_descriptor_fallback_still_checks_profile_digest(self) -> None:
        config = self.root / "config"
        config.write_text("{}")
        config.chmod(0o600)
        descriptor = self.root / "deployment.json"
        payload = json.dumps(self.profile, sort_keys=True, separators=(",", ":"))
        name = self.profile["id"]
        descriptor.write_text(
            json.dumps(
                {
                    "version": "aw-deployment/v1alpha1",
                    "configuration_sha256": hashlib.sha256(
                        config.read_bytes()
                    ).hexdigest(),
                    "profile": SDK_PROFILE,
                    "endpoint": self.bootstrap["endpoint"],
                    "target": "app",
                    "availability": "native_fallback",
                    "wait_for_input_submit": True,
                    "instrumentation_profiles": {
                        "runtime": "python",
                        "profiles": {
                            name: hashlib.sha256(payload.encode()).hexdigest()
                        },
                        "events": {"input.submit": ["observe"]},
                        "failure_actions": {},
                    },
                }
            )
        )
        descriptor.chmod(0o400)
        self.bootstrap = {
            "configFile": str(config),
            "descriptorFile": str(descriptor),
            "profiles": {name: payload},
        }
        script = "import profile_demo; print(profile_demo.run('native'))"
        result = self.launch(script)
        self.assertEqual(
            (result.returncode, result.stdout, result.stderr), (0, "native\n", "")
        )
        self.bootstrap["availability"] = "required"
        result = self.launch(script)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("sdk_descriptor_profile_mismatch", result.stderr)
        del self.bootstrap["availability"]
        self.profile["targets"][0]["id"] = "changed"
        self.bootstrap["profiles"][name] = json.dumps(self.profile)
        result = self.launch(script)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("source_profile_binding_mismatch", result.stderr)

    def test_shutdown_timeout_preserves_exit_and_atexit_handlers(self) -> None:
        self.bootstrap.update(availability="required", cooperative=True, timeoutMs=100)
        script = """
            import asyncio
            import atexit
            from aw_sdk.profile_preload import preload

            async def stalled(timeout_ms):
                await asyncio.wait_for(asyncio.Event().wait(), timeout_ms / 1000)

            atexit.register(print, "last")
            source = preload()
            source.teardown = stalled
            atexit.register(print, "first")
            print("buffered")
        """
        result = self.launch(script, shim=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "buffered\nfirst\nlast\n")
        self.assertIn("source_cleanup_unconfirmed", result.stderr)

        ready = self.root / "profile-ready.json"
        self.bootstrap["ready"] = {"path": str(ready), "token": "test", "hooks": 1}
        result = self.launch(dedent(script) + "raise SystemExit(7)\n", shim=False)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout, "buffered\nfirst\nlast\n")
        self.assertIn("source_cleanup_unconfirmed", result.stderr)
        self.assertTrue(ready.exists())
        self.assertFalse(ready.with_suffix(".closed").exists())
