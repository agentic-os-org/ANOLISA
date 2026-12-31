# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Offline regression tests for conda and venv activation hardening in scripts/setup.sh."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SETUP = Path(__file__).resolve().parents[1] / "scripts" / "setup.sh"
BASH = shutil.which("bash") or "/bin/bash"

_ENV_VARS_TO_STRIP = (
    "CONDA",
    "CONDA_ACTIVATED_MARKER",
    "CONDA_BACKUP_LD_LIBRARY_PATH",
    "CONDA_DEFAULT_ENV",
    "CONDA_EXE",
    "CONDA_PREFIX",
    "CONDA_PROMPT_MODIFIER",
    "CONDA_PYTHON_EXE",
    "CONDA_SHLVL",
    "CPATH",
    "LD_LIBRARY_PATH",
    "OSTYPE",
    "PS1",
    "PYTHONHOME",
    "PYTHONPATH",
    "VENV_DECLARED_VAR",
    "VIRTUAL_ENV",
    "VIRTUAL_ENV_ACTIVATED_MARKER",
    "VIRTUAL_ENV_DISABLE_PROMPT",
    "_CE_CONDA",
    "_CE_M",
    "__SETUP_TEST_UNSET_AFTER_CONDA",
    "__SETUP_TEST_UNSET_AFTER_VENV",
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        text=True,
        capture_output=True,
        check=True,
    )


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _write_fake_venv_python(venv_dir: Path) -> None:
    _write_executable(
        venv_dir / "bin" / "python",
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "-c" ]; then echo 3.12.0; exit 0; fi\n'
        'if [ "$*" = "-m pip --version" ]; then\n'
        "    exit 0\n"
        "fi\n"
        'printf "%s\\n" "$@" >> "$SETUP_INSTALL_LOG"\n',
    )


