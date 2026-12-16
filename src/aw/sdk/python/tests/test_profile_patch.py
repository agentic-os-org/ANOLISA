"""Exercise static descriptor discovery and transactional profile patching."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import importlib
import inspect
import json
import py_compile
import sys
import tempfile
import threading
import types
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aw_sdk import AwError
from aw_sdk.profile_source import ProfileSource, function_code_sha256
from source_fixture import fake_source
from test_profile_eval import capability, document, field, target

MODULE = "aw_profile_patch_demo"


class ProfilePatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        metadata = patch("aw_sdk.profile_source.version", return_value="1.4.0")
        metadata.start()
        self.addCleanup(metadata.stop)
        self.addCleanup(sys.modules.pop, MODULE, None)

    def eager_module(self) -> types.ModuleType:
        module = types.ModuleType(MODULE)

        def module_function() -> str:
            return "module"

        class Base:
            def instance(self) -> str:
                return type(self).__name__

            @staticmethod
            def static() -> str:
                return "static"

            @classmethod
            def klass(cls) -> str:
                return cls.__name__

        class Child(Base):
            pass

        module.module_function, module.Base, module.Child = module_function, Base, Child
        sys.modules[MODULE] = module
        return module

    async def test_only_required_custom_deployments_need_activation(self) -> None:
        module = self.eager_module()
        pin = function_code_sha256(module.module_function)
        for origin, bound, availability, blocked in (
            ("custom", True, "required", True),
            ("custom", False, "required", False),
            ("custom", True, "native_fallback", False),
            ("builtin", True, "required", False),
        ):
            doc = document(target(MODULE, "module_function", code_sha256=pin), origin=origin)
            raw = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
            binding = {
                "runtime": "python",
                "profiles": {doc["id"]: hashlib.sha256(raw).hexdigest()},
                "events": {"session.start": ["observe"]},
                "failure_actions": {},
            }
            source = ProfileSource.for_deployment(
                raw, binding=binding if bound else None, availability=availability
            )
            try:
                if blocked:
                    with self.assertRaisesRegex(AwError, "source_unavailable"):
                        module.module_function()
                else:
                    self.assertEqual(module.module_function(), "module")
            finally:
                await source.teardown()

    async def test_patch_and_restore_function_and_descriptors(self) -> None:
        module = self.eager_module()
        original_fn = module.module_function
        original_static = inspect.getattr_static(module.Base, "static")
        original_class = inspect.getattr_static(module.Base, "klass")
        original_method = inspect.getattr_static(module.Base, "instance")
        source = ProfileSource.probe(
            document(
                *(
                    target(MODULE, name)
                    for name in (
                        "module_function",
                        "Base.static",
                        "Base.klass",
                        "Child.instance",
                    )
                )
            )
        )
        self.addAsyncCleanup(source.teardown)
        self.assertIs(module.module_function, original_fn)
        source.install()
        source.verify()
        self.assertIsNot(module.module_function, original_fn)
        self.assertIsInstance(
            inspect.getattr_static(module.Base, "static"), staticmethod
        )
        self.assertIsInstance(inspect.getattr_static(module.Base, "klass"), classmethod)
        self.assertIs(inspect.getattr_static(module.Base, "instance"), original_method)
        self.assertIn("instance", vars(module.Child))
        self.assertEqual(module.module_function(), "module")
        self.assertEqual(module.Child.static(), "static")
        self.assertEqual(module.Child.klass(), "Child")
        self.assertEqual(module.Child().instance(), "Child")
        await source.teardown()
        self.assertIs(module.module_function, original_fn)
        self.assertIs(inspect.getattr_static(module.Base, "static"), original_static)
        self.assertIs(inspect.getattr_static(module.Base, "klass"), original_class)
        self.assertIs(inspect.getattr_static(module.Child, "instance"), original_method)
        self.assertNotIn("instance", vars(module.Child))

    async def test_verify_keeps_owned_guards_until_teardown(self) -> None:
        module = self.eager_module()
        original = module.module_function
        original_base = module.Base
        static = inspect.getattr_static(original_base, "static")
        source = ProfileSource.probe(
            document(target(MODULE, "Base.static"), target(MODULE, "module_function"))
        )
        self.addAsyncCleanup(source.teardown)
        source.install()
        cached = module.module_function
        module.Base = type("Replacement", (), {})
        with self.assertRaisesRegex(AwError, "source_verify_failed"):
            source.verify()
        self.assertIs(module.module_function, cached)
        with self.assertRaisesRegex(AwError, "source_unavailable"):
            original_base.static()
        with self.assertRaisesRegex(AwError, "source_unavailable"):
            module.module_function()
        await source.teardown()
        self.assertIs(module.module_function, original)
        self.assertIs(inspect.getattr_static(original_base, "static"), static)
        with self.assertRaisesRegex(AwError, "source_unavailable"):
            cached()

    async def test_partial_install_obeys_availability_until_teardown(self) -> None:
        module = self.eager_module()
        original = module.module_function
        module.Builtin = str
        doc = document(
            target(MODULE, "module_function"), target(MODULE, "Builtin.lower")
        )
        for availability in ("native_fallback", "required"):
            source = ProfileSource.probe(doc, availability=availability)
            try:
                with self.assertRaisesRegex(AwError, "source_install_failed"):
                    source.install()
                if availability == "required":
                    with self.assertRaisesRegex(AwError, "source_unavailable"):
                        module.module_function()
                else:
                    self.assertIs(module.module_function, original)
            finally:
                await source.teardown()
            self.assertIs(module.module_function, original)

    def test_custom_method_descriptors_are_rejected_at_probe(self) -> None:
        module = self.eager_module()
        for kind in (classmethod, staticmethod):

            class Custom(kind):
                pass

            descriptor = Custom(lambda *args: None)
            module.Base.custom = descriptor
            with self.assertRaisesRegex(
                AwError, "source_probe_target_descriptor_unsupported"
            ):
                ProfileSource.probe(document(target(MODULE, "Base.custom")))
            self.assertIs(inspect.getattr_static(module.Base, "custom"), descriptor)

    async def test_module_creation_failure_invalidates_required_coverage(self) -> None:
        module = self.eager_module()
        lazy = "aw_profile_create_failure"

        class Loader:
            def find_spec(self, fullname, path, target=None):
                if fullname == lazy:
                    return importlib.util.spec_from_loader(fullname, self)

            def create_module(self, spec):
                raise ImportError("module unavailable")

            def exec_module(self, module):
                raise AssertionError("module was never created")

        with patch.object(sys, "meta_path", [Loader(), *sys.meta_path]):
            profile = ProfileSource.probe(
                document(target(MODULE, "module_function"), target(lazy))
            )
            profile.install()
            try:
                profile.verify()
                language, _ = fake_source(AsyncMock(), events=["session.start"])
                language.connect = AsyncMock(return_value=True)
                await profile.activate(language)
                with self.assertRaisesRegex(ImportError, "module unavailable"):
                    importlib.import_module(lazy)
                with self.assertRaisesRegex(AwError, "source_unavailable"):
                    module.module_function()
            finally:
                await profile.teardown()

    async def test_release_pins_bind_the_installed_version_to_one_digest(self) -> None:
        module = self.eager_module()
        pins = {
            "1.30.0": function_code_sha256(module.module_function),
            "2.3.0": function_code_sha256(module.Base.static),
        }
        for installed, actual in (
            ("1.30.0", "1.30.0"),
            ("2.3.0", "2.3.0"),
            ("2.3.0", "1.30.0"),
            ("1.30.0", "2.3.0"),
            ("1.30.1", "1.30.0"),
            ("1.30.0+local", "1.30.0"),
        ):
            method = "module_function" if actual == "1.30.0" else "Base.static"
            doc = document(target(MODULE, method, code_sha256=pins), origin="custom")
            doc["package"]["versions"] = ">=1,<=3"
            with (
                self.subTest(installed=installed, actual=actual),
                patch("aw_sdk.profile_source.version", return_value=installed),
            ):
                if installed == actual:
                    source = ProfileSource.probe(doc)
                    source.install()
                    source.verify()
                    await source.teardown()
                else:
                    error = (
                        "source_probe_fingerprint_mismatch"
                        if installed in pins
                        else "source_probe_package_mismatch"
                    )
                    with self.assertRaisesRegex(AwError, error):
                        ProfileSource.probe(doc)
                self.assertEqual(doc["targets"][0]["code_sha256"], pins)

    async def test_eager_custom_fingerprint(self) -> None:
        module = self.eager_module()
        seam = target(MODULE, "module_function", code_sha256="0" * 64)
        with self.assertRaisesRegex(AwError, "source_probe_fingerprint_mismatch"):
            ProfileSource.probe(document(seam, origin="custom"))
        seam["code_sha256"] = function_code_sha256(module.module_function)
        source = ProfileSource.probe(document(seam, origin="custom"))
        self.addAsyncCleanup(source.teardown)
        source.install()
        source.verify()

    async def test_verify_loads_custom_sourceless_target_and_restores_it(self) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(sys, "path", [directory, *sys.path]),
        ):
            source = Path(directory) / f"{MODULE}.py"
            snippet = (
                "def run():\n    return [lambda: x in {1, 2, 3} for x in range(3)]\n"
            )
            source.write_text(snippet)
            spec = spec_from_file_location("operator_source", source)
            operator = module_from_spec(spec)
            spec.loader.exec_module(operator)
            digest = function_code_sha256(operator.run)
            py_compile.compile(
                str(source), cfile=str(source.with_suffix(".pyc")), doraise=True
            )
            source.unlink()
            profile = ProfileSource.probe(
                document(target(MODULE, code_sha256=digest), origin="custom")
            )
            self.addAsyncCleanup(profile.teardown)
            self.assertNotIn(MODULE, sys.modules)
            profile.install()
            profile.verify()
            self.assertIn(MODULE, sys.modules)
            module = importlib.import_module(MODULE)
            profile.verify()
            self.assertEqual(function_code_sha256(module.run), digest)
            self.assertIsNot(module.run, inspect.unwrap(module.run))
            with self.assertRaisesRegex(
                AwError, "source_probe_target_reload_unsupported"
            ):
                importlib.reload(module)
            original = inspect.unwrap(module.run)
            await profile.teardown()
            self.assertIs(module.run, original)

    async def test_teardown_stops_verification_before_next_import(self) -> None:
        gate = types.ModuleType("aw_verify_gate")
        gate.started = threading.Event()
        gate.release = threading.Event()
        gate.run = lambda: 42
        sys.modules[gate.__name__] = gate
        self.addCleanup(sys.modules.pop, gate.__name__, None)
        names = ("aw_verify_first", "aw_verify_second")
        with tempfile.TemporaryDirectory() as directory, patch.object(
            sys, "path", [directory, *sys.path]
        ):
            for name in names:
                self.addCleanup(sys.modules.pop, name, None)
            (Path(directory) / f"{names[0]}.py").write_text(
                "from aw_verify_gate import run, started, release\n"
                "started.set()\nrelease.wait(5)\n"
            )
            (Path(directory) / f"{names[1]}.py").write_text("from aw_verify_gate import run\n")
            pin = function_code_sha256(gate.run)
            doc = document(
                *(target(name, id=name, code_sha256=pin) for name in names),
                origin="custom",
            )
            source = ProfileSource.probe(doc)
            self.addAsyncCleanup(source.teardown)
            source.install()
            verifying = asyncio.create_task(asyncio.to_thread(source.verify))
            try:
                self.assertTrue(await asyncio.to_thread(gate.started.wait, 3))
                await source.teardown()
            finally:
                gate.release.set()
            with self.assertRaisesRegex(AwError, "source_unavailable"):
                await verifying
            self.assertIs(sys.modules[names[0]].run, gate.run)
            self.assertIsNone(sys.modules.get(names[1]))

    async def test_custom_mismatch_fails_verify_before_activation(self) -> None:
        doc = document(target(MODULE, code_sha256="0" * 64), origin="custom")
        with tempfile.TemporaryDirectory() as directory, patch.object(
            sys, "path", [directory, *sys.path]
        ):
            (Path(directory) / f"{MODULE}.py").write_text("def run(): return 1\n")
            source = ProfileSource.probe(doc)
            self.addAsyncCleanup(source.teardown)
            source.install()
            with self.assertRaisesRegex(AwError, "source_probe_fingerprint_mismatch"):
                source.verify()
            self.assertNotIn(MODULE, sys.modules)

    async def test_failed_deployment_restores_previously_installed_targets(self) -> None:
        module = self.eager_module()
        original = module.module_function
        doc = document(
            target(MODULE, "module_function", code_sha256=function_code_sha256(original)),
            target("aw_missing_custom_module", code_sha256="0" * 64),
            origin="custom",
        )
        finders = list(sys.meta_path)
        with self.assertRaisesRegex(AwError, "source_probe_target_unavailable"):
            ProfileSource.for_deployment(doc, binding=None, availability="required")
        self.assertIs(module.module_function, original)
        self.assertEqual(sys.meta_path, finders)

    async def test_lazy_mismatch_poisoning_and_native_fallback(self) -> None:
        module = self.eager_module()
        original = module.module_function
        lazy_name = "aw_profile_patch_lazy_failure"
        self.addCleanup(sys.modules.pop, lazy_name, None)
        fingerprint = "0" * 64
        doc = document(
            target(
                MODULE, "module_function", code_sha256=function_code_sha256(original)
            ),
            target(lazy_name, code_sha256=fingerprint),
            origin="builtin",
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(sys, "path", [directory, *sys.path]),
        ):
            (Path(directory) / f"{lazy_name}.py").write_text(
                "def run(): return 'native'\n"
            )
            for active in (False, True):
                for availability in ("required", "native_fallback"):
                    source = ProfileSource.probe(doc, availability=availability)
                    self.addAsyncCleanup(source.teardown)
                    source.install()
                    source.verify()
                    if active:
                        language, _ = fake_source(
                            AsyncMock(),
                            events=["session.start"],
                            availability=availability,
                        )
                        language.connect = AsyncMock(return_value=True)
                        await source.activate(language)
                    cached = module.module_function
                    if availability == "required":
                        with self.assertRaisesRegex(
                            AwError, "source_probe_fingerprint_mismatch"
                        ):
                            importlib.import_module(lazy_name)
                        with self.assertRaisesRegex(AwError, "source_unavailable"):
                            importlib.import_module(lazy_name)
                        with self.assertRaisesRegex(AwError, "source_unavailable"):
                            cached()
                    else:
                        self.assertEqual(
                            importlib.import_module(lazy_name).run(), "native"
                        )
                        self.assertEqual(cached(), "module")
                        if active:
                            async with source.request() as session:
                                self.assertIsNone(session)
                                self.assertEqual(module.module_function(), "module")
                    if availability == "required":
                        self.assertIs(module.module_function, cached)
                        with self.assertRaisesRegex(AwError, "source_unavailable"):
                            module.module_function()
                    else:
                        self.assertIs(module.module_function, original)
                    await source.teardown()
                    self.assertIs(module.module_function, original)
                    sys.modules.pop(lazy_name, None)

    async def test_lazy_function_classification_and_method_binding(self) -> None:
        module = self.eager_module()

        class Agent:
            async def complete(self):
                return self

            @classmethod
            async def chunks(cls):
                value = yield cls
                yield value

            @staticmethod
            def tokens():
                yield "token"

            @staticmethod
            def iterator():
                return iter(("item",))

        module.Agent = Agent
        shapes = {
            "complete": "async",
            "chunks": "async_iter",
            "tokens": "sync_iter",
            "iterator": "sync_iter",
        }
        profile = ProfileSource.probe(
            document(
                *(
                    target(
                        MODULE,
                        f"Agent.{name}",
                        call=shape,
                        hooks={"session.start": capability(actions=("report",))},
                    )
                    for name, shape in shapes.items()
                )
            )
        )
        self.addAsyncCleanup(profile.teardown)
        agent = Agent()

        def classification(fn):
            return (
                inspect.iscoroutinefunction(fn),
                inspect.isasyncgenfunction(fn),
                inspect.isgeneratorfunction(fn),
                inspect.signature(fn),
            )

        expected = [classification(getattr(agent, name)) for name in shapes]
        profile.install()
        profile.verify()
        self.assertEqual(
            [classification(getattr(agent, name)) for name in shapes], expected
        )
        language, _ = fake_source(
            AsyncMock(return_value={"decision": "continue"}), events=["session.start"]
        )
        language.connect = AsyncMock(return_value=True)
        await profile.activate(language)
        async with profile.request():
            self.assertIs(await agent.complete(), agent)
            stream = agent.chunks()
            self.assertIs(await anext(stream), Agent)
            self.assertEqual(await stream.asend("next"), "next")
            await stream.aclose()
            self.assertEqual(
                await asyncio.to_thread(lambda: list(agent.tokens())), ["token"]
            )
            self.assertEqual(
                await asyncio.to_thread(lambda: list(agent.iterator())), ["item"]
            )

    def test_code_hash_ignores_locations_and_decorators(self) -> None:
        def native(value: float = 1.0) -> tuple:
            return (value, b"data", 2j, ...)

        @functools.wraps(native)
        def same(*args: object, **kwargs: object) -> tuple:
            return native(*args, **kwargs)

        new_location = native.__code__.replace(
            co_filename="/different/path.py", co_firstlineno=900
        )
        relocated = types.FunctionType(new_location, native.__globals__)
        digest = function_code_sha256(native)
        self.assertRegex(digest, r"^[a-f0-9]{64}$")
        self.assertEqual(function_code_sha256(same), digest)
        self.assertEqual(function_code_sha256(relocated), digest)
        self.assertNotEqual(function_code_sha256(lambda: b"different"), digest)

    def test_rejects_undeliverable_positional_only_receiver_kwarg_input(self) -> None:
        module = self.eager_module()

        class NoKwAgent:
            async def run(agent, /):
                return "native"

        class NoKwPayloadAgent:
            async def run(agent, /, payload):
                return payload

        class VarPosNoKwAgent:
            async def run(*args):
                return args

        class RegularWithKwargsAgent:
            async def run(self, **kwargs):
                return kwargs

        class PosOnlyWithKwargsAgent:
            async def run(agent, /, **kwargs):
                return kwargs

        for cls in (
            NoKwAgent,
            NoKwPayloadAgent,
            VarPosNoKwAgent,
            RegularWithKwargsAgent,
            PosOnlyWithKwargsAgent,
        ):
            setattr(module, cls.__name__, cls)
        sys.modules[MODULE] = module

        hooks_cases = (
            (
                "tool.before",
                capability("block", "replace_input", actions=("block", "report"), mode="control"),
                {},
            ),
            (
                "permission.request",
                capability("block", "ask", actions=("report",), mode="control"),
                {"on_approval_requested": lambda *_: "allow_once"},
            ),
        )
        reject_cases = (
            ("NoKwAgent.run", "kwarg.agent.payload"),
            ("NoKwPayloadAgent.run", "kwarg.agent.payload"),
            ("VarPosNoKwAgent.run", "kwarg.args"),
            ("RegularWithKwargsAgent.run", "kwarg.self.payload"),
            ("PosOnlyWithKwargsAgent.run", "receiver.payload"),
        )
        for qualname, input_path in reject_cases:
            for event, cap, probe_opts in hooks_cases:
                with self.subTest(qualname=qualname, event=event, input_path=input_path):
                    spec = target(
                        MODULE,
                        qualname,
                        call="async",
                        hooks={event: cap},
                        fields={
                            "tool_name": {"const": "run"},
                            "input": field(input_path, "json"),
                        },
                    )
                    with self.assertRaisesRegex(
                        AwError, "source_probe_receiver_input_unsupported"
                    ):
                        ProfileSource.probe(document(spec), **probe_opts)

        # Positional-only receiver with **kwargs can legitimately accept kwarg.<receiver>
        for event, cap, probe_opts in hooks_cases:
            with self.subTest(allowed_event=event):
                allowed_spec = target(
                    MODULE,
                    "PosOnlyWithKwargsAgent.run",
                    call="async",
                    hooks={event: cap},
                    fields={
                        "tool_name": {"const": "run"},
                        "input": field("kwarg.agent.payload", "json"),
                    },
                )
                self.assertIsNotNone(
                    ProfileSource.probe(document(allowed_spec), **probe_opts)
                )
