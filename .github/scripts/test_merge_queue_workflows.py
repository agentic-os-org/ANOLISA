"""Execute merge-group change detection against real merge commits."""

from __future__ import annotations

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

    def make_merge_series(self, root: Path) -> tuple[str, str]:
        base, _ = self.make_merge(root, "src/agentsight/core.txt")
        # Keep the AgentSight change on main so a two-dot PR diff would include it.
        git(root, "checkout", "-qb", "documentation", base)
        target = root / "docs/unrelated.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("documentation only\n")
        git(root, "add", "docs/unrelated.txt")
        git(root, "commit", "-qm", "documentation")
        git(root, "checkout", "-q", "main")
        git(root, "merge", "--no-ff", "--no-edit", "documentation")
        return base, git(root, "rev-parse", "HEAD")

    def sparse_clone(self, source: Path, repo: Path, workflow: Path) -> None:
        pattern = "/" + workflow.relative_to(ROOT).as_posix()
        self.assertIn(
            f"sparse-checkout: {pattern}\n          sparse-checkout-cone-mode: false",
            workflow.read_text(),
        )
        git(source, "config", "uploadpack.allowFilter", "true")
        git(
            source.parent,
            "clone",
            "--single-branch",
            "--depth=2",
            "--filter=blob:none",
            "--no-checkout",
            source.as_uri(),
            str(repo),
        )
        git(repo, "sparse-checkout", "set", "--no-cone", pattern)
        git(repo, "checkout")
        self.assertFalse((repo / "src/agentsight/core.txt").exists())

    def run_runner(
        self,
        repo: Path,
        base: str,
        head: str,
        checkout: str,
        *,
        event: str = "merge_group",
    ) -> str:
        workflow = RUNNER_WORKFLOW.read_text()
        script = extract_run(
            workflow, "      - name: Select AgentSight validation\n", "  standard:\n"
        )
        output = repo / "github-output"
        environment = {
            **os.environ,
            "EVENT_NAME": event,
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

    def test_shallow_pr_checkout_preserves_component_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source, shallow = root / "source", root / "shallow"
            # Sight landed on main before the documentation-only PR.
            base, head = self.make_merge_series(source)
            self.sparse_clone(source, shallow, COMPONENTS_WORKFLOW)
            self.assertEqual(git(shallow, "rev-parse", "--is-shallow-repository"), "true")
            full = self.run_components(source, base, head, event="pull_request")
            self.assertIn("run_resources=false", full.splitlines())
            self.assertEqual(self.run_components(shallow, base, head, event="pull_request"), full)

    def test_sparse_runner_checkout_preserves_comparison_ranges(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            base, merge = self.make_merge_series(source)
            pr_base = git(source, "rev-parse", "HEAD^1")
            pr_head = git(source, "rev-parse", "HEAD^2")
            for event, start, end, expected in (
                ("pull_request", pr_base, pr_head, "run_ebpf=false"),
                ("merge_group", base, merge, "run_ebpf=true"),
            ):
                with self.subTest(event=event):
                    repo = root / event
                    self.sparse_clone(source, repo, RUNNER_WORKFLOW)
                    self.assertEqual(
                        self.run_runner(repo, start, end, merge, event=event), expected
                    )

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

    def test_agentsight_checkouts_keep_root_cargo_config(self) -> None:
        workflow = COMPONENTS_WORKFLOW.with_name("ci-agentsight.yaml").read_text()
        patterns = re.findall(r"          sparse-checkout: \|\n((?:            .+\n)+)", workflow)
        self.assertEqual(len(patterns), 2)
        for path in (".cargo/config", ".cargo/config.toml"):
            with tempfile.TemporaryDirectory() as temporary:
                repo = Path(temporary)
                self.make_merge(repo, path)
                for block in patterns:
                    with self.subTest(path=path, patterns=block):
                        paths = textwrap.dedent(block).splitlines()
                        git(repo, "sparse-checkout", "set", "--no-cone", *paths)
                        self.assertTrue((repo / path).is_file())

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
