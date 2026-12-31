"""Guard Adapter selection, shared coverage and bounded parallel execution."""

import json
import subprocess
from contextlib import contextmanager
from unittest.mock import Mock, patch

from test_ci_checks import AW, GateFixture, gate


class WorkspaceTests(GateFixture):
    def test_private_paths_and_shared_consumers(self):
        cases = {
            "crates/aw-adapter/src/adapters/codex/preflight.rs": {"codex"},
            "crates/aw-adapter/native/deepseek-harness/hooks.mjs": {"deepseek", "pi"},
            "crates/aw-cli/tests/fixtures/qoder_sdk/parser.mjs": {"qoder_sdk", "pi"},
            "sdk/typescript-adapters/pi/src/index.mjs": {"pi", "qoder_sdk"},
            "crates/aw-cli/tests/qoder_sdk/tool_scope.rs": {"qoder_sdk", "pi"},
            "crates/aw-adapter/native/qwenpaw/aw_skill.py": {"agentscope", "qwenpaw"},
            "crates/aw-adapter/native/claude-sdk/aw_final.py": {"claude_sdk", "qoder_sdk", "qwenpaw"},
        }
        for path, consumers in cases.items():
            with self.subTest(path=path):
                selected = gate.adapter_tests({"src/aw/" + path})
                self.assertLessEqual(consumers, set(selected.split(",")))
        guide = "docs/developer-guide/en/aw/agents/codex.md"
        fixture = "src/aw/crates/aw-cli/tests/fixtures/codex/cli.py"
        self.assertEqual(gate.adapter_tests({guide, fixture}), "codex")
        self.assertEqual(gate.adapter_tests({guide}), "all")
        for path in ("src/aw/crates/aw-adapter/native/shared/tool-hooks.mjs",
                     "src/aw/crates/aw-adapter/src/adapters/sdk_tools.rs",
                     "src/aw/crates/aw-adapter/src/adapters/pi_extra.rs",
                     "src/aw/crates/aw-cli/tests/launcher.rs", "src/aw/sdk/typescript/src/client.mjs",
                     "src/aw/crates/aw-cli/tests/fixtures/launcher/app.py",
                     "src/aw/Cargo.lock", "providers/tokenless/src/lib.rs", ".github/workflows/aw-ci.yml"):
            with self.subTest(path=path):
                self.assertEqual(gate.adapter_tests({"src/aw/crates/aw-cli/tests/pi.rs", path}), "all")

    def test_adapter_selection_includes_every_declared_matrix_consumer(self):
        matrix = json.loads((AW / "tests/regression-matrix.json").read_text())
        for name, (agent, _, _) in gate.ADAPTER_TESTS.items():
            row = matrix["agents"][agent]
            cases = set(row["security"] + row["tokenless"] + row["lifecycle"])
            for profile in row.get("approval_profiles", {}).values():
                cases.update(profile["cases"])
            for event in row["events"].values():
                for references in event.values():
                    cases.update(references)
            targets = {matrix["cases"][case]["target"] for case in cases}
            selected = gate.adapter_tests({f"src/aw/crates/aw-cli/tests/{name}.rs"})
            omitted = gate.ADAPTER_TESTS.keys() - set(selected.split(","))
            self.assertFalse(targets & {f"aw-cli/test/{target}" for target in omitted}, agent)

    targets = {"aw-cli/test/pi", "aw-cli/test/qoder_sdk", "aw-cli/test/codex",
               "aw-cli/test/launcher", "aw-cli/test/sdk_protocol", "aw-cli/test/new",
               "aw-service/lib/aw_service", "aw-cli/bin/aw", "aw-core/test/execution"}

    def test_only_unrelated_private_targets_can_be_omitted(self):
        for plan in ("all", "", "unknown", "pi,qoder_sdk"):
            with self.subTest(plan=plan), patch.object(gate, "running") as start, \
                    patch.object(gate, "run") as docs:
                start.return_value.__enter__.return_value.returncode = 0
                gate.workspace_tests(self.targets, plan)
                common, private = [call.args[0] for call in start.call_args_list]
                self.assertIn("--lib", common)
                self.assertIn("--bins", common)
                self.assertEqual(common[common.index("--bins") + 1:],
                                 ["--test", "execution", "--test", "launcher", "--test", "new",
                                  "--test", "sdk_protocol"])
                expected = ["--test", "pi", "--test", "qoder_sdk"]
                if plan != "pi,qoder_sdk":
                    expected = ["--test", "codex"] + expected
                self.assertEqual(private[private.index("--test"):], expected)
                self.assertIn("--doc", docs.call_args.args[0])

    def test_new_target_with_a_private_name_stays_in_the_shared_group(self):
        targets = self.targets | {"aw-core/test/codex"}
        with patch.object(gate, "running") as start, patch.object(gate, "run"):
            start.return_value.__enter__.return_value.returncode = 0
            gate.workspace_tests(targets, "pi,qoder_sdk")
        common, private = [call.args[0] for call in start.call_args_list]
        self.assertIn("codex", common)
        self.assertNotIn("codex", private)

    def test_failure_or_timeout_in_either_group_closes_both(self):
        for failure in (0, 1):
            for error in (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                active = []
                processes = [Mock(returncode=0), Mock(returncode=0)]
                if error is subprocess.TimeoutExpired:
                    processes[failure].wait.side_effect = error("cargo", 1)
                else:
                    processes[failure].returncode = 7

                @contextmanager
                def start(command, cwd):
                    child = processes[len(active)]
                    active.append(child)
                    try:
                        yield child
                    finally:
                        active.remove(child)

                with self.subTest(group=failure, error=error), patch.object(gate, "running", start):
                    with self.assertRaises(error):
                        gate.workspace_tests(self.targets, "all")
                    self.assertFalse(active)
                    self.assertTrue(processes[failure].wait.called)
