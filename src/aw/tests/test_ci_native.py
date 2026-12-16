"""Native inventory and nightly results fail closed without downloading frameworks."""

import ast
import copy
from contextlib import chdir
import hashlib
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
import unittest
from unittest.mock import patch

from test_ci_checks import AW, GateFixture
from check_native import load, plan
from native_acceptance import Commands, verify_bundle, verify_case
from native_reports import validate_case
from native_summary import summarize
import native_acceptance
import test_codex_native


class NativeTests(GateFixture):
    def setUp(self) -> None:
        super().setUp()
        self.manifest = load(AW)

    def test_hermes_source_install_copies_under_hardlink_environment(self) -> None:
        row = self.manifest["agents"]["hermes-0.23.1"]
        evidence = self.root / "evidence"
        work = self.root / "work"
        evidence.mkdir()
        work.mkdir()
        commands = Commands(evidence, {})
        observed = []

        def command(argv, _cwd, timeout=600, **_kwargs):
            observed.append(argv)
            return row["source"]["revision"] if argv[:3] == ["git", "rev-parse", "HEAD"] else "{}"

        with patch.dict(os.environ, {"UV_LINK_MODE": "hardlink"}), patch.object(
            commands, "run", side_effect=command
        ):
            native_acceptance.setup(row, work, commands)
        installs = [argv for argv in observed if argv[:2] == ["uv", "pip"]]
        self.assertEqual(len(installs), 2)
        for argv in installs:
            self.assertEqual(argv[argv.index("--link-mode") + 1], "copy")

    def test_setup_reports_survive_relative_and_absolute_output_paths(self) -> None:
        run = Commands.run
        row = self.manifest["agents"]["qoder"]

        def command(commands, argv, cwd, timeout=600, **kwargs):
            if len(argv) > 1 and argv[1] == str(AW / "scripts/native_qoder.py"):
                # Replace the download with a real child writing the same report
                # from setup's working directory, without credentials or network.
                report = argv[argv.index("--report") + 1]
                return run(
                    commands,
                    [
                        sys.executable,
                        "-c",
                        "from pathlib import Path; import sys; "
                        "Path(sys.argv[1]).write_text('{}')",
                        report,
                    ],
                    cwd,
                    5,
                )
            return "{}"

        for mode in ("relative", "absolute"):
            output = self.root / mode / "evidence with spaces"
            argument = str(output.relative_to(self.root) if mode == "relative" else output)
            argv = [
                "native_acceptance.py",
                "--agent",
                "qoder",
                "--candidate-sha",
                "a" * 40,
                "--bin",
                "candidate-binaries",
                "--output",
                argument,
            ]
            with self.subTest(mode=mode), chdir(self.root), patch.object(
                sys, "argv", argv
            ), patch.dict(
                os.environ, {"QODER_PERSONAL_ACCESS_TOKEN": "test-private-token"}
            ), patch.object(
                native_acceptance, "plan"
            ), patch.object(
                native_acceptance, "load", return_value=self.manifest
            ), patch.object(
                native_acceptance, "verify_bundle"
            ), patch.object(
                native_acceptance.platform, "python_version", return_value=row["python"]
            ), patch.object(
                Commands, "run", autospec=True, side_effect=command
            ), patch.object(
                native_acceptance, "verify_case"
            ):
                native_acceptance.main()
                self.assertEqual(json.loads((output / "qoder-version.json").read_text()), {})
                self.assertEqual(
                    json.loads((output / "result.json").read_text())["status"], "passed"
                )

    def test_native_secret_gate_rejects_unmerged_candidates_and_workflow_refs(self) -> None:
        workflow = (AW.parents[1] / ".github/workflows/aw-integration.yml").read_text()
        step = workflow.split(
            "      - name: Require a trusted candidate before executing repository code\n", 1
        )[1].split("      - name: Validate native coverage", 1)[0]
        script = textwrap.dedent(step.split("        run: |\n", 1)[1])

        def git(*args):
            return subprocess.check_output(
                ["git", *args], cwd=self.root, text=True, stderr=subprocess.PIPE, timeout=10
            ).strip()

        def commit(path, value):
            (self.root / path).write_text(value)
            git("add", ".")
            git("commit", "-qm", "fixture")
            return git("rev-parse", "HEAD")

        git("init", "-q", "--initial-branch=main")
        git("config", "user.name", "AW fixture")
        git("config", "user.email", "fixture@example.invalid")
        base = commit("README.md", "base")
        head = commit("README.md", "trusted main")
        git("update-ref", "refs/remotes/origin/main", head)
        git("checkout", "-qb", "feature", base)
        feature = commit("candidate.py", "raise RuntimeError('untrusted')")
        git("checkout", "-qb", "release/unmerged", head)
        release = commit("candidate.py", "raise RuntimeError('unmerged release')")
        general = "anolisa-k8s-general-ci-x64"
        tag = "refs/tags/aw/v1.0.0"
        for candidate, ref, event, runner in (
            (base, "refs/heads/main", "workflow_dispatch", general),
            (head, "refs/heads/main", "schedule", general),
            (feature, "refs/heads/main", "workflow_dispatch", None),
            (release, "refs/heads/main", "workflow_dispatch", None),
            (head, "refs/heads/feature", "workflow_dispatch", None),
            (head, "refs/tags/release", "push", None),
            (head, tag, "push", "anolisa-k8s-amd-release"),
            (head, tag, "workflow_dispatch", None),
            (base, tag, "push", None),
            (feature, tag, "push", None),
        ):
            with self.subTest(candidate=candidate, ref=ref, event=event):
                git("checkout", "--detach", candidate)
                output = self.root / "output"
                output.write_text("")
                result = subprocess.run(
                    ["bash", "-euo", "pipefail", "-c", script],
                    cwd=self.root,
                    env={**os.environ, "CANDIDATE_SHA": candidate, "WORKFLOW_REF": ref,
                         "REPOSITORY": "agentic-os-org/ANOLISA", "GITHUB_OUTPUT": str(output),
                         "CREDENTIAL_FREE": "false",
                         "WORKFLOW_SHA": feature if candidate == feature else head, "EVENT_NAME": event},
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode == 0, runner is not None, result.stderr)
                self.assertEqual(output.read_text(), f"package_runner={runner}\n" if runner else "")
        self.assertIn("package_runner: ${{ steps.trusted.outputs.package_runner }}", workflow)
        self.assertIn("runs-on: ${{ needs.plan.outputs.package_runner }}", workflow)
        self.assertIn(
            "uses: Swatinem/rust-cache@v2\n"
            "        if: needs.plan.outputs.package_runner != 'anolisa-k8s-amd-release'",
            workflow,
        )
        result_job = workflow.split("  result:\n", 1)[1]
        self.assertLess(
            result_job.index("Require a trusted integration plan"),
            result_job.index("uses: actions/checkout@v4"),
        )
        self.assertIn("if: always() && needs.plan.result == 'success' && !inputs.packages_only", result_job)
        script = result_job.split("        run: ", 1)[1].splitlines()[0]
        for outcome in ("success", "failure", "cancelled", "skipped"):
            result = subprocess.run(
                ["bash", "-euc", script], env={**os.environ, "PLAN_RESULT": outcome}, timeout=5
            )
            self.assertEqual(result.returncode == 0, outcome == "success")

    def test_native_workers_can_use_uploaded_binaries_after_a_package_test_failure(self) -> None:
        workflow = (AW.parents[1] / ".github/workflows/aw-integration.yml").read_text()
        jobs = workflow.split("\njobs:\n", 1)[1]
        packages = jobs.split("  packages:\n", 1)[1].split("\n  native:\n", 1)[0]
        self.assertIn("native_artifact: ${{ steps.upload-native.outputs.artifact-id }}", packages)
        self.assertLess(packages.index("id: upload-native"), packages.index("Verify installed packages"))
        for name in ("native", "resident-image"):
            job = jobs.split(f"\n  {name}:\n", 1)[1].split("    name:", 1)[0]
            self.assertIn("needs: [plan, packages]", job)
            self.assertIn("!cancelled() && !inputs.packages_only && needs.plan.result == 'success' && "
                          "needs.packages.outputs.native_artifact != ''", job)
        self.assertIn("PACKAGE_RESULT: ${{ needs.packages.result }}", jobs)

    def test_handoffs_use_the_artifact_returned_by_each_producer(self) -> None:
        workflow = (AW.parents[1] / ".github/workflows/aw-integration.yml").read_text()
        jobs = workflow.split("\njobs:\n", 1)[1]
        for name, producer in (
            ("native", "packages.outputs.native_artifact"),
            ("resident-image", "packages.outputs.native_artifact"),
            ("resident-container", "resident-image.outputs.image_artifact"),
        ):
            job = jobs.split(f"\n  {name}:\n", 1)[1].split("\n\n  ", 1)[0]
            self.assertIn("!inputs.packages_only", job)
            self.assertIn("needs." + producer + " != ''", job)
            self.assertIn("artifact-ids: ${{ needs." + producer + " }}", job)
            self.assertIn("merge-multiple: true", job)
        self.assertIn("value: ${{ jobs.packages.outputs.archive_id }}", workflow)
        self.assertIn("archive_id: ${{ steps.upload-archives.outputs.artifact-id }}", jobs)
        self.assertLess(jobs.index("Verify installed packages"), jobs.index("id: upload-archives"))

    def test_explicit_integration_runs_queue_by_candidate(self) -> None:
        workflow = (AW.parents[1] / ".github/workflows/aw-integration.yml").read_text()
        concurrency = workflow.split("\nconcurrency:\n", 1)[1].split("\njobs:", 1)[0]
        self.assertIn(
            "group: aw-integration-${{ github.event_name == 'schedule' && github.ref || inputs.candidate_sha }}"
            "${{ inputs.packages_only && '-packages' || '' }}",
            concurrency,
        )
        self.assertIn("queue: ${{ github.event_name == 'schedule' && 'single' || 'max' }}", concurrency)
        self.assertIn("cancel-in-progress: false", concurrency)

    def test_reruns_preserve_successful_siblings_and_replace_owned_evidence(self) -> None:
        workflow = (AW.parents[1] / ".github/workflows/aw-integration.yml").read_text()
        for step in workflow.split("uses: actions/upload-artifact@v4")[1:]:
            step = step.split("\n      - ", 1)[0]
            name = next(line for line in step.splitlines() if line.startswith("          name:"))
            if "github.run_attempt" not in name:
                self.assertIn("overwrite: ${{ github.run_attempt > 1 }}", step, name)
        for label, matrix_key in (("native", "agent"), ("resident", "shard")):
            self.assertIn(f"name: aw-{label}-evidence-" + "${{ matrix." + matrix_key + " }}", workflow)
            self.assertIn(f"pattern: aw-{label}-evidence-*-" + "${{ needs.plan.outputs.sha }}", workflow)

    def test_native_plan_offers_long_jobs_first_without_dropping_cases(self) -> None:
        sha = "f" * 40
        with patch("check_native.git", return_value=sha):
            jobs = plan(AW, sha)["include"]
        self.assertCountEqual([job["agent"] for job in jobs], self.manifest["agents"])
        minutes = [job["minutes"] for job in jobs]
        self.assertEqual(minutes, sorted(minutes, reverse=True))

    def test_new_agent_requires_native_accounting(self) -> None:
        (self.root / "tests").mkdir()
        matrix = json.loads((AW / "tests/regression-matrix.json").read_text())
        matrix["agents"]["new-agent"] = {}
        (self.root / "tests/regression-matrix.json").write_text(json.dumps(matrix))
        (self.root / "tests/native-matrix.json").write_text(json.dumps(self.manifest))
        with self.assertRaisesRegex(ValueError, "every registered Agent"):
            load(self.root)

    def test_missing_entrypoint_and_empty_suites_fail(self) -> None:
        from unittest.mock import patch

        for mode in ("missing", "empty", "manual", "unpinned", "deadline", "excessive-timeout"):
            manifest = copy.deepcopy(self.manifest)
            row = manifest["agents"]["agentscope"]
            if mode == "missing":
                row["cases"][0]["argv"][1] = "tests/not-present.py"
            elif mode == "empty":
                row["cases"] = []
            elif mode == "manual":
                row.update(mode="manual", reason="skip", guide="README.md")
            elif mode == "unpinned":
                row["requirements"] = ["agentscope>=2"]
            else:
                row["cases"][0]["timeout_seconds"] = 2401 if mode == "excessive-timeout" else 0
            original = Path.read_text

            def read(path: Path, *args: object, **kwargs: object) -> str:
                if path == AW / "tests/native-matrix.json":
                    return json.dumps(manifest)
                return original(path, *args, **kwargs)

            with self.subTest(mode=mode), patch.object(Path, "read_text", read):
                with self.assertRaises(ValueError):
                    load(AW)

    def test_pi_release_baselines_remain_scheduled(self) -> None:
        original = Path.read_text
        for mode in ("fixture", "case"):
            manifest = copy.deepcopy(self.manifest)
            row = manifest["agents"]["pi"]
            if mode == "fixture":
                del row["npm_fixtures"]["legacy"]
            else:
                row["cases"] = [
                    case for case in row["cases"] if case["name"] != "strict-output-latest"
                ]

            def read(path: Path, *args: object, **kwargs: object) -> str:
                if path == AW / "tests/native-matrix.json":
                    return json.dumps(manifest)
                return original(path, *args, **kwargs)

            with self.subTest(mode=mode), patch.object(Path, "read_text", read):
                with self.assertRaisesRegex(ValueError, "pi: retain"):
                    load(AW)

    def test_qoder_reload_pin_entrypoint_and_cases_are_required(self) -> None:
        original = Path.read_text
        for mode in ("pin", "version", "suite", "entrypoint", "case"):
            manifest = copy.deepcopy(self.manifest)
            row = manifest["agents"]["qoder"]
            case = next(item for item in row["cases"] if item["name"] == "runtime-reload")
            if mode == "pin":
                del row["qoder_reload_cli"]
            elif mode == "version":
                row["qoder_reload_cli"] = copy.deepcopy(row["qoder_cli"])
            elif mode == "suite":
                row["cases"].remove(case)
            elif mode == "entrypoint":
                case["argv"][1] = "tests/test_claude_sdk_native.py"
            else:
                case["results"][0]["cases"]["names"].remove("add-hook")

            def read(path, *args, **kwargs):
                if path == AW / "tests/native-matrix.json":
                    return json.dumps(manifest)
                return original(path, *args, **kwargs)

            with self.subTest(mode=mode), patch.object(Path, "read_text", read):
                with self.assertRaises(ValueError):
                    load(AW)

    def test_qoder_reload_rejects_missing_credential_before_launch(self) -> None:
        import importlib.util

        source = AW / "crates/aw-cli/tests/fixtures/qoder/reload.py"
        spec = importlib.util.spec_from_file_location("aw_qoder_reload", source)
        fixture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fixture)
        with patch.dict(os.environ, {}, clear=True), patch.object(fixture, "install") as install:
            with self.assertRaisesRegex(RuntimeError, "QODER_PERSONAL_ACCESS_TOKEN"):
                fixture.exercise(self.root, self.root)
            install.assert_not_called()

    def reports(self) -> None:
        for agent, row in self.manifest["agents"].items():
            directory = self.root / agent
            directory.mkdir(exist_ok=True)
            for case in row["cases"]:
                self.case_evidence(directory, case)
            (directory / "result.json").write_text(
                json.dumps(
                    {
                        "agent": agent,
                        "candidate_sha": "a" * 40,
                        "status": "passed",
                        "cases": [
                            {
                                "name": case["name"],
                                "status": "passed",
                                "log": case["name"] + ".log",
                            }
                            for case in row["cases"]
                        ],
                    }
                )
            )

    def case_evidence(self, directory: Path, case: dict) -> None:
        """Build passing artifacts so mutations exercise the real aggregation boundary."""
        log = ""
        if case["report"] == "unittest":
            log = f"Ran {case['tests']} tests in 0.1s\n\nOK\n"
        elif case["report"] == "tap":
            log = f"# tests {case['tests']}\n# pass {case['tests']}\n"
            log += "# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n"
        for result in case.get("results", []):
            document = {}
            for field, value in result.get("values", {}).items():
                parent = document
                parts = field.split("/")
                for part in parts[:-1]:
                    parent = parent.setdefault(part, {})
                parent[parts[-1]] = value
            if "cases" in result:
                spec = result["cases"]
                rows = [{spec["key"]: name, **spec.get("values", {})} for name in spec["names"]]
                if spec["at"]:
                    document[spec["at"]] = rows
                else:
                    document = rows
            path = directory / result["file"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(document))
        (directory / (case["name"] + ".log")).write_text(log)

    def custom_cases(self) -> list[tuple[str, dict]]:
        return [
            (agent, case)
            for agent, row in self.manifest["agents"].items()
            for case in row.get("cases", [])
            if case["report"] == "json"
        ]

    def test_codex_cli_reports_match_both_pinned_contracts(self) -> None:
        cases = {case["name"]: case for case in self.manifest["agents"]["codex"]["cases"]}
        for name in ("native-cli", "native-cli-0163"):
            contract = cases[name]
            version_index = contract["argv"].index("--expected-version")
            version = contract["argv"][version_index + 1]
            output = (self.root / contract["results"][0]["file"]).parent
            argv = ["test_codex_native.py", "--aw", "aw", "--codex", "codex",
                    "--expected-version", version, "--output", str(output)]
            with self.subTest(version=version), patch.object(sys, "argv", argv), patch.object(
                test_codex_native.subprocess, "check_output", return_value=f"codex-cli {version}"
            ), patch.object(
                test_codex_native, "case",
                side_effect=lambda _args, name: {"case": name, "passed": True, "cleaned": True},
            ), patch.object(test_codex_native, "print", create=True):
                test_codex_native.main()
                verify_case(contract, "", self.root)

    def test_every_native_case_requires_a_report_contract(self) -> None:
        for agent, row in self.manifest["agents"].items():
            for original in row.get("cases", []):
                for field in ("report", "tests" if original["report"] != "json" else "results"):
                    case = copy.deepcopy(original)
                    del case[field]
                    with self.subTest(agent=agent, case=case["name"], field=field):
                        with self.assertRaises(ValueError):
                            validate_case(case)
        case = copy.deepcopy(self.manifest["agents"]["pi"]["cases"][0])
        for names in ([], ["allow", "allow"]):
            case["results"][0]["cases"]["names"] = names
            with self.assertRaises(ValueError):
                validate_case(case)
        for result in (None, {"file": ["report.json"]}):
            case = copy.deepcopy(self.manifest["agents"]["pi"]["cases"][0])
            case["results"] = [result]
            with self.subTest(result=result), self.assertRaisesRegex(ValueError, "file"):
                validate_case(case)

    def test_custom_suites_reject_missing_empty_or_malformed_results(self) -> None:
        for agent, case in self.custom_cases():
            for result in case["results"]:
                for data in (None, "[]", "{}", "null", "not json"):
                    self.case_evidence(self.root, case)
                    path = self.root / result["file"]
                    if data is None:
                        path.unlink()
                    else:
                        path.write_text(data)
                    with self.subTest(
                        agent=agent, case=case["name"], file=result["file"], data=data
                    ):
                        with self.assertRaises(ValueError):
                            verify_case(case, "", self.root)

    def test_custom_suites_reject_reduced_renamed_duplicate_or_failed_cases(self) -> None:
        for agent, case in self.custom_cases():
            for result in case["results"]:
                self.case_evidence(self.root, case)
                verify_case(case, "", self.root)
                path = self.root / result["file"]
                valid = json.loads(path.read_text())
                if "cases" in result:
                    spec = result["cases"]
                    for mode in ("reduced", "renamed", "duplicate", "failed"):
                        data = copy.deepcopy(valid)
                        rows = data[spec["at"]] if spec["at"] else data
                        if mode == "reduced":
                            rows.pop()
                        elif mode == "renamed":
                            rows[0][spec["key"]] = "unexpected-case"
                        elif mode == "duplicate":
                            # Single-case reports need an extra row to form a duplicate.
                            rows[:] = [rows[0]] * max(2, len(rows))
                        elif spec.get("values"):
                            rows[0][next(iter(spec["values"]))] = False
                        else:
                            continue
                        path.write_text(json.dumps(data))
                        with self.subTest(agent=agent, case=case["name"], mode=mode):
                            with self.assertRaises(ValueError):
                                verify_case(case, "", self.root)
                else:
                    for field, value in result["values"].items():
                        if "/" in field or type(value) is not int:
                            continue
                        data = copy.deepcopy(valid)
                        data[field] = value - 1
                        path.write_text(json.dumps(data))
                        with self.subTest(agent=agent, case=case["name"], field=field):
                            with self.assertRaises(ValueError):
                                verify_case(case, "", self.root)

    def test_zero_exit_noops_do_not_certify_custom_suites(self) -> None:
        for agent, case in self.custom_cases():
            directory = self.root / (agent + "-" + case["name"])
            directory.mkdir()
            output = Commands(directory, dict(os.environ)).run(
                [sys.executable, "-c", "pass"], directory, 10
            )
            with self.subTest(agent=agent, case=case["name"]):
                with self.assertRaises(ValueError):
                    verify_case(case, output, directory)

    def test_real_pi_fixture_with_empty_cases_fails_acceptance(self) -> None:
        fixture = AW / "crates/aw-cli/tests/fixtures/pi"
        source = (fixture / "public-smoke.py").read_text()
        assignment = next(
            node
            for node in ast.parse(source).body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "cases" for target in node.targets
            )
        )
        lines = source.splitlines(keepends=True)
        lines[assignment.lineno - 1 : assignment.end_lineno] = ["cases = {}\n"]
        script = self.root / "public-smoke.py"
        script.write_text("".join(lines))
        (self.root / "application.mjs").write_text((fixture / "application.mjs").read_text())
        output = subprocess.check_output(
            [
                sys.executable,
                "-B",
                str(script),
                "--aw",
                sys.executable,
                "--root",
                str(self.root / "npm"),
            ],
            text=True,
            timeout=10,
        )
        self.assertEqual(json.loads(output), [])
        case = self.manifest["agents"]["pi"]["cases"][0]
        with self.assertRaisesRegex(ValueError, "case names/count"):
            verify_case(case, output, self.root)

    def test_summary_rechecks_results_instead_of_trusting_passed_status(self) -> None:
        outcomes = {name: "success" for name in ("plan", "packages", "ws-ckpt-btrfs", "native")}
        for agent, case in self.custom_cases():
            self.reports()
            path = self.root / agent / case["results"][0]["file"]
            path.write_text("[]")
            with self.subTest(agent=agent, case=case["name"]):
                self.assertFalse(summarize(self.manifest, self.root, "a" * 40, outcomes)[1])
        self.reports()
        for agent, case in self.custom_cases():
            for result in case["results"]:
                (self.root / agent / result["file"]).unlink()
        self.assertFalse(summarize(self.manifest, self.root, "a" * 40, outcomes)[1])
        self.reports()
        (self.root / "openclaw/hooks.log").write_text("")
        self.assertFalse(summarize(self.manifest, self.root, "a" * 40, outcomes)[1])

    def test_missing_stale_skipped_or_failed_evidence_rejects_nightly(self) -> None:
        outcomes = {name: "success" for name in ("plan", "packages", "ws-ckpt-btrfs", "native")}
        self.reports()
        text, passed = summarize(self.manifest, self.root, "a" * 40, outcomes)
        self.assertTrue(passed)
        self.assertNotIn("MANUAL — not tested", text)
        self.assertIn("| qoder | PASS |", text)
        for mode in ("missing", "stale", "empty", "failed-case", "failed-job", "skipped-job"):
            self.reports()
            jobs = dict(outcomes)
            path = self.root / "agentscope/result.json"
            report = json.loads(path.read_text())
            if mode == "missing":
                path.unlink()
            elif mode == "stale":
                report["candidate_sha"] = "b" * 40
            elif mode == "empty":
                report["cases"] = []
            elif mode == "failed-case":
                report["cases"][0]["status"] = "failed"
            else:
                jobs["packages"] = "failure" if mode == "failed-job" else "skipped"
            if mode != "missing":
                path.write_text(json.dumps(report))
            with self.subTest(mode=mode):
                summary, passed = summarize(self.manifest, self.root, "a" * 40, jobs)
                self.assertFalse(passed)
                if mode == "failed-case":
                    self.assertIn(f"FAIL / case `{report['cases'][0]['name']}`", summary)
                if mode == "missing":
                    self.assertIn("FAIL / missing report", summary)
                if mode == "stale":
                    self.assertIn("FAIL / candidate SHA mismatch", summary)

    def test_runner_reaps_adopted_zombies_before_the_suite_exits(self) -> None:
        code = (
            "import os, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "spawn = 'import os; pid = os.fork(); print(pid) if pid else os._exit(0)'\n"
            "pid = int(subprocess.check_output([sys.executable, '-c', spawn]))\n"
            "print(pid, flush=True)\n"
            "while Path(f'/proc/{pid}').exists(): time.sleep(0.01)\n"
        )
        log = Commands(self.root, dict(os.environ)).run([sys.executable, "-c", code], self.root, 5)
        cleanup = json.loads((self.root / "cleanup-01.json").read_text())
        self.assertEqual(cleanup["descendants"], [int(log)])

    def test_timeout_allows_fixture_to_reap_its_separate_process_group(self) -> None:
        child_pid = self.root / "child.pid"
        code = (
            "import os,signal,subprocess,sys,time\n"
            "from pathlib import Path\n"
            "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'],start_new_session=True)\n"
            f"Path({str(child_pid)!r}).write_text(str(child.pid))\n"
            "try: time.sleep(60)\n"
            "finally:\n"
            " os.killpg(child.pid,signal.SIGKILL)\n"
            " child.wait()\n"
        )
        with self.assertRaises(subprocess.TimeoutExpired):
            Commands(self.root, dict(os.environ)).run([sys.executable, "-c", code], self.root, 1)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(child_pid.read_text()), 0)

    def test_ledger_failures_bound_wait_and_reap_descendants(self) -> None:
        for stage in ("open", "write", "flush", "timeout", "interrupt", "no-children"):
            directory = self.root / stage
            directory.mkdir()
            with self.subTest(stage=stage):
                result = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        str(AW / "tests/fixtures/native_ledger.py"),
                        str(directory),
                        stage,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertTrue(json.loads(result.stdout.splitlines()[-1])["descendant_reaped"])

    def test_runner_rejects_existing_children_without_signalling_them(self) -> None:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            with self.assertRaisesRegex(RuntimeError, "already has an owned child"):
                Commands(self.root, dict(os.environ)).run(["/bin/true"], self.root)
            self.assertIsNone(child.poll())
        finally:
            child.terminate()
            child.wait(timeout=5)

    def test_empty_reduced_and_skipped_native_suites_fail(self) -> None:
        case = {"name": "unit", "tests": 2, "report": "unittest"}
        verify_case(case, "Ran 2 tests in 0.1s\n\nOK\n")
        for output in (
            "Ran 0 tests in 0s\nOK\n",
            "Ran 1 test in 0s\nOK\n",
            "Ran 2 tests in 0s\nOK (skipped=1)\n",
            "",
        ):
            with self.subTest(output=output), self.assertRaises(ValueError):
                verify_case(case, output)
        case["report"] = "tap"
        output = "# tests 2\n# pass 2\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n"
        verify_case(case, output)
        with self.assertRaises(ValueError):
            verify_case(case, output.replace("# skipped 0", "# skipped 1"))

    def test_binary_bundle_must_match_source_and_checksums(self) -> None:
        (self.root / "source-sha.txt").write_text("a" * 40)
        names = (
            "aw",
            "aw-provider-tokenless",
            "aw-provider-sec-core",
            "tokenless",
            "policy",
            "agent-sec-cli",
            "agent-sec-daemon",
        )
        for name in names:
            file = self.root / name
            file.write_bytes(b"fixture")
            file.chmod(0o700)
        digest = hashlib.sha256(b"fixture").hexdigest()
        sums = self.root / "SHA256SUMS"
        sums.write_text("".join(f"{digest}  {name}\n" for name in names))
        verify_bundle(self.root, "a" * 40)
        with self.assertRaisesRegex(ValueError, "different commit"):
            verify_bundle(self.root, "b" * 40)
        (self.root / "aw").write_bytes(b"wrong")
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            verify_bundle(self.root, "a" * 40)


if __name__ == "__main__":
    unittest.main()
