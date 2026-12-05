"""Execute the AgentSight resource dependency step against fake apt failures."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/ci-agentsight.yaml"


def dependency_script() -> str:
    block = WORKFLOW.read_text().split(
        "      - name: Install resource test dependencies\n", 1
    )[1]
    return textwrap.dedent(
        block.split("        run: |\n", 1)[1].split(
            "      - name: Prepare resource test Python environment\n", 1
        )[0]
    )


def step_property(block: str, name: str) -> str | None:
    match = re.search(rf"(?m)^        {re.escape(name)}:\s*(.*?)\s*$", block)
    return match.group(1) if match else None


def validate_step_contract(workflow: str) -> None:
    apt_block = workflow.split(
        "      - name: Install resource test dependencies\n", 1
    )[1].split("      - name: Prepare resource test Python environment\n", 1)[0]
    python_block = workflow.split(
        "      - name: Prepare resource test Python environment\n", 1
    )[1].split("      - name: Verify non-interactive benchmark privileges\n", 1)[0]
    if step_property(python_block, "if") not in (None, "success()", "${{ success() }}"):
        raise AssertionError("Python setup must run only after dependency installation succeeds")
    if step_property(apt_block, "continue-on-error") not in (None, "false"):
        raise AssertionError("APT dependency installation must remain fail closed")


class DependencyInstallTests(unittest.TestCase):
    def run_step(self, root: Path, scenario: str) -> subprocess.CompletedProcess[str]:
        bin_dir = root / "bin"
        state = root / "state"
        bin_dir.mkdir()
        state.mkdir()
        for tool in ("clang-15", "llvm-config-15", "openssl", "curl", "flock"):
            path = bin_dir / tool
            path.write_text("#!/bin/bash\nexit 0\n")
            path.chmod(0o755)

        sudo = bin_dir / "sudo"
        sudo.write_text(
            """#!/bin/bash
set -eu
kind=""
for argument in "$@"; do
  case "$argument" in
    update|install)
      kind="$argument"
      break
      ;;
  esac
done
printf '%s\n' "$kind" >> "$FAKE_STATE/apt-calls"
count_file="$FAKE_STATE/$kind-count"
count=0
if [[ -f "$count_file" ]]; then
  count="$(< "$count_file")"
fi
printf '%s\n' "$((count + 1))" > "$count_file"
case "$FAKE_SCENARIO:$kind" in
  update-failure:update)
    exit 1
    ;;
  install-failure:install)
    exit 1
    ;;
  recover:install)
    if (( count < 1 )); then
      exit 1
    fi
    ;;
esac
exit 0
"""
        )
        sudo.chmod(0o755)

        uv = bin_dir / "uv"
        uv.write_text("#!/bin/bash\nprintf '%s\\n' \"$1\" >> \"$FAKE_STATE/uv-calls\"\n")
        uv.chmod(0o755)
        pkg_config = bin_dir / "pkg-config"
        pkg_config.write_text(
            "#!/bin/bash\n[[ \"$FAKE_SCENARIO\" != verify-failure ]]\n"
        )
        pkg_config.chmod(0o755)
        sleep = bin_dir / "sleep"
        sleep.write_text("#!/bin/bash\nprintf '%s\\n' \"$1\" >> \"$FAKE_STATE/sleep-calls\"\n")
        sleep.chmod(0o755)

        environment = {
            **os.environ,
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "FAKE_SCENARIO": scenario,
            "FAKE_STATE": str(state),
            "GITHUB_PATH": str(root / "github-path"),
            "RUNNER_TEMP": str(root),
            "PYTHON": "python",
        }
        return subprocess.run(
            ["/bin/bash", "-e", "-c", dependency_script()],
            cwd=ROOT,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def calls(self, root: Path, name: str) -> list[str]:
        path = root / "state" / name
        return path.read_text().splitlines() if path.exists() else []

    def test_retries_the_complete_transaction_then_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result = self.run_step(root, "recover")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(
                self.calls(root, "apt-calls"),
                ["update", "install", "update", "install"],
            )
            self.assertEqual(self.calls(root, "uv-calls"), [])
            self.assertEqual(self.calls(root, "sleep-calls"), ["5"])
            self.assertIn("/usr/lib/llvm-15/bin", (root / "github-path").read_text())

    def test_update_failure_never_attempts_install(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result = self.run_step(root, "update-failure")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(self.calls(root, "apt-calls"), ["update"] * 3)
            self.assertEqual(self.calls(root, "uv-calls"), [])
            self.assertEqual(self.calls(root, "sleep-calls"), ["5", "10"])

    def test_install_failure_refreshes_metadata_before_every_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result = self.run_step(root, "install-failure")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(
                self.calls(root, "apt-calls"),
                ["update", "install"] * 3,
            )
            self.assertEqual(self.calls(root, "uv-calls"), [])
            self.assertEqual(self.calls(root, "sleep-calls"), ["5", "10"])

    def test_toolchain_verification_precedes_python_setup(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result = self.run_step(root, "verify-failure")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(self.calls(root, "apt-calls"), ["update", "install"])
            self.assertEqual(self.calls(root, "uv-calls"), [])

    def test_workflow_uses_strict_bounded_apt_settings(self) -> None:
        script = dependency_script()
        self.assertIn("APT::Update::Error-Mode=any", script)
        self.assertIn("Acquire::Retries=2", script)
        self.assertIn("Acquire::http::Timeout=20", script)
        self.assertIn("Acquire::https::Timeout=20", script)
        self.assertIn("for attempt in 1 2 3", script)
        self.assertNotIn("--fix-missing", script)
        self.assertNotIn("|| true", script)

    def test_python_setup_is_a_separate_success_gated_step(self) -> None:
        workflow = WORKFLOW.read_text()
        validate_step_contract(workflow)
        apt_block = workflow.split(
            "      - name: Install resource test dependencies\n", 1
        )[1].split("      - name: Prepare resource test Python environment\n", 1)[0]
        python_block = workflow.split(
            "      - name: Prepare resource test Python environment\n", 1
        )[1].split("      - name: Verify non-interactive benchmark privileges\n", 1)[0]
        self.assertIn("timeout-minutes: 15", apt_block)
        self.assertNotIn("uv venv", apt_block)
        self.assertNotIn("uv pip install", apt_block)
        self.assertIn("uv venv", python_block)
        self.assertIn("uv pip install", python_block)

    def test_rejects_always_run_python_setup(self) -> None:
        marker = "      - name: Prepare resource test Python environment\n        run: |"
        workflow = WORKFLOW.read_text().replace(
            marker,
            "      - name: Prepare resource test Python environment\n"
            "        if: ${{ always() }}\n"
            "        run: |",
            1,
        )
        with self.assertRaisesRegex(AssertionError, "only after dependency installation succeeds"):
            validate_step_contract(workflow)

    def test_rejects_continue_on_error_apt_setup(self) -> None:
        workflow = WORKFLOW.read_text().replace(
            "        timeout-minutes: 15\n",
            "        timeout-minutes: 15\n        continue-on-error: true\n",
            1,
        )
        with self.assertRaisesRegex(AssertionError, "must remain fail closed"):
            validate_step_contract(workflow)


if __name__ == "__main__":
    unittest.main()
