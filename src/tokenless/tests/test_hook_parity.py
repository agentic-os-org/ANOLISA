#!/usr/bin/env python3
"""Golden parity for the Common Hook Protocol v2 transport.

Replays the tests/contract corpus through the current hooks against the
real `tokenless` debug binary and compares every envelope with the Protocol
v2 goldens. The baseline includes Marker-command recovery policy for Common
Hooks and JSON/Build Log PostTool dispatch.

Requires target/debug/tokenless — run `cargo build -p tokenless-cli` first
(the Makefile target does).
"""

import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "contract"))

import corpus


@unittest.skipUnless(
    os.path.exists(corpus.DEBUG_TOKENLESS_BIN),
    "tokenless debug binary not built",
)
class HookParity(unittest.TestCase):
    maxDiff = None

    def run_matrix(self, kind, hook, agents):
        for name in corpus.fixture_names(kind):
            with open(corpus.fixture_path(kind, name)) as f:
                stdin_text = f.read()
            for agent, env in corpus.agents_for(kind, name, agents).items():
                with self.subTest(fixture=f"{kind}/{name}", agent=agent):
                    proc = corpus.run_hook(hook, stdin_text, env)
                    self.assertEqual(
                        proc.returncode, 0, f"hook failed: {proc.stderr}"
                    )
                    actual = json.loads(proc.stdout)
                    with open(corpus.golden_path(kind, name, agent)) as f:
                        expected = json.load(f)["envelope"]
                    self.assertEqual(actual, expected)

    def test_response_hook_matches_the_goldens(self):
        self.run_matrix("post_tool", corpus.RESPONSE_HOOK, corpus.RESPONSE_AGENTS)

    def test_schema_hook_matches_the_goldens(self):
        self.run_matrix("before_model", corpus.SCHEMA_HOOK, corpus.SCHEMA_AGENTS)

    def test_qoder_payloads_outside_stdout_remain_untouched(self):
        # Short or empty stdout must not make Bash metadata or stderr the
        # compression target, regardless of their size.
        for name in ("bash_array_truncation", "build_log_cargo_failure"):
            with self.subTest(fixture=name):
                source = Path(corpus.fixture_path("post_tool", name)).read_text()
                proc = corpus.run_hook(
                    corpus.RESPONSE_HOOK, source, corpus.RESPONSE_AGENTS["qoder-cli"]
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(json.loads(proc.stdout), {})

    def test_qoder_non_string_stdout_preserves_shell_envelope(self):
        long_stderr = json.dumps(
            [{"id": i, "message": "build warning"} for i in range(60)], indent=4
        )
        metadata = [{"id": i, "value": "structured information"} for i in range(300)]
        for stdout in (
            {}, {"stdout": None}, {"stdout": {"nested": "value"}},
            {"stdout": ["value"]}, {"stdout": 0},
        ):
            for stderr in ("warning", long_stderr):
                with self.subTest(stdout=stdout, stderr_length=len(stderr)):
                    payload = {
                        "tool_name": "Bash",
                        "tool_input": {"command": "ls"},
                        "tool_response": {
                            **stdout, "stderr": stderr, "exit_code": 0, "metadata": metadata,
                        },
                    }
                    proc = corpus.run_hook(
                        corpus.RESPONSE_HOOK, json.dumps(payload),
                        corpus.RESPONSE_AGENTS["qoder-cli"],
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(json.loads(proc.stdout), {})

    def test_domain_compressors_receive_native_shell_content(self) -> None:
        cases = {
            "toon": json.dumps({"items": [{"id": i, "name": "repeated record"} for i in range(60)]}, indent=4),
            "build_log_reduction": "".join(
                f"tests/test_module_{i:03}.py ........................................ [ 75%]\n"
                for i in range(12)
            ) + "===================== 480 passed in 2.00s =====================\n",
            "tabular_compaction": "id,name,description\n" + "".join(
                f'{i},record-{i},"description without embedded delimiters number {i}"\n'
                for i in range(40)
            ),
            "search_path_sharing": "".join(
                f"/workspace/long_project_name/data/records/partition-{i}/record.json\n"
                for i in range(60)
            ),
            "html_extraction": '<!DOCTYPE html><html><head><title>Report</title></head><body><nav>'
            + '<a href="/menu">menu</a>' * 100
            + '</nav><main><h1>Results</h1><p>' + 'Relevant report content. ' * 20
            + '</p></main></body></html>',
            "diff_reduction": "diff --git a/f b/f\nindex 123..456 100644\n--- a/f\n+++ b/f\n"
            + "@@ -1,12 +1,12 @@\n" + (" " + "unchanged context " * 20 + "\n") * 10
            + "-old\n+new\n tail\n",
            "vcs_status_reduction": (
                "On branch feat/vcs-status\n"
                "Your branch is ahead of 'origin/main' by 2 commits.\n"
                '  (use "git push" to publish your local commits)\n\n'
                "Changes not staged for commit:\n"
                '  (use "git add <file>..." to update what will be committed)\n'
                '  (use "git restore <file>..." to discard changes in working directory)\n'
                "\tmodified:   crates/tokenless-runtime/src/entry.rs\n"
                "\tmodified:   crates/tokenless-runtime/src/lib.rs\n"
                "\tmodified:   crates/tokenless-runtime/src/tests.rs\n\n"
                'no changes added to commit (use "git add" and/or "git commit -a")\n'
            ),
            "vcs_log_reduction": "\n".join(
                f"commit {i:040x}\n"
                "Author: Alice Developer <alice@example.com>\n"
                f"Date:   Tue Dec {1 + i} 14:51:40 2026 +0800\n\n"
                f"    feat(tokenless): commit summary number {i}\n"
                "    \n"
                "    Detailed commit message rationale describing invariants and verification.\n"
                "    Signed-off-by: Alice Developer <alice@example.com>\n\n"
                " crates/tokenless-compressors/src/vcs/log.rs | 40 +++++++++---\n"
                " 1 file changed, 30 insertions(+), 10 deletions(-)\n"
                for i in range(6)
            ),
        }
        agents = {**corpus.RESPONSE_AGENTS, "qwenwork": {"TOKENLESS_AGENT_ID": "qwenwork"},
                  "codex": {"TOKENLESS_AGENT_ID": "codex"}}
        with tempfile.TemporaryDirectory() as data:
            env = {**os.environ, "TOKENLESS_DATA_DIR": data, "TOKENLESS_COMPRESSION_ENABLED": "1",
                   "TOKENLESS_STATS_ENABLED": "0", "TOKENLESS_SLS_ENABLED": "0",
                   "TOKENLESS_DIFF_COMPRESSION_ENABLED": "", "TOKENLESS_VCS_STATUS_ENABLED": "",
                   "TOKENLESS_VCS_LOG_ENABLED": "",
                   "TOKENLESS_HTML_EXTRACTION_ENABLED": "1",
                   "TOKENLESS_SEARCH_PATH_SHARING_ENABLED": "1"}
            env.pop("TOKENLESS_STASH_DB", None)
            env.pop("TOKENLESS_STATS_DB", None)
            for operation, content in cases.items():
                request = {
                    "protocol_version": 2, "operation": "post_tool",
                    "attribution": {"agent_id": "coverage", "session_id": "coverage", "tool_use_id": operation},
                    "input": {"result_kind": "tool", "tool_name": "Bash", "content": content,
                              "status": "success", "content_origin": "command_output", "output_optimization": "none",
                              "capabilities": {"replace_output": True, "replace_with_text": True, "recovery": {"kind": "shell"}}},
                }
                proc = subprocess.run([corpus.DEBUG_TOKENLESS_BIN, "compress"], input=json.dumps(request),
                                      capture_output=True, text=True, env=env, check=True)
                expected = json.loads(proc.stdout)["result"]
                self.assertEqual(expected["applied_operations"], [operation])
                shell = {"stdout": content, "stderr": "", "exit_code": 0, "duration_ms": 123}
                for agent, agent_env in agents.items():
                    with self.subTest(operation=operation, agent=agent):
                        response = shell
                        if agent == "cosh-ng":
                            response = {"llmContent": json.dumps(shell), "returnDisplay": "display-only"}
                        elif agent == "opencode":
                            response = content
                        payload = {"tool_name": "Bash", "tool_response": response,
                                   "session_id": "coverage", "tool_use_id": operation}
                        actual = corpus.run_hook(corpus.RESPONSE_HOOK, json.dumps(payload), agent_env,
                                                 extra_env={"TOKENLESS_COMPRESSION_ENABLED": "1"})
                        self.assertEqual(actual.returncode, 0, actual.stderr)
                        envelope = json.loads(actual.stdout)
                        if agent in {"codex", "qwencode"}:
                            self.assertEqual(envelope, {})
                            continue
                        fields = envelope["hookSpecificOutput"]
                        self.assertNotIn("additionalContext", fields)
                        if agent == "cosh-ng":
                            self.assertIsInstance(fields["updatedToolResponse"], str)
                            replaced = json.loads(fields["updatedToolResponse"])
                        else:
                            replaced = fields["updatedToolOutput"]
                        if agent in {"opencode", "qwenwork"}:
                            self.assertEqual(replaced, expected["output"])
                        else:
                            self.assertEqual(replaced, {**shell, "stdout": expected["output"]})

    def _assert_lossless_build_log_envelope(
        self,
        fixture_relpath: str,
        command: str,
        session_id: str,
        expected_header: str,
    ) -> None:
        content = (Path(corpus.REPO_ROOT) / fixture_relpath).read_text()
        for agent, agent_env in {**corpus.RESPONSE_AGENTS, "codex": {"TOKENLESS_AGENT_ID": "codex"}}.items():
            for failed in (False, True):
                with self.subTest(agent=agent, failed=failed):
                    shell = {
                        "stdout": content,
                        # Qoder drops stderr on dict replacement, so only empty stderr replaces.
                        "stderr": "" if agent == "qoder-cli" else "diagnostic field stays exact\n",
                        "exit_code": int(failed),
                        "duration_ms": 123,
                    }
                    response = shell
                    if agent == "cosh-ng":
                        response = {"llmContent": json.dumps(shell), "returnDisplay": "display-only"}
                    elif agent == "opencode":
                        if failed:
                            continue  # This text-only wire shape carries no exit status.
                        response = content
                    payload = {"tool_name": "Bash", "tool_input": {"command": command},
                               "tool_response": response, "session_id": session_id, "tool_use_id": session_id}
                    actual = corpus.run_hook(corpus.RESPONSE_HOOK, json.dumps(payload), agent_env,
                        extra_env={"TOKENLESS_COMPRESSION_ENABLED": "1", "TOKENLESS_STASH_ENABLED": "0"})
                    self.assertEqual(actual.returncode, 0, actual.stderr)
                    envelope = json.loads(actual.stdout)
                    if agent in {"codex", "qwencode"}:
                        self.assertEqual(envelope, {})
                        continue
                    fields = envelope["hookSpecificOutput"]
                    self.assertNotIn("additionalContext", fields)
                    if agent == "cosh-ng":
                        replaced = json.loads(fields["updatedToolResponse"])
                    else:
                        replaced = fields["updatedToolOutput"]
                    if agent == "opencode":
                        compact = replaced
                    else:
                        compact = replaced["stdout"]
                        self.assertEqual(replaced, {**shell, "stdout": compact})
                    self.assertLess(len(compact), len(content))
                    self.assertIn(expected_header, compact)
                    self.assertNotIn("tokenless retrieve", compact)

    def test_node_tap_keeps_shell_metadata_and_uses_existing_replacement_slots(self):
        for name in ("node20-passing", "node24-mixed"):
            with self.subTest(fixture=name):
                self._assert_lossless_build_log_envelope(
                    f"crates/tokenless-compressors/tests/fixtures/build_logs/node_tap/{name}.txt",
                    "node --test --test-reporter=tap",
                    f"node-tap-{name}",
                    "Node TAP passing tests",
                )

    def test_maven_keeps_shell_metadata_and_uses_existing_replacement_slots(self):
        self._assert_lossless_build_log_envelope(
            "crates/tokenless-compressors/tests/fixtures/build_logs/maven/jsoup_batch.txt",
            "mvn --batch-mode clean package",
            "maven",
            "Maven templates",
        )

    def test_gradle_keeps_shell_metadata_and_uses_existing_replacement_slots(self):
        self._assert_lossless_build_log_envelope(
            "crates/tokenless-compressors/tests/fixtures/build_logs/gradle/resilience4j_incremental.txt",
            "./gradlew build",
            "gradle",
            "Gradle templates",
        )

    def test_ctest_keeps_shell_metadata_and_uses_existing_replacement_slots(self):
        self._assert_lossless_build_log_envelope(
            "crates/tokenless-compressors/tests/fixtures/build_logs/ctest/brotli_serial.txt",
            "ctest --output-on-failure",
            "ctest",
            "CTest templates",
        )

    def test_cmake_build_keeps_shell_metadata_and_uses_existing_replacement_slots(self):
        self._assert_lossless_build_log_envelope(
            "crates/tokenless-compressors/tests/fixtures/build_logs/cmake_build/brotli_ninja_cold.txt",
            "cmake --build /work/build-ninja",
            "cmake-build",
            "CMake/Ninja templates",
        )

    def test_cc_compile_keeps_shell_metadata_and_uses_existing_replacement_slots(self):
        self._assert_lossless_build_log_envelope(
            "crates/tokenless-compressors/tests/fixtures/build_logs/cc_compile/brotli_make_verbose.txt",
            "cmake --build /work/build-make -- VERBOSE=1",
            "cc-compile-cmake",
            "C/C++ compile templates",
        )
        self._assert_lossless_build_log_envelope(
            "crates/tokenless-compressors/tests/fixtures/build_logs/cc_compile/zstd_make_lib_v1_gcc.txt",
            "make -C /work/source/lib V=1 libzstd.a",
            "cc-compile-make",
            "C/C++ compile templates",
        )

    def test_opencode_failing_bash_json_object_compresses_as_toon(self) -> None:
        records = [
            {"id": i, "status": "failed", "message": "assertion failed"}
            for i in range(25)
        ]
        samples = [
            {"records": records},
            # Verify command text keys named like envelope fields do not fool OpenCode's text slot.
            {"stdout": "command data", "exit_code": 0, "records": records},
        ]
        for index, doc in enumerate(samples):
            raw_json = json.dumps(doc, indent=2)
            with self.subTest(case=index):
                payload = {
                    "tool_name": "bash",
                    "tool_input": {"command": "pytest --json-report"},
                    "tool_response": raw_json,
                    "exit_code": 1,
                    "is_error": True,
                    "session_id": f"opencode-err-json-{index}",
                    "tool_use_id": f"opencode-err-json-{index}",
                }
                actual = corpus.run_hook(
                    corpus.RESPONSE_HOOK,
                    json.dumps(payload),
                    corpus.RESPONSE_AGENTS["opencode"],
                    extra_env={
                        "TOKENLESS_COMPRESSION_ENABLED": "1",
                        "TOKENLESS_STASH_ENABLED": "0",
                    },
                )
                self.assertEqual(actual.returncode, 0, actual.stderr)
                envelope = json.loads(actual.stdout)
                fields = envelope["hookSpecificOutput"]
                replaced = fields["updatedToolOutput"]
                self.assertIsInstance(replaced, str)
                self.assertLess(len(replaced), len(raw_json))
                self.assertIn("assertion failed", replaced)
                self.assertNotIn("additionalContext", fields)

    def test_failing_compressible_build_log_compresses_without_additional_context(self) -> None:
        cargo_error = (
            "$ cargo build\n"
            + "".join(
                f"   Compiling package-{idx:03} v0.1.{idx} (/workspace/crates/pkg-{idx:03})\n"
                for idx in range(30)
            )
            + "error[E0308]: mismatched types\n"
            + "error: could not compile `pkg-029` (lib) due to 1 previous error\n"
        )
        for agent, agent_env in corpus.RESPONSE_AGENTS.items():
            with self.subTest(agent=agent):
                shell = {
                    "stdout": cargo_error,
                    "stderr": "" if agent == "qoder-cli" else "warning: build finished with errors\n",
                    "exit_code": 1,
                }
                if agent == "cosh-ng":
                    payload = {
                        "tool_name": "run_shell_command",
                        "tool_input": {"command": "cargo build"},
                        "tool_response": {"llmContent": json.dumps(shell), "returnDisplay": "cargo build failed"},
                    }
                elif agent == "opencode":
                    payload = {
                        "tool_name": "bash",
                        "tool_input": {"command": "cargo build"},
                        "tool_response": cargo_error,
                        "exit_code": 1,
                        "is_error": True,
                    }
                else:
                    payload = {
                        "tool_name": "Bash",
                        "tool_input": {"command": "cargo build"},
                        "tool_response": shell,
                        "is_error": True,
                    }
                payload["session_id"] = f"failing-build-log-{agent}"
                payload["tool_use_id"] = f"failing-build-log-{agent}"
                actual = corpus.run_hook(
                    corpus.RESPONSE_HOOK,
                    json.dumps(payload),
                    agent_env,
                    extra_env={
                        "TOKENLESS_COMPRESSION_ENABLED": "1",
                        "TOKENLESS_STASH_ENABLED": "0",
                    },
                )
                self.assertEqual(actual.returncode, 0, actual.stderr)
                envelope = json.loads(actual.stdout)
                if agent in {"codex", "qwencode"}:
                    self.assertEqual(envelope, {})
                    continue
                fields = envelope["hookSpecificOutput"]
                self.assertNotIn("additionalContext", fields)
                if agent == "cosh-ng":
                    replaced = json.loads(fields["updatedToolResponse"])
                    compact = replaced["stdout"]
                elif agent in ("opencode", "qwenwork"):
                    compact = fields["updatedToolOutput"]
                else:
                    compact = fields["updatedToolOutput"]["stdout"]
                self.assertLess(len(compact), len(cargo_error))
                self.assertIn("error[E0308]: mismatched types", compact)
                self.assertIn("could not compile", compact)


@unittest.skipUnless(os.path.exists(corpus.DEBUG_TOKENLESS_BIN), "tokenless debug binary not built")
class PathListHooks(unittest.TestCase):
    @staticmethod
    def paths():
        return "".join(
            f'/workspace/project with spaces/中文/long_directory/records/file "{i}".json\n'
            for i in range(60)
        )

    def run_response(self, content, agent="qwenwork", tool="Bash", command=None, extra_env=None):
        payload = {
            "session_id": "path-list-session",
            "tool_use_id": "path-list-call",
            "tool_name": tool,
            "tool_response": content,
        }
        if command is not None:
            payload["tool_input"] = {"command": command}
        agent_env = corpus.RESPONSE_AGENTS.get(agent, {"TOKENLESS_AGENT_ID": agent})
        proc = corpus.run_hook(
            corpus.RESPONSE_HOOK, json.dumps(payload), agent_env, extra_env=extra_env
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    @staticmethod
    def replacement(envelope):
        output = envelope["hookSpecificOutput"]
        return output.get("updatedToolOutput", output.get("updatedToolResponse"))

    def restore(self, view):
        header, encoded = view.split("\n", 1)
        self.assertEqual(
            header, "[Path list; all received paths retained; full path = base + each paths entry]"
        )
        data = json.loads(encoded)
        output = data["line_ending"].join(data["base"] + path for path in data["paths"])
        if data["trailing_newline"]:
            output += data["line_ending"]
        return output

    def test_content_routes_across_hosts_and_tool_names(self):
        source = self.paths()
        for agent in ("qwenwork", "qoder-cli", "claude-code", "opencode", "cosh-ng"):
            for tool in ("Bash", "mcp__files__list_paths"):
                with self.subTest(agent=agent, tool=tool):
                    output = self.run_response(source, agent=agent, tool=tool)
                    self.assertEqual(self.restore(self.replacement(output)), source)
                    self.assertNotIn("additionalContext", output["hookSpecificOutput"])

    def test_qwenwork_and_qoder_preserve_shell_envelopes_and_metadata(self):
        source = {
            "stdout": self.paths(),
            "stderr": "warning: keep this diagnostic\n",
            "exit_code": 0,
            "interrupted": False,
            "duration_ms": 123,
            "metadata": {"source": "native-find", "count": 60},
        }
        # Qoder drops stderr on dict replacement, so non-empty stderr passes through.
        self.assertEqual(self.run_response(source, agent="qoder-cli"), {})
        qoder_clean = {**source, "stderr": ""}
        output = self.replacement(self.run_response(qoder_clean, agent="qoder-cli"))
        self.assertIsInstance(output, dict)
        self.assertEqual(self.restore(output["stdout"]), qoder_clean["stdout"])
        self.assertEqual({**output, "stdout": qoder_clean["stdout"]}, qoder_clean)

        qwenwork_with_meta = self.replacement(self.run_response(source, agent="qwenwork"))
        self.assertIsInstance(qwenwork_with_meta, str)
        qwenwork_stdout, qwenwork_stderr = qwenwork_with_meta.split("\n[stderr]\n", 1)
        self.assertEqual(self.restore(qwenwork_stdout), source["stdout"])
        self.assertEqual(qwenwork_stderr, source["stderr"])

        qwencode_shell = {
            "kind": "completed",
            "stdout": self.paths(),
            "stderr": "",
            "exitCode": 0,
            "signal": None,
            "interrupted": False,
            "telemetryExecutionId": "exec-1",
            "noOutputExpected": False,
        }
        qwenwork_output = self.replacement(self.run_response(qwencode_shell, agent="qwenwork"))
        self.assertIsInstance(qwenwork_output, str)
        self.assertEqual(self.restore(qwenwork_output), qwencode_shell["stdout"])

        self.assertEqual(
            self.run_response({**qwencode_shell, "signal": "SIGTERM"}, agent="qwenwork"),
            {},
        )

    def test_files_disabled_domain_and_mixed_results_are_not_replaced(self):
        source = self.paths()
        self.assertEqual(self.run_response(source, tool="Read"), {})
        self.assertEqual(self.run_response(source, command="cat paths.txt"), {})
        self.assertEqual(self.run_response(source, command="head -60 paths.txt"), {})
        self.assertEqual(
            self.run_response(source, extra_env={"TOKENLESS_SEARCH_PATH_SHARING_ENABLED": "0"}), {}
        )
        for content in ("60\n", source + "---\n755 uploads/\n", source + "\0"):
            self.assertEqual(self.run_response(content), {})

    def test_applied_path_list_records_one_attributed_stats_row(self):
        with tempfile.TemporaryDirectory() as data:
            output = self.run_response(
                self.paths(), extra_env={"TOKENLESS_DATA_DIR": data, "TOKENLESS_STATS_ENABLED": "1"}
            )
            self.assertEqual(self.restore(self.replacement(output)), self.paths())
            with sqlite3.connect(Path(data) / "stats.db") as connection:
                rows = connection.execute(
                    "SELECT agent_id, session_id, tool_use_id, before_tokens, after_tokens FROM stats"
                ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][:3], ("qwenwork", "path-list-session", "path-list-call"))
            self.assertLess(rows[0][4], rows[0][3])

    def test_native_find_trajectory_paths_can_be_read_without_a_second_search(self):
        # PreTool counterfactuals require pinned RTK and live in test_rtk_integration.py.
        with tempfile.TemporaryDirectory(prefix="native-find-") as directory:
            root = Path(directory)
            for folder in ("query-sources", "records"):
                target = root / "app-data/local.ali-skill-workbench/data/project with spaces" / folder
                target.mkdir(parents=True)
                (target / "databoard-target.json").write_text('{"id":42}', encoding="utf-8")
            for index in range(60):
                target = root / "app-data/local.ali-skill-workbench/data/project with spaces/records"
                (target / f"document {index}.json").write_text(str(index), encoding="utf-8")
            quoted_root = shlex.quote(str(root))
            commands = (
                f'find {quoted_root} -name "databoard-*" 2>/dev/null; echo "---"; ls -la {quoted_root} | head',
                f'find {quoted_root} -path "*records*databoard-*" 2>/dev/null',
                f'find {quoted_root} -name "document*" 2>/dev/null',
            )
            for index, command in enumerate(commands):
                executed = subprocess.run(
                    ["/bin/sh", "-c", command], capture_output=True, text=True, timeout=10
                )
                self.assertEqual(executed.returncode, 0, executed.stderr)
                output = self.run_response(executed.stdout, command=command)
                if index < 2:
                    self.assertEqual(output, {})
                    paths = executed.stdout.split("---\n", 1)[0].splitlines()
                    self.assertEqual(len(paths), 2 if index == 0 else 1)
                    for path in paths:
                        self.assertEqual(Path(path).read_text(encoding="utf-8"), '{"id":42}')
                else:
                    restored = self.restore(self.replacement(output))
                    self.assertEqual(restored, executed.stdout)
                    self.assertEqual(len(restored.splitlines()), 60)
                    for path in restored.splitlines():
                        self.assertEqual(Path(path).read_text(), Path(path).stem.split()[-1])


    def test_mcp_40_block_record_reduction_wraps_notice_end_to_end(self):
        blocks = [{"type": "text", "text": f"entry {i}: payload_{i}"} for i in range(40)]
        for agent, expect_newline in (
            ("claude-code", False),
            ("qoder-cli", True),
            ("qwenwork", True),
        ):
            with self.subTest(agent=agent):
                envelope = self.run_response(blocks, agent=agent, tool="mcp__demo__list")
                self.assertEqual("suppressOutput" in envelope, agent == "claude-code")
                updated = self.replacement(envelope)
                self.assertIsInstance(updated, list)
                self.assertEqual(len(updated), 33)
                self.assertTrue(all(isinstance(item, dict) and item.get("type") == "text" for item in updated))
                notice = updated[-1]["text"]
                self.assertIn("8 of 40 records omitted.", notice)
                self.assertEqual(notice.startswith("\n"), expect_newline)


if __name__ == "__main__":
    unittest.main()
