#!/usr/bin/env python3
"""Keep latency measurements from accepting failed or skipped rewrites."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import multiprocessing
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "benchmark/rewrite-latency/bench.py"
BINARY = ROOT / "target/debug/tokenless"
SPEC = importlib.util.spec_from_file_location("rewrite_benchmark", SOURCE)
bench = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bench)


class RewriteBenchmarkTest(unittest.TestCase):
    def setUp(self) -> None:
        self.request = bench.pre_tool_request("git status", "call-1")
        self.rewritten = "/plugin/bin/tokenless rtk git status"
        self.arguments = {"command": self.rewritten, "timeout": 30}
        self.response = {
            "protocol_version": 2,
            "operation": "pre_tool",
            "result": {
                "action": "replace_arguments",
                "output_optimization": "rtk",
                "arguments": self.arguments,
            },
        }

    def validate(self, expected: str = "replace_arguments") -> str:
        return bench.validate_response(
            "pre_tool", json.dumps(self.response), self.request, expected
        )

    def test_hook_and_core_use_identical_arguments(self) -> None:
        for command, _ in bench.CASES.values():
            request = bench.pre_tool_request(command, "call-1")
            payload = bench.hook_payload(request, Path("/workspace"))
            self.assertEqual(payload["tool_input"], request["input"]["arguments"])
            self.assertEqual(payload["cwd"], "/workspace")
            self.assertEqual(
                payload["tool_use_id"], request["attribution"]["tool_use_id"]
            )

    def test_accepts_applied_rewrite(self) -> None:
        self.assertEqual(self.validate(), self.rewritten)

    def test_accepts_legacy_rtk_launcher(self) -> None:
        self.arguments["command"] = "/legacy/bin/rtk git status"
        self.assertEqual(self.validate(), "/legacy/bin/rtk git status")

    def test_core_attribution_prefix(self) -> None:
        command = (
            "env TOKENLESS_AGENT_ID=qwenwork TOKENLESS_SESSION_ID=rewrite-latency "
            "TOKENLESS_TOOL_USE_ID=git-pre_tool TOKENLESS_DATA_DIR=/tmp/state "
            "TOKENLESS_RTK_RUN_ID=0123456789abcdef0123456789abcdef TOKENLESS_RTK_ORDINAL=0 "
            "/plugin/bin/tokenless rtk git status"
        )
        self.arguments["command"] = command
        self.assertEqual(self.validate(), command)
        self.arguments["command"] = command.replace(
            "TOKENLESS_AGENT_ID=", "TOKENLESS_UNKNOWN="
        )
        with self.assertRaisesRegex(ValueError, "launcher"):
            self.validate()

    def test_rtk_must_launch_the_requested_command(self) -> None:
        for command, message in (
            ("echo rtk", "launcher"),
            ("printf %s /example/rtk", "launcher"),
            ("env X=1 echo rtk git status", "launcher"),
            ("echo git status", "launcher"),
            ("rm git status", "launcher"),
            ("git git status", "launcher"),
            ("X=1 rtk git status", "launcher"),
            ("rtk git diff", "requested command"),
            ("tokenless rtk git status && echo extra", "unexpected arguments"),
        ):
            self.arguments["command"] = command
            with (
                self.subTest(command=command),
                self.assertRaisesRegex(ValueError, message),
            ):
                self.validate()

    def test_rewrite_error_identifies_both_commands(self) -> None:
        self.arguments["command"] = "echo git status"
        with self.assertRaisesRegex(
            ValueError,
            "pre_tool rewrite of 'git status': rewrite missing RTK launcher: 'echo git status'",
        ):
            self.validate()

    def test_quoted_and_empty_payloads(self) -> None:
        bench.validate_rewrite("rtk find . -name '*.py'", "find . -name '*.py'")
        with self.assertRaisesRegex(ValueError, "empty requested command"):
            bench.validate_rewrite("", "")

    def test_compound_rewrite_preserves_both_commands(self) -> None:
        self.request = bench.pre_tool_request(bench.CASES["compound"][0], "call-1")
        first = "env TOKENLESS_DATA_DIR='a b' '/plugin dir/tokenless' rtk git status"
        command = first + " && TOKENLESS_RTK_RUN_ID=1 '/legacy dir/rtk' ls -la ."
        self.arguments["command"] = command
        self.assertEqual(self.validate(), command)
        for tail, message in (
            ("", "separator"),
            (" || rtk ls -la .", "separator"),
            (" && echo rtk", "launcher"),
            (" && rtk ls -la /", "requested command"),
        ):
            self.arguments["command"] = first + tail
            with self.subTest(tail=tail), self.assertRaisesRegex(ValueError, message):
                self.validate()

    def test_legacy_grep_pipeline_keeps_its_input(self) -> None:
        self.request = bench.pre_tool_request(bench.CASES["native_grep"][0], "call-1")
        prefix = "rtk git status && rtk ls -la /tmp && cat package.json | "
        self.arguments["command"] = prefix + "rtk grep version"
        self.assertEqual(self.validate(), self.arguments["command"])
        for tail in ("echo rtk", "grep version"):
            self.arguments["command"] = prefix + tail
            with (
                self.subTest(tail=tail),
                self.assertRaisesRegex(ValueError, "launcher"),
            ):
                self.validate()

        read = "rtk read package.json"
        for original, command in (
            ("cat package.json", read),
            (
                bench.CASES["native_grep"][0],
                f"rtk git status && rtk ls -la /tmp && {read} | rtk grep version",
            ),
        ):
            with self.subTest(command=command):
                self.request = bench.pre_tool_request(original, "call-1")
                self.arguments["command"] = command
                self.assertEqual(self.validate(), command)

    def test_version_contract_preserves_grep_policy_change(self) -> None:
        legacy, old_actions = bench.version_contract(Path("/old"), "tokenless 0.9.1")
        current, new_actions = bench.version_contract(Path("/new"), "tokenless 0.9.4")
        self.assertEqual(legacy, ["/old/bin/rtk"])
        self.assertEqual(current, ["/new/bin/tokenless", "rtk"])
        self.assertEqual(old_actions["native_grep"], "replace_arguments")
        self.assertEqual(new_actions["native_grep"], "passthrough")
        for name in bench.CASES.keys() - {"native_grep"}:
            self.assertEqual(old_actions[name], new_actions[name])

    def test_rejects_passthrough_as_rewrite(self) -> None:
        self.response["result"].update(
            action="passthrough",
            output_optimization="none",
            arguments=self.request["input"]["arguments"],
        )
        with self.assertRaises(ValueError):
            self.validate()
        self.assertEqual(self.validate("passthrough"), "git status")

    def test_rejects_silent_hook_failure(self) -> None:
        with self.assertRaises(KeyError):
            bench.validate_response("hook", "{}", self.request, "replace_arguments")

    def test_rejects_malformed_or_wrong_operation(self) -> None:
        with self.assertRaises(ValueError):
            bench.validate_response(
                "pre_tool", "not json", self.request, "replace_arguments"
            )
        self.response["operation"] = "post_tool"
        with self.assertRaises(ValueError):
            self.validate()

    def test_rejects_unchanged_command_and_lost_arguments(self) -> None:
        self.arguments["command"] = "git status"
        with self.assertRaises(ValueError):
            self.validate()
        self.arguments["command"] = self.rewritten
        del self.arguments["timeout"]
        with self.assertRaises(ValueError):
            self.validate()

    def test_rejects_disagreeing_host_commands(self) -> None:
        response = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "updatedInput": self.arguments,
                "tool_input": {"command": "git status"},
            }
        }
        with self.assertRaises(ValueError):
            bench.validate_response(
                "hook", json.dumps(response), self.request, "replace_arguments"
            )

    def test_normalization_retains_command_semantics(self) -> None:
        command = "env TOKENLESS_DATA_DIR=/state TOKENLESS_RTK_RUN_ID=" + "a" * 32
        command += " /plugin/bin/tokenless rtk git status && echo sentinel"
        normalized = bench.normalize_command(command, Path("/plugin"), Path("/state"))
        self.assertEqual(
            normalized,
            "env TOKENLESS_DATA_DIR=<state> TOKENLESS_RTK_RUN_ID=<run> "
            "<rtk> git status && echo sentinel",
        )
        legacy = command.replace("/plugin/bin/tokenless rtk", "/plugin/bin/rtk")
        self.assertEqual(
            bench.normalize_command(legacy, Path("/plugin"), Path("/state")),
            normalized,
        )

    def test_nearest_rank_percentiles_include_every_sample(self) -> None:
        result = bench.summarize(list(range(1, 31)))
        self.assertEqual(result["n"], 30)
        self.assertEqual(result["median_ms"], 15.5)
        self.assertEqual(result["p90_ms"], 27)
        self.assertEqual(result["p95_ms"], 29)

    def test_normalization_accepts_core_and_python_path_quoting(self) -> None:
        # These literal spellings follow Core's POSIX shell_quote, including
        # its stricter safe-character set and different apostrophe escaping.
        for suffix, quoted in (
            ("+", "'/plugin+/bin/tokenless'"),
            ("'s", "'/plugin'\\''s/bin/tokenless'"),
        ):
            plugin = Path("/plugin" + suffix)
            tail = "git status && printf '%s' 'a+b'"
            for path in (quoted, shlex.quote(str(plugin / "bin/tokenless"))):
                with self.subTest(suffix=suffix, path=path):
                    command = f"env TOKENLESS_DATA_DIR='/state+' {path} rtk {tail}"
                    self.assertEqual(
                        bench.normalize_command(command, plugin, Path("/state+")),
                        f"env TOKENLESS_DATA_DIR=<state> <rtk> {tail}",
                    )
                    legacy = command.replace("/bin/tokenless", "/bin/rtk").replace(
                        " rtk ", " "
                    )
                    self.assertEqual(
                        bench.normalize_command(legacy, plugin, Path("/state+")),
                        f"env TOKENLESS_DATA_DIR=<state> <rtk> {tail}",
                    )

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks required")
    def test_variants_normalize_symlinked_state_without_core(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            real = root / "real"
            real.mkdir()
            alias = root / "alias"
            alias.symlink_to(real, target_is_directory=True)
            variants = {}
            for label in ("before", "after"):
                plugin = root / label
                (plugin / "bin").mkdir(parents=True)
                (plugin / "bin/tokenless").write_bytes(b"fixture")
                variants[label] = plugin
            overrides = {"DSH_SHELL": "1"}
            for prefix in ("TOKENLESS", "DSH_TOKENLESS"):
                for name in ("DATA_DIR", "STATS_DB", "STASH_DB"):
                    overrides[f"{prefix}_{name}"] = str(root / "external")
            observed = {}

            def respond(
                args: list[str], data: str, env: dict, cwd: Path
            ) -> tuple[float, subprocess.CompletedProcess]:
                state = Path(env["TOKENLESS_DATA_DIR"])
                observed[state.name] = state
                self.assertEqual(env["TOKENLESS_STATS_DB"], str(state / "stats.db"))
                self.assertEqual(env["TOKENLESS_STASH_DB"], str(state / "stash.db"))
                for name in ("DATA_DIR", "STATS_DB", "STASH_DB"):
                    self.assertNotIn(f"DSH_TOKENLESS_{name}", env)
                if args[-1] == "--version":
                    output = "rtk 0.49.0" if "rtk" in args else "tokenless 0.9.4"
                elif "rtk" in args:
                    output = cli_output
                else:
                    # Core emits canonical paths even if its input used a symlink.
                    plugin = Path(env["QODER_PLUGIN_ROOT"])
                    command = (
                        f"env TOKENLESS_DATA_DIR={shlex.quote(str(state.resolve()))} "
                        f"{shlex.quote(str(plugin / 'bin/tokenless'))} rtk git status"
                    )
                    payload = json.loads(data)
                    if args[0] == "bash":
                        arguments = {**payload["tool_input"], "command": command}
                        value = {
                            "hookSpecificOutput": {
                                "hookEventName": "PreToolUse",
                                "updatedInput": arguments,
                                "tool_input": {"command": command},
                            }
                        }
                    else:
                        value = {
                            "protocol_version": 2,
                            "operation": "pre_tool",
                            "result": {
                                "action": "replace_arguments",
                                "output_optimization": "rtk",
                                "arguments": {
                                    **payload["input"]["arguments"],
                                    "command": command,
                                },
                            },
                        }
                    output = json.dumps(value)
                return 1.0, subprocess.CompletedProcess(args, 0, output, "")

            with (
                patch.dict(os.environ, overrides),
                patch.object(tempfile, "tempdir", str(alias)),
                patch.object(bench, "CASES", {"git": bench.CASES["git"]}),
                patch.object(bench, "run_process", side_effect=respond),
            ):
                cli_output = "echo git status"
                with self.assertRaisesRegex(
                    ValueError,
                    "/git/rtk_cli: rewrite missing RTK launcher: 'echo git status'",
                ):
                    bench.benchmark(variants, root, samples=1, warmup=0, seed=1)
                cli_output = "rtk git status"
                report = bench.benchmark(variants, root, samples=1, warmup=0, seed=1)
            self.assertEqual(set(observed), set(variants))
            self.assertEqual(len(set(observed.values())), 2)
            for state in observed.values():
                self.assertEqual(state, state.resolve())
            for variant in report["variants"].values():
                for layer in ("git/hook", "git/pre_tool"):
                    self.assertEqual(
                        variant["normalized_commands"][layer],
                        "env TOKENLESS_DATA_DIR=<state> <rtk> git status",
                    )


@unittest.skipUnless(os.name == "posix", "POSIX executable lookup required")
class BenchmarkHookPathTest(unittest.TestCase):
    def setUp(self) -> None:
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name).resolve()
        self.tools = self.root / "hook tools"
        self.tools.mkdir()
        for name in ("bash", "python3"):
            self.make_executable(self.tools / name)
        self.variants = {label: self.root / label for label in ("before", "after")}
        for plugin in self.variants.values():
            (plugin / "bin").mkdir(parents=True)
            self.make_executable(plugin / "bin/tokenless")

    def make_executable(self, path: Path) -> None:
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o755)

    def test_reports_python_selected_from_benchmark_cwd(self) -> None:
        version = subprocess.CompletedProcess([], 0, "tokenless fixture\n", "")
        with (
            patch.dict(os.environ, {"PATH": self.tools.name}),
            patch.object(bench, "CASES", {}),
            patch.object(bench, "run_process", return_value=(0, version)) as run,
        ):
            report = bench.benchmark(self.variants, self.root, 1, 0, 1)

        self.assertEqual(report["hook_python"], str(self.tools / "python3"))
        run.assert_called()
        for call in run.call_args_list:
            path = call.args[2]["PATH"]
            self.assertEqual(shutil.which("python3", path=path), str(self.tools / "python3"))

    def test_rejects_staged_hook_executables_before_running_processes(self) -> None:
        for name in ("dirname", "uname"):
            self.make_executable(self.tools / name)

        for name in ("bash", "python3", "dirname", "uname"):
            with self.subTest(name=name):
                staged = self.variants["after"] / "bin" / name
                self.make_executable(staged)
                try:
                    with (
                        patch.dict(os.environ, {"PATH": str(self.tools)}),
                        patch.object(bench, "run_process") as run,
                        self.assertRaisesRegex(ValueError, f"after: staged bin selects {name}"),
                    ):
                        bench.benchmark(self.variants, self.root, 1, 0, 1)
                    run.assert_not_called()
                finally:
                    staged.unlink()


@unittest.skipUnless(os.name == "posix" and BINARY.is_file(), "POSIX Core required")
class BenchmarkStateIsolationTest(unittest.TestCase):
    def stage_plugin(self, tree: Path) -> Path:
        adapters = ROOT / "adapters/tokenless"
        common = tree / "common/hooks"
        shutil.copytree(
            adapters / "common/hooks",
            common,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        shutil.copy2(adapters / "hook_dispatch.py", tree)
        plugin = tree / "qwenwork"
        shutil.copytree(adapters / "qwenwork", plugin, symlinks=True)
        # Exercise the actual shared Hook on both Linux and macOS.
        shutil.copy2(common / "run-hook.sh", plugin / "hooks/run-hook.sh")
        (plugin / "bin").mkdir()
        os.link(BINARY, plugin / "bin/tokenless")
        return plugin

    def test_core_rewrites_match_across_differently_quoted_paths(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT / "target") as temp:
            root = Path(temp).resolve()
            variants = {
                label: self.stage_plugin(root / label) for label in ("before+", "after")
            }
            with patch.object(
                bench,
                "CASES",
                {name: bench.CASES[name] for name in ("git", "compound")},
            ):
                report = bench.benchmark(variants, root, samples=1, warmup=0, seed=1)
            before, after = report["variants"].values()
            self.assertEqual(
                before["normalized_commands"], after["normalized_commands"]
            )
            for name in ("git", "compound"):
                for layer in ("hook", "pre_tool"):
                    command = before["normalized_commands"][f"{name}/{layer}"]
                    self.assertIn("<rtk> git status", command)
                    self.assertIn("TOKENLESS_DATA_DIR=<state>", command)

    def test_inherited_databases_remain_untouched(self) -> None:
        for managed in (False, True):
            with self.subTest(managed=managed), tempfile.TemporaryDirectory(
                dir=ROOT / "target"
            ) as temp:
                root = Path(temp).resolve()
                external = root / "external"
                external.mkdir()
                for name in ("stats.db", "stash.db"):
                    with closing(sqlite3.connect(external / name)) as db:
                        db.execute("CREATE TABLE sentinel (value TEXT)")
                        db.commit()

                def snapshot() -> dict[str, str]:
                    return {
                        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                        for p in external.iterdir()
                    }

                original = snapshot()
                prefix = "DSH_TOKENLESS" if managed else "TOKENLESS"
                overrides = {
                    f"{namespace}_{name}": ""
                    for namespace in ("TOKENLESS", "DSH_TOKENLESS")
                    for name in ("DATA_DIR", "STATS_DB", "STASH_DB")
                }
                overrides.update(
                    {
                        "DSH_SHELL": "1" if managed else "0",
                        f"{prefix}_DATA_DIR": str(external),
                        f"{prefix}_STATS_DB": str(external / "stats.db"),
                        f"{prefix}_STASH_DB": str(external / "stash.db"),
                    }
                )
                variants = {}
                for label in ("before", "after"):
                    variants[label] = self.stage_plugin(root / label)

                observed = {}
                run_process = bench.run_process

                def observe(
                    args: list[str], data: str, env: dict, cwd: Path
                ) -> tuple[float, subprocess.CompletedProcess]:
                    result = run_process(args, data, env, cwd)
                    if "compress" in args:
                        state = Path(env["TOKENLESS_DATA_DIR"])
                        stats = state / "stats.db"
                        self.assertEqual(
                            snapshot(),
                            original,
                            "benchmark modified the caller's databases",
                        )
                        self.assertTrue(stats.is_file(), "private stats DB missing")
                        with closing(sqlite3.connect(stats)) as db:
                            db.execute("SELECT COUNT(*) FROM stats").fetchone()
                        observed[state.name] = stats
                        self.assertEqual(
                            env["TOKENLESS_STASH_DB"], str(state / "stash.db")
                        )
                        for name in ("DATA_DIR", "STATS_DB", "STASH_DB"):
                            self.assertNotIn(f"DSH_TOKENLESS_{name}", env)
                    return result

                with (
                    patch.dict(os.environ, overrides),
                    patch.object(
                        bench, "CASES", {"unsupported": bench.CASES["unsupported"]}
                    ),
                    patch.object(bench, "run_process", side_effect=observe),
                ):
                    bench.benchmark(variants, root, samples=1, warmup=0, seed=1)
                self.assertEqual(set(observed), set(variants))
                self.assertEqual(len(set(observed.values())), 2)
                self.assertEqual(snapshot(), original)


def run_paused_benchmark(argv, channel, stage) -> None:
    real_access, real_is_dir, real_mkdir = os.access, Path.is_dir, Path.mkdir
    parent = Path(argv[-1]).parent
    paused = False

    def pause(point, path):
        nonlocal paused
        if stage == point and path == parent and not paused:
            paused = True
            channel.send(stage)
            channel.recv()

    def is_dir(path):
        result = real_is_dir(path)
        if not result:
            pause("scan", path)
        return result

    def mkdir(path, *args, **kwargs):
        pause("mkdir", path)
        return real_mkdir(path, *args, **kwargs)

    def access(path, mode, **kwargs):
        pause("preflight", path)
        return real_access(path, mode, **kwargs)

    def sample(*_args):
        if stage == "sampling":
            channel.send(stage)
            if channel.recv() == "abort":
                raise SystemExit(3)
        return {"variants": {}}

    with (
        channel,
        patch.object(sys, "argv", argv),
        patch.object(Path, "is_dir", is_dir),
        patch.object(Path, "mkdir", mkdir),
        patch.object(os, "access", access),
        patch.object(bench, "benchmark", sample),
    ):
        bench.main()


class BenchmarkVariantRootTest(unittest.TestCase):
    def setUp(self) -> None:
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(fixture.name)
        self.root = Path.cwd().resolve()
        self.spaced_plugin = self.root / " staged plugin"
        for plugin in (self.root, self.spaced_plugin):
            for resource in ("bin/tokenless", "hooks/run-hook.sh", "hooks/shared/rewrite_hook.py"):
                path = plugin / resource
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
        self.report = self.root / "report.json"

    def argv(self, root: str) -> list[str]:
        return [str(SOURCE), "--variant", f"before={root}", "--output", str(self.report)]

    def assert_rejected_before_timing(self, argv: list[str], message: str) -> None:
        original = self.report.read_bytes() if self.report.exists() else None
        error = io.StringIO()
        with (
            patch.object(sys, "argv", argv),
            patch.object(
                bench, "benchmark", return_value={"variants": {}}
            ) as benchmark,
            redirect_stderr(error),
            self.assertRaises(SystemExit) as raised,
        ):
            bench.main()
        self.assertEqual(raised.exception.code, 2)
        self.assertIn(message, error.getvalue())
        benchmark.assert_not_called()
        if original is None:
            self.assertFalse(self.report.exists())
        else:
            self.assertEqual(self.report.read_bytes(), original)

    def test_read_only_output_file_before_timing(self) -> None:
        self.report.write_bytes(b"previous report")
        self.addCleanup(self.report.chmod, 0o600)
        self.report.chmod(0o444)
        if os.access(self.report, os.W_OK):
            self.skipTest("process can write to read-only files")
        self.assertTrue(os.access(self.root, os.W_OK | os.X_OK))
        self.assert_rejected_before_timing(self.argv("."), "--output is not writable")

    def test_rejects_invalid_output_before_timing(self) -> None:
        for output, message in (
            (self.root, "--output is a directory"),
            (self.root / "bin/tokenless/report.json", "--output parent is not a directory"),
        ):
            with self.subTest(output=output):
                self.assert_rejected_before_timing(
                    [*self.argv(".")[:-1], str(output)], message
                )

    def test_denied_output_parent_before_timing(self) -> None:
        with patch.object(os, "access", return_value=False):
            self.assert_rejected_before_timing(self.argv("."), "--output parent is not writable")

    def test_denied_recreated_parent_before_timing(self) -> None:
        parent = self.root / "reports"
        parent.mkdir()
        self.report = parent / "report.json"

        def deny(path, mode):
            self.assertEqual(path, parent)
            self.assertTrue(parent.is_dir())
            if access.call_count == 1:
                parent.rmdir()
            return False

        with patch.object(os, "access", side_effect=deny) as access:
            self.assert_rejected_before_timing(
                self.argv("."), "--output parent is not writable"
            )
        self.assertEqual(access.call_count, bench.PARENT_ATTEMPTS)
        self.assertFalse(parent.exists())

    @unittest.skipUnless(os.name == "posix", "requires POSIX directory permissions")
    def test_read_only_output_parent_before_timing(self) -> None:
        parent = self.root / "readonly"
        parent.mkdir(mode=0o555)
        self.addCleanup(parent.chmod, 0o755)
        if os.access(parent, os.W_OK):
            self.skipTest("process can write to read-only directories")
        self.report = parent / "report.json"
        self.assert_rejected_before_timing(self.argv("."), "--output parent is not writable")

    def run_successful_output(self) -> None:
        with (
            patch.object(sys, "argv", self.argv(".")),
            patch.object(bench, "benchmark", return_value={"variants": {}}) as timing,
            redirect_stdout(io.StringIO()),
        ):
            bench.main()
        timing.assert_called_once()
        self.assertEqual(json.loads(self.report.read_text()), {"variants": {}})

    @unittest.skipUnless(os.name == "posix", "requires POSIX directory permissions")
    def test_updates_writable_report_in_read_only_parent(self) -> None:
        parent = self.root / "reports"
        parent.mkdir()
        self.report = parent / "report.json"
        self.report.write_text("previous report")
        self.report.chmod(0o644)
        self.addCleanup(parent.chmod, 0o755)
        parent.chmod(0o555)
        if os.access(parent, os.W_OK):
            self.skipTest("process can write to read-only directories")
        self.run_successful_output()

    def test_another_run_creates_parent_before_mkdir(self) -> None:
        self.report = self.root / "shared" / "report.json"
        mkdir = Path.mkdir
        other = self.report.with_name("other.json")

        def concurrent_mkdir(path, *args, **kwargs):
            if path == self.report.parent:
                mkdir(path)
                other.write_text("other report")
            mkdir(path, *args, **kwargs)

        with patch.object(Path, "mkdir", concurrent_mkdir):
            self.run_successful_output()
        self.assertEqual(other.read_text(), "other report")

    @unittest.skipUnless(os.name == "posix", "requires POSIX file permissions")
    def test_new_report_respects_umask(self) -> None:
        for mask in (0o022, 0o077):
            with self.subTest(mask=mask):
                self.report = self.root / f"report-{mask}.json"
                previous = os.umask(mask)
                try:
                    self.run_successful_output()
                finally:
                    os.umask(previous)
                self.assertEqual(self.report.stat().st_mode & 0o777, 0o666 & ~mask)

    def test_creates_nested_output(self) -> None:
        self.report = self.root / "new" / "nested" / "report.json"

        def fake_benchmark(*_args: object) -> dict:
            self.assertTrue(self.report.parent.is_dir())
            return {"variants": {}}

        with (
            patch.object(sys, "argv", self.argv(".")),
            patch.object(bench, "benchmark", side_effect=fake_benchmark),
            redirect_stdout(io.StringIO()),
        ):
            bench.main()
        self.assertEqual(json.loads(self.report.read_text()), {"variants": {}})

    def test_failed_sampling_removes_new_empty_directories(self) -> None:
        self.report = self.root / "new" / "nested" / "report.json"
        with (
            patch.object(sys, "argv", self.argv(".")),
            patch.object(bench, "benchmark", side_effect=ValueError("rewrite differs")),
            self.assertRaisesRegex(ValueError, "rewrite differs"),
        ):
            bench.main()
        self.assertFalse((self.root / "new").exists())

    def test_peer_removes_parent_after_mkdir_collision(self) -> None:
        parent = self.root / "reports"
        self.report = parent / "report.json"
        mkdir = Path.mkdir
        collided = False

        def collide(path, *args, **kwargs):
            nonlocal collided
            if path == parent and not collided:
                collided = True
                mkdir(path)
                try:
                    mkdir(path)
                finally:
                    path.rmdir()
            return mkdir(path, *args, **kwargs)

        with patch.object(Path, "mkdir", collide):
            self.run_successful_output()
        self.assertTrue(collided)

    def test_peer_recreates_parent_during_failed_access(self) -> None:
        parent = self.root / "reports"
        parent.mkdir()
        self.report = parent / "report.json"
        real_access = os.access

        def recreate(path, mode):
            if path == parent and access.call_count <= 2:
                parent.rmdir()
                result = real_access(path, mode)
                parent.mkdir()
                return result
            return real_access(path, mode)

        with patch.object(os, "access", side_effect=recreate) as access:
            self.run_successful_output()
        self.assertEqual(access.call_count, 3)

    def test_repeated_parent_loss_before_temporary_open(self) -> None:
        parent = self.root / "reports"
        parent.mkdir()
        self.report = parent / "report.json"
        real_open = Path.open
        losses = 0

        def remove(path, mode="r", *args, **kwargs):
            nonlocal losses
            if path.parent == parent and mode == "x" and losses < 2:
                parent.rmdir()
                losses += 1
            return real_open(path, mode, *args, **kwargs)

        with patch.object(Path, "open", remove):
            self.run_successful_output()
        self.assertEqual(losses, 2)

    def test_failed_publish_cleans_recreated_parent(self) -> None:
        parent = self.root / "reports"
        parent.mkdir()
        self.report = parent / "report.json"

        def sample(*_args):
            parent.rmdir()
            return {"variants": {}}

        with (
            patch.object(sys, "argv", self.argv(".")),
            patch.object(bench, "benchmark", side_effect=sample),
            patch.object(os, "replace", side_effect=OSError("disk full")),
            self.assertRaisesRegex(SystemExit, "disk full"),
        ):
            bench.main()
        self.assertFalse(parent.exists())

    def test_concurrent_abort_during_sampling_preserves_report(self) -> None:
        self.assert_concurrent_abort_preserves_report("sampling")

    def test_concurrent_abort_during_preflight_preserves_report(self) -> None:
        self.assert_concurrent_abort_preserves_report("preflight")

    def start_paused(self, output, pause_at):
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe()
        self.addCleanup(parent.close)
        argv = [*self.argv(".")[:-1], str(output)]
        process = context.Process(
            target=run_paused_benchmark, args=(argv, child, pause_at)
        )
        with child:
            process.start()
        self.addCleanup(process.join, 10)
        self.addCleanup(process.terminate)
        self.assertTrue(parent.poll(10), f"{output} did not reach {pause_at}")
        self.assertEqual(parent.recv(), pause_at)
        return process, parent

    def test_concurrent_creation_after_negative_scan(self) -> None:
        reports = self.root / "reports"
        b, second = self.start_paused(reports / "b.json", "scan")
        self.assertFalse(reports.exists())
        a, first = self.start_paused(reports / "a.json", "sampling")
        self.assertTrue(reports.is_dir())
        second.send("publish")
        b.join(10)
        self.assertEqual(b.exitcode, 0)
        first.send("abort")
        a.join(10)
        self.assertEqual(a.exitcode, 3)
        self.assertEqual(json.loads((reports / "b.json").read_text()), {"variants": {}})

    def test_concurrent_abort_before_nested_mkdir(self) -> None:
        self.assert_concurrent_abort_preserves_report("mkdir", "nested/b.json")

    def assert_concurrent_abort_preserves_report(self, stage, name="b.json") -> None:
        reports = self.root / "reports"
        a, first = self.start_paused(reports / "a.json", "sampling")
        self.assertTrue(reports.is_dir())
        b, second = self.start_paused(reports / name, stage)
        first.send("abort")
        a.join(10)
        self.assertEqual(a.exitcode, 3)
        self.assertFalse(reports.exists())
        second.send("publish")
        b.join(10)
        self.assertEqual(b.exitcode, 0)
        self.assertFalse((reports / "a.json").exists())
        self.assertEqual(json.loads((reports / name).read_text()), {"variants": {}})

    def test_report_becomes_read_only_during_sampling(self) -> None:
        original = b"previous report\x00\xff"
        self.report.write_bytes(original)
        before = set(self.root.iterdir())
        self.addCleanup(self.report.chmod, 0o600)
        process, channel = self.start_paused(self.report, "sampling")
        self.report.chmod(0o444)
        if os.access(self.report, os.W_OK):
            self.skipTest("process can write to read-only files")
        self.assertTrue(os.access(self.root, os.W_OK | os.X_OK))
        channel.send("publish")
        process.join(10)
        self.assertEqual(process.exitcode, 1)
        self.assertEqual(self.report.read_bytes(), original)
        self.assertEqual(set(self.root.iterdir()), before)

    def test_rechecks_report_before_replace(self) -> None:
        self.report.write_bytes(b"old")
        before = set(self.root.iterdir())
        real_access = os.access

        def access(path, mode):
            if path == self.report and set(self.root.iterdir()) != before:
                return False
            return real_access(path, mode)

        with (
            patch.object(os, "access", access),
            self.assertRaisesRegex(SystemExit, "cannot write --output"),
        ):
            self.run_successful_output()
        self.assertEqual(self.report.read_bytes(), b"old")
        self.assertEqual(set(self.root.iterdir()), before)

    def test_output_changes_to_symlink_during_sampling(self) -> None:
        target = self.root / "target.json"
        target.write_bytes(b"old")
        self.report.write_bytes(b"previous report")

        def sample(*_args):
            self.report.unlink()
            try:
                self.report.symlink_to(target.name)
            except OSError as error:
                self.skipTest(str(error))
            return {"variants": {}}

        with (
            patch.object(sys, "argv", self.argv(".")),
            patch.object(bench, "benchmark", sample),
            redirect_stdout(io.StringIO()),
        ):
            bench.main()
        self.assertTrue(self.report.is_symlink())
        self.assertEqual(json.loads(target.read_text()), {"variants": {}})

    def test_output_symlink_keeps_its_target(self) -> None:
        target = self.root / "target.json"
        target.write_text("old")
        try:
            self.report.symlink_to(target)
        except OSError as error:
            self.skipTest(str(error))
        with (
            patch.object(sys, "argv", self.argv(".")),
            patch.object(bench, "benchmark", return_value={"variants": {}}),
            redirect_stdout(io.StringIO()),
        ):
            bench.main()
        self.assertTrue(self.report.is_symlink())
        self.assertEqual(json.loads(target.read_text()), {"variants": {}})

    def test_reports_late_output_failure(self) -> None:
        self.report.write_bytes(b"previous report")
        before = set(self.root.iterdir())
        error = io.StringIO()
        with (
            patch.object(sys, "argv", self.argv(".")),
            patch.object(bench, "benchmark", return_value={"variants": {}}) as timing,
            patch.object(os, "replace", side_effect=OSError("disk full")),
            redirect_stderr(error),
            self.assertRaises(SystemExit) as raised,
        ):
            bench.main()
        timing.assert_called_once()
        self.assertEqual(self.report.read_bytes(), b"previous report")
        self.assertEqual(set(self.root.iterdir()), before)
        self.assertIn("cannot write --output", str(raised.exception))
        self.assertIn("disk full", str(raised.exception))
        self.assertEqual(error.getvalue(), "")

    def test_rejects_unusable_roots_before_timing(self) -> None:
        for root, message in (
            ("", "requires a non-empty plugin root"),
            (" \t\n", "requires a non-empty plugin root"),
            ("missing", "plugin root is not resolvable"),
        ):
            with self.subTest(root=root):
                self.assert_rejected_before_timing(self.argv(root), f"variant 'before' {message}")

    def test_rejects_missing_working_directory_before_timing(self) -> None:
        self.assert_rejected_before_timing(
            [*self.argv("."), "--cwd", "missing"], "--cwd is not resolvable"
        )

    def test_rejects_symbolic_link_loops_before_timing(self) -> None:
        try:
            (self.root / "loop-a").symlink_to("loop-b", target_is_directory=True)
            (self.root / "loop-b").symlink_to("loop-a", target_is_directory=True)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                self.skipTest("Windows account cannot create symbolic links")
            raise

        for argv, message in (
            (self.argv("loop-a"), "variant 'before' plugin root is not resolvable"),
            ([*self.argv("."), "--cwd", "loop-a"], "--cwd is not resolvable"),
        ):
            with self.subTest(argv=argv):
                self.assert_rejected_before_timing(argv, message)

    def test_resolves_explicit_roots_without_trimming_the_path(self) -> None:
        for root, expected in ((".", self.root), (self.spaced_plugin.name, self.spaced_plugin)):
            with self.subTest(root=root), ExitStack() as stack:
                stack.enter_context(patch.object(sys, "argv", self.argv(root)))
                benchmark = stack.enter_context(
                    patch.object(bench, "benchmark", return_value={"variants": {}})
                )
                stack.enter_context(redirect_stdout(io.StringIO()))
                bench.main()
                benchmark.assert_called_once()
                self.assertEqual(benchmark.call_args.args[:2], ({"before": expected}, self.root))
                self.assertTrue(self.report.is_file())


class BoundedFingerprintTest(unittest.TestCase):
    def test_fingerprint_hashes_stream_without_whole_file_reads(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            plugin = Path(temp) / "plugin"
            (plugin / "bin").mkdir(parents=True)
            (plugin / "hooks").mkdir()
            binary = plugin / "bin/tokenless"
            binary.write_bytes(b"tokenless-binary" * 20000)
            (plugin / "hooks/hook.py").write_text("print('ok')\n", encoding="utf-8")

            expected_adapter = hashlib.sha256()
            for path in sorted(
                path
                for path in plugin.rglob("*")
                if path.is_file()
                and path.suffix in {".py", ".sh", ".json"}
                and "__pycache__" not in path.parts
            ):
                expected_adapter.update(str(path.relative_to(plugin)).encode() + b"\0")
                expected_adapter.update(path.read_bytes())

            with patch.object(
                Path, "read_bytes", side_effect=AssertionError("whole-file read")
            ):
                result = bench.fingerprint(plugin)

            self.assertEqual(
                result["binary_sha256"], hashlib.sha256(binary.read_bytes()).hexdigest()
            )
            self.assertEqual(result["adapter_sha256"], expected_adapter.hexdigest())

    def test_benchmark_hashes_legacy_rtk_from_its_own_binary(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            plugin = root / "plugin"
            (plugin / "bin").mkdir(parents=True)
            tokenless = plugin / "bin/tokenless"
            rtk = plugin / "bin/rtk"
            tokenless.write_bytes(b"tokenless-binary" * 20000)
            rtk.write_bytes(b"r" * (bench._SHA256_CHUNK_SIZE + 1))

            def respond(args, data, env, cwd):
                output = "rtk 0.9.1\n" if args[0] == str(rtk) else "tokenless 0.9.1\n"
                return 0.0, subprocess.CompletedProcess(args, 0, output, "")

            with (
                patch.object(
                    Path, "read_bytes", side_effect=AssertionError("whole-file read")
                ),
                patch.object(bench, "CASES", {}),
                patch.object(
                    bench,
                    "version_contract",
                    return_value=([str(rtk)], {}),
                ),
                patch.object(bench, "run_process", side_effect=respond),
            ):
                report = bench.benchmark(
                    {"legacy": plugin}, root, samples=1, warmup=0, seed=1
                )

            metadata = report["variants"]["legacy"]
            self.assertEqual(
                metadata["binary_sha256"],
                hashlib.sha256(tokenless.read_bytes()).hexdigest(),
            )
            self.assertEqual(
                metadata["rtk_binary_sha256"],
                hashlib.sha256(rtk.read_bytes()).hexdigest(),
            )
            self.assertNotEqual(
                metadata["binary_sha256"], metadata["rtk_binary_sha256"]
            )


if __name__ == "__main__":
    unittest.main()