@unittest.skipUnless(os.name == "posix" and Path(BASH).exists(), "POSIX bash required")
class SetupActivationHardeningTests(unittest.TestCase):
    """Verify conda/venv activation under set -euo pipefail and incomplete .venv checks."""

    _repos_tmp: tempfile.TemporaryDirectory[str]
    _harbor_origin: Path
    _dataset_origin: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls._repos_tmp = tempfile.TemporaryDirectory()
        base = Path(cls._repos_tmp.name)
        origins: list[Path] = []
        for name in ("harbor-origin", "dataset-origin"):
            repo = base / name
            repo.mkdir()
            _git(repo, "init")
            _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
            _git(repo, "config", "user.name", "Setup Fixture")
            _git(repo, "config", "user.email", "setup@fixture.invalid")
            (repo / "version.txt").write_text("selected\n", encoding="utf-8")
            _git(repo, "add", "version.txt")
            _git(repo, "commit", "-m", "fixture initial")
            _git(repo, "tag", "selected")
            origins.append(repo)
        cls._harbor_origin, cls._dataset_origin = origins

    @classmethod
    def tearDownClass(cls) -> None:
        cls._repos_tmp.cleanup()

    def _prepare_runner(
        self,
        root: Path,
        *,
        conda_activate_body: str | None = None,
        extra_path: list[Path] | None = None,
    ) -> tuple[Path, Path, Path, Path, dict[str, str]]:
        runner = root / "runner"
        (runner / "scripts").mkdir(parents=True)
        script_text = SETUP.read_text(encoding="utf-8").replace("\r\n", "\n")
        fake_opt = root / "fake-opt"
        fake_opt.mkdir(exist_ok=True)
        script_text = script_text.replace('"/opt/', f'"{fake_opt}/')
        setup_copy = runner / "scripts" / "setup.sh"
        setup_copy.write_text(script_text, encoding="utf-8")
        setup_copy.chmod(0o755)

        safe_bin = root / "safe-bin"
        safe_bin.mkdir()
        for tool in (
            "awk",
            "bash",
            "cat",
            "chmod",
            "dirname",
            "env",
            "git",
            "grep",
            "mkdir",
            "rm",
            "sh",
        ):
            resolved = shutil.which(tool)
            if resolved:
                (safe_bin / tool).symlink_to(resolved)

        _write_executable(
            safe_bin / "python3",
            "#!/usr/bin/env bash\n"
            'if [ "${1:-}" = "-c" ]; then\n'
            '    printf "3.11.9\\n"\n'
            "    exit 0\n"
            "fi\n"
            'echo "ERROR: old python3 invoked with: $*" >&2\n'
            "exit 99\n",
        )
        _write_executable(safe_bin / "git-lfs", "#!/usr/bin/env bash\nexit 0\n")

        py312_bin = root / "py312-bin"
        py312_bin.mkdir()
        _write_executable(
            py312_bin / "python3",
            "#!/usr/bin/env bash\n"
            'if [ "${1:-}" = "-m" ] && [ "${2:-}" = "venv" ] && [ -n "${3:-}" ]; then\n'
            '    dest="$3"\n'
            '    mkdir -p "$dest/bin"\n'
            '    : > "$dest/pyvenv.cfg"\n'
            '    : > "$dest/bin/activate"\n'
            "    cat <<'PYEOF' > \"$dest/bin/python\"\n"
            "#!/usr/bin/env bash\n"
            'if [ "$1" = "-c" ]; then echo 3.12.0; exit 0; fi\n'
            'if [ "$*" = "-m pip --version" ]; then\n'
            "    exit 0\n"
            "fi\n"
            'printf "%s\\n" "$@" >> "$SETUP_INSTALL_LOG"\n'
            "PYEOF\n"
            '    chmod +x "$dest/bin/python"\n'
            "    exit 0\n"
            "fi\n"
            'echo "ERROR: unexpected py312 python3 args: $*" >&2\n'
            "exit 98\n",
        )

        home = root / "home"
        home.mkdir()
        install_log = root / "install.log"
        probe_log = root / "probe.log"
        env_list_file = root / "conda-envs.txt"
        env_list_file.write_text(
            "# conda environments:\nterminal-runner-py312   /fake/conda/envs/terminal-runner-py312\n",
            encoding="utf-8",
        )

        if conda_activate_body is not None:
            conda_prefix = home / "miniconda3"
            conda_sh = conda_prefix / "etc" / "profile.d" / "conda.sh"
            conda_sh.parent.mkdir(parents=True, exist_ok=True)
            conda_sh.write_text(
                "conda() {\n"
                '    case "${1:-}" in\n'
                "        tos)\n"
                "            return 0\n"
                "            ;;\n"
                "        env)\n"
                '            if [ "${2:-}" = "list" ]; then\n'
                '                cat "$CONDA_ENV_LIST_FILE"\n'
                "                return 0\n"
                "            fi\n"
                "            ;;\n"
                "        create)\n"
                "            return 0\n"
                "            ;;\n"
                "        activate)\n"
                f"{conda_activate_body}\n"
                "            ;;\n"
                "    esac\n"
                "    return 1\n"
                "}\n",
                encoding="utf-8",
            )

        path_parts = [str(p) for p in (extra_path or [])] + [str(safe_bin)]
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in _ENV_VARS_TO_STRIP
            and not k.startswith("BASH_FUNC_conda")
            and not k.startswith("BASH_FUNC_python3")
            and not k.startswith("BASH_FUNC_git")
        }
        env.update(
            {
                "HOME": str(home),
                "LANG": "C",
                "LC_ALL": "C",
                "PATH": os.pathsep.join(path_parts),
                "HARBOR_URL": str(self._harbor_origin),
                "DATASET_URL": str(self._dataset_origin),
                "HARBOR_REF": "selected",
                "DATASET_REF": "selected",
                "GIT_TERMINAL_PROMPT": "0",
                "CONDA_ENV_LIST_FILE": str(env_list_file),
                "FAKE_PY312_BIN": str(py312_bin),
                "SETUP_INSTALL_LOG": str(install_log),
                "SETUP_PROBE_LOG": str(probe_log),
            }
        )
        return runner, setup_copy, install_log, probe_log, env

    def _run_setup(
        self, setup_copy: Path, env: dict[str, str], *, wrapper_prefix: str = ""
    ) -> subprocess.CompletedProcess[str]:
        if wrapper_prefix:
            cmd = [
                BASH,
                "-c",
                f"{wrapper_prefix}\nexec {shlex.quote(BASH)} {shlex.quote(str(setup_copy))}\n",
            ]
        else:
            cmd = [BASH, str(setup_copy)]
        return subprocess.run(
            cmd,
            env=env,
            text=True,
            capture_output=True,
            timeout=20,
            check=False,
        )

    def _assert_install_succeeded(
        self,
        result: subprocess.CompletedProcess[str],
        install_log: Path,
        runner: Path,
    ) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(install_log.exists(), result.stdout + result.stderr)
        self.assertEqual(
            install_log.read_text(encoding="utf-8").splitlines(),
            ["-m", "pip", "install", "-e", str(runner / "harbor")],
        )

    def test_conda_activate_with_unset_vars_succeeds_exports_env_and_restores_nounset(
        self,
    ) -> None:
        conda_activate_body = (
            '            export CONDA_BACKUP_LD_LIBRARY_PATH="$LD_LIBRARY_PATH"\n'
            '            export CPATH="/fake/conda/include:$CPATH"\n'
            '            PS1="(terminal-runner-py312) $PS1"\n'
            '            [ -n "$CONDA_BACKUP_LD_LIBRARY_PATH" ] && true\n'
            '            export CONDA_ACTIVATED_MARKER="activated:${2:-}"\n'
            '            export CONDA_DEFAULT_ENV="${2:-}"\n'
            '            export PATH="$FAKE_PY312_BIN:$PATH"\n'
            "            return 0"
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runner, setup_copy, install_log, probe_log, env = self._prepare_runner(
                root, conda_activate_body=conda_activate_body
            )
            wrapper = (
                "python3() {\n"
                '    if [ "${1:-}" = "-c" ]; then\n'
                '        printf "3.11.9\\n"\n'
                "        return 0\n"
                "    fi\n"
                '    printf "opts=%s\\n" "$-" >> "$SETUP_PROBE_LOG"\n'
                '    printf "nounset=%s\\n" "$(set -o | grep nounset)" >> "$SETUP_PROBE_LOG"\n'
                '    printf "marker=%s\\n" "${CONDA_ACTIVATED_MARKER:-}" >> "$SETUP_PROBE_LOG"\n'
                '    printf "conda_env=%s\\n" "${CONDA_DEFAULT_ENV:-}" >> "$SETUP_PROBE_LOG"\n'
                '    if ( : "$__SETUP_TEST_UNSET_AFTER_CONDA" ) 2>/dev/null; then\n'
                '        printf "unset_probe=allowed\\n" >> "$SETUP_PROBE_LOG"\n'
                "    else\n"
                '        printf "unset_probe=rejected\\n" >> "$SETUP_PROBE_LOG"\n'
                "    fi\n"
                '    command python3 "$@"\n'
                "}\n"
                "export -f python3"
            )

            result = self._run_setup(setup_copy, env, wrapper_prefix=wrapper)
            self._assert_install_succeeded(result, install_log, runner)
            probe = probe_log.read_text(encoding="utf-8")
            self.assertIn("marker=activated:terminal-runner-py312\n", probe)
            self.assertIn("conda_env=terminal-runner-py312\n", probe)
            self.assertRegex(probe, r"opts=[^\n]*u")
            self.assertRegex(probe, r"nounset=nounset\s+on")
            self.assertIn("unset_probe=rejected\n", probe)

    def test_conda_activate_nonzero_failure_aborts_setup_and_preserves_exit_code(
        self,
    ) -> None:
        cases = (
            (
                "plain-failure",
                '            echo "CondaError: plain activate failure" >&2\n'
                "            return 7",
                7,
                "CondaError: plain activate failure",
            ),
            (
                "unset-var-before-failure",
                '            _unused="$LD_LIBRARY_PATH:$PS1"\n'
                '            echo "CondaError: activate failed after unset read" >&2\n'
                "            return 17",
                17,
                "CondaError: activate failed after unset read",
            ),
        )
        for case_name, body, expected_rc, expected_err in cases:
            with self.subTest(case=case_name):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    runner, setup_copy, install_log, _, env = self._prepare_runner(
                        root, conda_activate_body=body
                    )

                    result = self._run_setup(setup_copy, env)
                    self.assertEqual(result.returncode, expected_rc, result.stderr)
                    self.assertIn(expected_err, result.stderr)
                    self.assertNotIn("unbound variable", result.stderr)
                    self.assertFalse((runner / ".venv").exists())
                    self.assertFalse((runner / "harbor").exists())
                    self.assertFalse((runner / "dataset").exists())
                    self.assertFalse(install_log.exists())

    def test_venv_activate_with_unset_vars_succeeds_exports_env_and_restores_nounset(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runner, setup_copy, install_log, probe_log, env = self._prepare_runner(root)
            venv_dir = runner / ".venv"
            (venv_dir / "bin").mkdir(parents=True)
            (venv_dir / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            _write_fake_venv_python(venv_dir)
            (venv_dir / "bin" / "activate").write_text(
                f"VIRTUAL_ENV={shlex.quote(str(venv_dir))}\n"
                "export VIRTUAL_ENV\n"
                'if [ -z "$VIRTUAL_ENV_DISABLE_PROMPT" ]; then\n'
                '    _OLD_VIRTUAL_PS1="$PS1"\n'
                '    PS1="(runner-venv) $PS1"\n'
                "    export PS1\n"
                "fi\n"
                'if [ -n "$PYTHONHOME" ]; then\n'
                "    unset PYTHONHOME\n"
                "fi\n"
                '[ -n "$OSTYPE" ] && true\n'
                'export VIRTUAL_ENV_ACTIVATED_MARKER="venv-active"\n'
                'declare VENV_DECLARED_VAR="global-visible"\n'
                'PATH="$VIRTUAL_ENV/bin:$PATH"\n'
                "export PATH\n",
                encoding="utf-8",
            )
            wrapper = (
                "git() {\n"
                '    if [ ! -f "$SETUP_PROBE_LOG" ]; then\n'
                '        printf "opts=%s\\n" "$-" >> "$SETUP_PROBE_LOG"\n'
                '        printf "nounset=%s\\n" "$(set -o | grep nounset)" >> "$SETUP_PROBE_LOG"\n'
                '        printf "venv_marker=%s\\n" "${VIRTUAL_ENV_ACTIVATED_MARKER:-}" >> "$SETUP_PROBE_LOG"\n'
                '        printf "declared=%s\\n" "${VENV_DECLARED_VAR:-}" >> "$SETUP_PROBE_LOG"\n'
                '        if ( : "$__SETUP_TEST_UNSET_AFTER_VENV" ) 2>/dev/null; then\n'
                '            printf "unset_probe=allowed\\n" >> "$SETUP_PROBE_LOG"\n'
                "        else\n"
                '            printf "unset_probe=rejected\\n" >> "$SETUP_PROBE_LOG"\n'
                "        fi\n"
                "    fi\n"
                '    command git "$@"\n'
                "}\n"
                "export -f git"
            )

            result = self._run_setup(setup_copy, env, wrapper_prefix=wrapper)
            self._assert_install_succeeded(result, install_log, runner)
            probe = probe_log.read_text(encoding="utf-8")
            self.assertIn("venv_marker=venv-active\n", probe)
            self.assertIn("declared=global-visible\n", probe)
            self.assertRegex(probe, r"opts=[^\n]*u")
            self.assertRegex(probe, r"nounset=nounset\s+on")
            self.assertIn("unset_probe=rejected\n", probe)

    def test_venv_activate_nonzero_failure_aborts_setup_cleanly(self) -> None:
        cases = (
            (
                "plain-return",
                'echo "venv activate failed" >&2\nreturn 13\n',
                13,
                "venv activate failed",
            ),
            (
                "unset-var-before-return",
                '_unused="$PS1:$VIRTUAL_ENV_DISABLE_PROMPT"\n'
                'echo "venv activate failed after unset read" >&2\n'
                "return 19\n",
                19,
                "venv activate failed after unset read",
            ),
        )
        for case_name, activate_body, expected_rc, expected_err in cases:
            with self.subTest(case=case_name):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    runner, setup_copy, install_log, _, env = self._prepare_runner(root)
                    venv_dir = runner / ".venv"
                    (venv_dir / "bin").mkdir(parents=True)
                    (venv_dir / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
                    _write_fake_venv_python(venv_dir)
                    (venv_dir / "bin" / "activate").write_text(
                        activate_body, encoding="utf-8"
                    )

                    result = self._run_setup(setup_copy, env)
                    self.assertEqual(result.returncode, expected_rc, result.stderr)
                    self.assertIn(expected_err, result.stderr)
                    self.assertNotIn("unbound variable", result.stderr)
                    self.assertFalse((runner / "harbor").exists())
                    self.assertFalse((runner / "dataset").exists())
                    self.assertFalse(install_log.exists())

    def test_incomplete_venv_missing_activate_prints_actionable_repair_error(
        self,
    ) -> None:
        cases = (
            "empty-venv-dir",
            "missing-bin-activate",
            "activate-is-directory",
            "missing-pyvenv-cfg",
        )
        for case_name in cases:
            with self.subTest(case=case_name):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    runner, setup_copy, install_log, _, env = self._prepare_runner(root)
                    venv_dir = runner / ".venv"
                    venv_dir.mkdir(parents=True)

                    if case_name == "missing-bin-activate":
                        (venv_dir / "pyvenv.cfg").write_text(
                            "home = /usr/bin\n", encoding="utf-8"
                        )
                        _write_fake_venv_python(venv_dir)
                    elif case_name == "activate-is-directory":
                        (venv_dir / "pyvenv.cfg").write_text(
                            "home = /usr/bin\n", encoding="utf-8"
                        )
                        _write_fake_venv_python(venv_dir)
                        (venv_dir / "bin" / "activate").mkdir(parents=True)
                    elif case_name == "missing-pyvenv-cfg":
                        _write_fake_venv_python(venv_dir)
                        (venv_dir / "bin" / "activate").write_text(
                            'echo "SHOULD_NOT_SOURCE" >&2\nexit 99\n',
                            encoding="utf-8",
                        )

                    result = self._run_setup(setup_copy, env)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn(
                        f"ERROR: {venv_dir} needs a working Python with pip. "
                        "Repair or recreate the virtual environment and retry.",
                        result.stderr,
                    )
                    self.assertNotIn("No such file or directory", result.stderr)
                    self.assertNotIn("is a directory", result.stderr.lower())
                    self.assertNotIn("SHOULD_NOT_SOURCE", result.stdout + result.stderr)
                    self.assertFalse((runner / "harbor").exists())
                    self.assertFalse((runner / "dataset").exists())
                    self.assertFalse(install_log.exists())

    def test_nounset_stays_restored_even_when_activate_disables_it(self) -> None:
        conda_activate_body = (
            "            set +u\n"
            '            export PATH="$FAKE_PY312_BIN:$PATH"\n'
            "            return 0"
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runner, setup_copy, install_log, probe_log, env = self._prepare_runner(
                root, conda_activate_body=conda_activate_body
            )
            wrapper = (
                "python3() {\n"
                '    if [ "${1:-}" = "-c" ]; then\n'
                '        printf "3.11.9\\n"\n'
                "        return 0\n"
                "    fi\n"
                '    printf "after_conda_opts=%s\\n" "$-" >> "$SETUP_PROBE_LOG"\n'
                '    command python3 "$@"\n'
                '    printf "set +u\\n" > "$3/bin/activate"\n'
                "}\n"
                "git() {\n"
                '    if ! grep -q "^after_venv_opts=" "$SETUP_PROBE_LOG" 2>/dev/null; then\n'
                '        printf "after_venv_opts=%s\\n" "$-" >> "$SETUP_PROBE_LOG"\n'
                "    fi\n"
                '    command git "$@"\n'
                "}\n"
                "export -f python3 git"
            )

            result = self._run_setup(setup_copy, env, wrapper_prefix=wrapper)
            self._assert_install_succeeded(result, install_log, runner)
            probe = probe_log.read_text(encoding="utf-8")
            self.assertRegex(probe, r"after_conda_opts=[^\n]*u")
            self.assertRegex(probe, r"after_venv_opts=[^\n]*u")


if __name__ == "__main__":
    unittest.main()
