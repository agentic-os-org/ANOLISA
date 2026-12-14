"""Exercise merge-group routing and the required component check."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPONENTS_WORKFLOW = ROOT / ".github/workflows/ci.yaml"
RUNNER_WORKFLOW = ROOT / ".github/workflows/agentsight-runner-test.yml"
GOVERNANCE_WORKFLOW = ROOT / ".github/workflows/repository-metadata.yml"


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )
    return result.stdout.strip()


def run_script(script: str, repo: Path, environment: dict[str, str]) -> str:
    result = subprocess.run(
        ["/bin/bash", "-c", script],
        cwd=repo,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.stdout


def extract_run(workflow: str, marker: str, next_marker: str) -> str:
    block = workflow.split(marker, 1)[1]
    return textwrap.dedent(
        block.split("        run: |\n", 1)[1].split(next_marker, 1)[0]
    )


class MergeQueueWorkflowTests(unittest.TestCase):
    def make_merge(self, root: Path, changed_path: str) -> tuple[str, str]:
        subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
        git(root, "config", "user.email", "ci@example.invalid")
        git(root, "config", "user.name", "CI Test")
        target = root / changed_path
        target.parent.mkdir(parents=True)
        target.write_text("base\n")
        git(root, "add", changed_path)
        git(root, "commit", "-qm", "base")
        base = git(root, "rev-parse", "HEAD")
        git(root, "checkout", "-qb", "feature")
        target.write_text("changed\n")
        git(root, "add", changed_path)
        git(root, "commit", "-qm", "change")
        git(root, "checkout", "-q", "main")
        git(root, "merge", "--no-ff", "--no-edit", "feature")
        head = git(root, "rev-parse", "HEAD")
        return base, head

    def make_merge_series(
        self,
        root: Path,
        first: str = "src/agentsight/core.txt",
        second: str = "docs/unrelated.txt",
    ) -> tuple[str, str]:
        base, _ = self.make_merge(root, first)
        git(root, "checkout", "-qb", "second")
        target = root / second
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("second change\n")
        git(root, "add", second)
        git(root, "commit", "-qm", "second change")
        git(root, "checkout", "-q", "main")
        git(root, "merge", "--no-ff", "--no-edit", "second")
        return base, git(root, "rev-parse", "HEAD")

    def run_runner(self, repo: Path, base: str, head: str, checkout: str) -> str:
        workflow = RUNNER_WORKFLOW.read_text()
        script = extract_run(
            workflow, "      - name: Select AgentSight validation\n", "  standard:\n"
        )
        output = repo / "github-output"
        environment = {
            **os.environ,
            "EVENT_NAME": "merge_group",
            "BASE_SHA": base,
            "HEAD_SHA": head,
            "CHECKOUT_SHA": checkout,
            "RUNNER_TEMP": str(repo),
            "GITHUB_OUTPUT": str(output),
        }
        run_script(script, repo, environment)
        return output.read_text().strip()

    def run_components(
        self, repo: Path, base: str, head: str, checkout: str | None = None,
        *, event: str = "merge_group",
    ) -> str:
        workflow = COMPONENTS_WORKFLOW.read_text()
        script = extract_run(
            workflow,
            "      - name: Check which components changed\n",
            "  # =========================================================================\n  # Step 2:",
        )
        script = re.sub(r"\$\{\{\s*inputs\.[A-Za-z0-9_]+\s*\}\}", "false", script)
        output = repo / "github-output"
        summary = repo / "github-summary"
        environment = {
            **os.environ,
            "EVENT_NAME": event,
            "MERGE_GROUP_BASE_SHA": base,
            "MERGE_GROUP_HEAD_SHA": head,
            "CHECKOUT_SHA": checkout or head,
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(summary),
        }
        run_script(script, repo, environment)
        return output.read_text()

    def test_workflows_declare_merge_group_trigger(self) -> None:
        for workflow in (COMPONENTS_WORKFLOW, RUNNER_WORKFLOW, GOVERNANCE_WORKFLOW):
            with self.subTest(workflow=workflow.name):
                self.assertRegex(workflow.read_text(), r"(?m)^  merge_group:\s*$")
        detection = COMPONENTS_WORKFLOW.read_text().split("  detect-changes:\n", 1)[1]
        self.assertIn(
            "fetch-depth: ${{ github.event_name == 'pull_request' && 2 || 0 }}",
            detection.split("  check-component-versions:\n", 1)[0],
        )

    def test_required_check_depends_on_all_component_workflow_jobs(self) -> None:
        workflow = COMPONENTS_WORKFLOW.read_text().split("\njobs:\n", 1)[1]
        jobs = set(re.findall(r"^  ([\w-]+):$", workflow, re.MULTILINE))
        gate = workflow.split("  components-required:\n", 1)[1]
        gate = gate.split("    steps:", 1)[0]
        self.assertIn("    name: Components / Required\n", gate)
        self.assertIn("    if: always()\n", gate)
        dependencies = set(re.findall(r"^      - ([\w-]+)$", gate, re.MULTILINE))
        self.assertEqual(dependencies, jobs - {"components-required"})

    def run_gate(
        self, repo: Path, routes: dict[str, str], results: dict[str, str]
    ) -> tuple[int, str]:
        workflow = COMPONENTS_WORKFLOW.read_text()
        gate = workflow.split("  components-required:\n", 1)[1]
        run = gate.split("        run: |\n", 1)[1]
        script = textwrap.dedent(re.split(r"\n {0,9}\S", run, maxsplit=1)[0])
        jobs = {
            "detect-changes": {"result": "success", "outputs": routes},
            "check-component-versions": {"result": "success"},
            "check-build-runtime-deps": {"result": "success"},
        }
        for path in COMPONENTS_WORKFLOW.parent.glob("ci-*.yaml"):
            jobs[path.stem.removeprefix("ci-")] = {"result": "skipped"}
        for job, result in results.items():
            jobs[job]["result"] = result

        summary = repo / "gate-summary"
        summary.write_text("")
        result = subprocess.run(
            ["python3", "-c", script],
            cwd=repo,
            env={
                **os.environ,
                "NEEDS_JSON": json.dumps(jobs),
                "GITHUB_STEP_SUMMARY": str(summary),
            },
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.stderr, "")
        return result.returncode, summary.read_text()

    def test_required_check_allows_only_unselected_skips(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            base, head = self.make_merge(repo, "src/tokenless/example.rs")
            outputs = self.run_components(repo, base, head, event="pull_request")
            routes = dict(line.split("=", 1) for line in outputs.splitlines())
            code, summary = self.run_gate(repo, routes, {"tokenless": "success"})
            self.assertEqual(code, 0, summary)
            self.assertIn("| anolisa | false | skipped |", summary)
            for result in ("skipped", "cancelled", "failure"):
                with self.subTest(result=result):
                    code, summary = self.run_gate(repo, routes, {"tokenless": result})
                    self.assertEqual(code, 1)
                    self.assertIn(f"tokenless reported {result}", summary)

    def test_gate_rejects_failed_shared_checks_and_invalid_routes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            base, head = self.make_merge(repo, "docs/unrelated.txt")
            outputs = self.run_components(repo, base, head)
            routes = dict(line.split("=", 1) for line in outputs.splitlines())
            code, summary = self.run_gate(repo, routes, {})
            self.assertEqual(code, 0, summary)
            for job in (
                "detect-changes",
                "check-component-versions",
                "check-build-runtime-deps",
            ):
                with self.subTest(job=job):
                    code, summary = self.run_gate(repo, routes, {job: "failure"})
                    self.assertEqual(code, 1)
                    self.assertIn(f"{job} reported failure", summary)
            del routes["agent_sec_core"]
            code, summary = self.run_gate(repo, routes, {})
            self.assertEqual(code, 1)
            self.assertIn("sec-core has a missing or invalid routing output", summary)
            routes["agent_sec_core"] = "unknown"
            code, summary = self.run_gate(repo, routes, {"sec-core": "success"})
            self.assertEqual(code, 1)
            self.assertIn("sec-core has a missing or invalid routing output", summary)

    def test_merge_group_rejects_anolisa_build_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            base, head = self.make_merge_series(
                repo, "distribution/anolisa/doctor.rs", "src/tokenless/example.rs"
            )
            outputs = self.run_components(repo, base, head)
            routes = dict(line.split("=", 1) for line in outputs.splitlines())
            results = {"tokenless": "success", "anolisa": "failure"}
            code, summary = self.run_gate(repo, routes, results)
            self.assertEqual(code, 1)
            self.assertIn("anolisa reported failure (selected=true)", summary)
            results["anolisa"] = "success"
            code, summary = self.run_gate(repo, routes, results)
            self.assertEqual(code, 0, summary)

    def test_shallow_pr_checkout_preserves_component_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source, shallow = root / "source", root / "shallow"
            # Sight landed on main before the documentation-only PR.
            base, head = self.make_merge_series(source)
            git(root, "clone", "--depth=2", source.as_uri(), str(shallow))
            self.assertEqual(git(shallow, "rev-parse", "--is-shallow-repository"), "true")
            full = self.run_components(source, base, head, event="pull_request")
            self.assertIn("run_resources=false", full.splitlines())
            self.assertEqual(self.run_components(shallow, base, head, event="pull_request"), full)

    def test_pr_routes_component_workflows_and_shared_dependencies(self) -> None:
        workflows = COMPONENTS_WORKFLOW.parent
        callers = COMPONENTS_WORKFLOW.read_text()
        cache_users = set()
        cases = {}
        for workflow in sorted(workflows.glob("ci-*.yaml")):
            component = workflow.stem.removeprefix("ci-")
            key = "agent_sec_core" if component == "sec-core" else component.replace("-", "_")
            path = workflow.relative_to(ROOT).as_posix()
            self.assertIn(f"if: needs.detect-changes.outputs.{key} == 'true'\n    uses: ./{path}", callers)
            cases[path] = {key, "run_resources"} if key == "agentsight" else {key}
            if "uses: ./.github/actions/setup-sccache" in workflow.read_text():
                cache_users.add(key)

        cases.update({
            ".github/workflows/ci.yaml": set(),
            ".github/scripts/test_merge_queue_workflows.py": set(),
            ".github/actions/setup-sccache/action.yml": cache_users,
            ".github/runner-images/ubuntu22-ci/Dockerfile": cache_users | {"agentsight", "copilot_shell"},
            ".github/actions/package-source/action.yaml": {"agentsight"},
        })
        for path, expected in cases.items():
            with self.subTest(path=path), tempfile.TemporaryDirectory() as temporary:
                repo = Path(temporary)
                base, head = self.make_merge(repo, path)
                outputs = self.run_components(repo, base, head, event="pull_request")
                selected = {line.split("=")[0] for line in outputs.splitlines() if line.endswith("=true")}
                self.assertEqual(selected, expected)

    def test_runner_selects_only_agentsight_changes(self) -> None:
        for changed_path, expected in (
            ("src/agentsight/core.txt", "run_ebpf=true"),
            ("docs/unrelated.txt", "run_ebpf=false"),
        ):
            with self.subTest(changed_path=changed_path):
                with tempfile.TemporaryDirectory() as temporary:
                    repo = Path(temporary)
                    base, head = self.make_merge(repo, changed_path)
                    self.assertEqual(self.run_runner(repo, base, head, head), expected)

    def test_runner_rejects_a_mismatched_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            base, head = self.make_merge(repo, "src/agentsight/core.txt")
            with self.assertRaises(subprocess.CalledProcessError):
                self.run_runner(repo, base, head, base)

    def test_components_use_the_merge_group_range(self) -> None:
        for changed_path, expected in (
            ("src/agentsight/core.txt", "agentsight=true"),
            ("docs/unrelated.txt", "agentsight=false"),
        ):
            with self.subTest(changed_path=changed_path):
                with tempfile.TemporaryDirectory() as temporary:
                    repo = Path(temporary)
                    base, head = self.make_merge(repo, changed_path)
                    output = self.run_components(repo, base, head)
                    self.assertIn(expected, output.splitlines())

    def test_merge_group_range_includes_previous_pr_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            base, head = self.make_merge_series(repo)
            self.assertEqual(self.run_runner(repo, base, head, head), "run_ebpf=true")
            self.assertIn(
                "agentsight=true", self.run_components(repo, base, head).splitlines()
            )

    def test_components_reject_a_mismatched_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            base, head = self.make_merge(repo, "src/agentsight/core.txt")
            with self.assertRaises(subprocess.CalledProcessError):
                self.run_components(repo, base, head, checkout=base)

    def test_components_fail_closed_when_merge_group_objects_are_missing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            _, head = self.make_merge(repo, "src/agentsight/core.txt")
            with self.assertRaises(subprocess.CalledProcessError):
                self.run_components(repo, "0" * 40, head)


if __name__ == "__main__":
    unittest.main()
