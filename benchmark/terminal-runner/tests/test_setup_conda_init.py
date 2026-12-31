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

"""Offline regression tests for conda discovery and shell init in scripts/setup.sh."""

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

_CONDA_ENV_VARS_TO_STRIP = (
    "CONDA",
    "CONDA_DEFAULT_ENV",
    "CONDA_EXE",
    "CONDA_PREFIX",
    "CONDA_PROMPT_MODIFIER",
    "CONDA_PYTHON_EXE",
    "CONDA_SHLVL",
    "_CE_CONDA",
    "_CE_M",
    "PYTHONPATH",
    "VIRTUAL_ENV",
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


def _conda_function_body(tag: str) -> str:
    """Return bash snippet defining a conda() shell function that logs calls."""
    q_tag = shlex.quote(tag)
    return (
        f'printf "init:%s\\n" {q_tag} >> "$CONDA_TEST_LOG"\n'
        "conda() {\n"
        '    printf "fn:%s:%s\\n" '
        + q_tag
        + ' "$*" >> "$CONDA_TEST_LOG"\n'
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
        '            export PATH="$FAKE_PY312_BIN:$PATH"\n'
        '            export CONDA_DEFAULT_ENV="${2:-}"\n'
        "            return 0\n"
        "            ;;\n"
        "    esac\n"
        "    return 1\n"
        "}\n"
    )


def _write_fake_conda_sh(
    prefix: Path,
    tag: str,
    *,
    reference_unset_var: bool = False,
) -> Path:
    conda_sh = prefix / "etc" / "profile.d" / "conda.sh"
    conda_sh.parent.mkdir(parents=True, exist_ok=True)
    extra = 'if [ -n "$PS1" ]; then :; fi\n' if reference_unset_var else ""
    conda_sh.write_text(extra + _conda_function_body(tag), encoding="utf-8")
    return conda_sh


def _write_fake_conda_bin(
    bin_path: Path,
    *,
    base_dir: Path | None = None,
    info_base_rc: int = 0,
    hook_tag: str | None = None,
    hook_rc: int = 0,
) -> None:
    base_str = shlex.quote(str(base_dir)) if base_dir is not None else "''"
    hook_block = ""
    if hook_tag is not None:
        hook_body = _conda_function_body(hook_tag)
        hook_block = f"cat <<'__HOOK_EOF__'\n{hook_body}__HOOK_EOF__\n"
    script = (
        "#!/usr/bin/env bash\n"
        'printf "bin:%s\\n" "$*" >> "$CONDA_TEST_LOG"\n'
        'if [ "${1:-}" = "info" ] && [ "${2:-}" = "--base" ]; then\n'
        f"    if [ {info_base_rc} -ne 0 ]; then\n"
        f"        exit {info_base_rc}\n"
        "    fi\n"
        f"    printf '%s\\n' {base_str}\n"
        "    exit 0\n"
        "fi\n"
        'if [ "${1:-}" = "shell.bash" ] && [ "${2:-}" = "hook" ]; then\n'
        f"    if [ {hook_rc} -ne 0 ]; then\n"
        f"        exit {hook_rc}\n"
        "    fi\n"
        f"{hook_block}"
        "    exit 0\n"
        "fi\n"
        'if [ "${1:-}" = "activate" ]; then\n'
        "    echo \"CondaError: Run 'conda init' before 'conda activate'\" >&2\n"
        "    exit 1\n"
        "fi\n"
        'if [ "${1:-}" = "tos" ] || [ "${1:-}" = "create" ]; then\n'
        "    exit 0\n"
        "fi\n"
        'if [ "${1:-}" = "env" ] && [ "${2:-}" = "list" ]; then\n'
        '    cat "$CONDA_ENV_LIST_FILE"\n'
        "    exit 0\n"
        "fi\n"
        "exit 1\n"
    )
    _write_executable(bin_path, script)


@unittest.skipUnless(os.name == "posix" and Path(BASH).exists(), "POSIX bash required")
class SetupCondaInitTests(unittest.TestCase):
    """Verify conda discovery, shell hook initialization, and end-to-end setup."""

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

    def _prepare_fixture(
        self,
        root: Path,
        *,
        redirect_opt: bool = False,
        env_listing: str | None = None,
        extra_path: list[Path] | None = None,
        conda_exe: str | None = None,
        unset_home: bool = False,
        conda_env_name: str | None = None,
    ) -> tuple[Path, Path, Path, dict[str, str]]:
        runner = root / "runner"
        (runner / "scripts").mkdir(parents=True)
        script_text = SETUP.read_text(encoding="utf-8").replace("\r\n", "\n")
        fake_opt = root / "fake-opt"
        fake_opt.mkdir(exist_ok=True)
        if redirect_opt:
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
        conda_log = root / "conda.log"
        install_log = root / "install.log"
        env_list_file = root / "conda-envs.txt"
        env_list_file.write_text(
            env_listing
            if env_listing is not None
            else "# conda environments:\nbase   /opt/conda\n",
            encoding="utf-8",
        )

        path_parts = [str(p) for p in (extra_path or [])] + [str(safe_bin)]
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in _CONDA_ENV_VARS_TO_STRIP and not k.startswith("BASH_FUNC_conda")
        }
        env.update(
            {
                "PATH": os.pathsep.join(path_parts),
                "HARBOR_URL": str(self._harbor_origin),
                "DATASET_URL": str(self._dataset_origin),
                "HARBOR_REF": "selected",
                "DATASET_REF": "selected",
                "GIT_TERMINAL_PROMPT": "0",
                "CONDA_TEST_LOG": str(conda_log),
                "CONDA_ENV_LIST_FILE": str(env_list_file),
                "FAKE_PY312_BIN": str(py312_bin),
                "SETUP_INSTALL_LOG": str(install_log),
            }
        )
        if unset_home:
            env.pop("HOME", None)
        else:
            env["HOME"] = str(home)
        if conda_exe is not None:
            env["CONDA_EXE"] = conda_exe
        if conda_env_name is not None:
            env["CONDA_ENV_NAME"] = conda_env_name

        return setup_copy, conda_log, install_log, env

    def _run_setup(
        self, setup_copy: Path, env: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [BASH, str(setup_copy)],
            env=env,
            text=True,
            capture_output=True,
            timeout=20,
            check=False,
        )

    def _assert_setup_succeeded(
        self,
        result: subprocess.CompletedProcess[str],
        install_log: Path,
        setup_copy: Path,
    ) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(install_log.exists(), result.stdout + result.stderr)
        self.assertEqual(
            install_log.read_text(encoding="utf-8").splitlines(),
            ["-m", "pip", "install", "-e", str(setup_copy.parent.parent / "harbor")],
        )

    def test_path_conda_uses_info_base_conda_sh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prefix = root / "custom-opt-conda"
            _write_fake_conda_sh(prefix, "path-info-base")
            _write_fake_conda_bin(prefix / "bin" / "conda", base_dir=prefix)
            setup_copy, conda_log, install_log, env = self._prepare_fixture(
                root, extra_path=[prefix / "bin"]
            )

            result = self._run_setup(setup_copy, env)
            self._assert_setup_succeeded(result, install_log, setup_copy)
            log = conda_log.read_text(encoding="utf-8")
            self.assertIn("init:path-info-base", log)
            self.assertIn("fn:path-info-base:activate terminal-runner-py312", log)

    def test_path_conda_falls_back_to_shell_bash_hook(self) -> None:
        for case, info_rc in (("missing-conda-sh", 0), ("info-base-fails", 1)):
            with self.subTest(case=case):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    prefix = root / "miniforge-hook"
                    _write_fake_conda_bin(
                        prefix / "bin" / "conda",
                        base_dir=prefix,
                        info_base_rc=info_rc,
                        hook_tag=f"hook-{case}",
                    )
                    setup_copy, conda_log, install_log, env = self._prepare_fixture(
                        root, extra_path=[prefix / "bin"]
                    )

                    result = self._run_setup(setup_copy, env)
                    self._assert_setup_succeeded(result, install_log, setup_copy)
                    log = conda_log.read_text(encoding="utf-8")
                    self.assertIn(f"init:hook-{case}", log)
                    self.assertIn(
                        f"fn:hook-{case}:activate terminal-runner-py312", log
                    )

    def test_conda_exe_initializes_when_conda_not_on_path(self) -> None:
        for mode in ("conda-sh", "hook"):
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    prefix = root / "hpc-conda"
                    if mode == "conda-sh":
                        _write_fake_conda_sh(prefix, "conda-exe-sh")
                        _write_fake_conda_bin(
                            prefix / "bin" / "conda", base_dir=prefix
                        )
                    else:
                        _write_fake_conda_bin(
                            prefix / "bin" / "conda",
                            base_dir=prefix,
                            info_base_rc=1,
                            hook_tag="conda-exe-hook",
                        )
                    setup_copy, conda_log, install_log, env = self._prepare_fixture(
                        root,
                        redirect_opt=True,
                        conda_exe=str(prefix / "bin" / "conda"),
                    )

                    result = self._run_setup(setup_copy, env)
                    self._assert_setup_succeeded(result, install_log, setup_copy)
                    log = conda_log.read_text(encoding="utf-8")
                    expected = "conda-exe-sh" if mode == "conda-sh" else "conda-exe-hook"
                    self.assertIn(f"init:{expected}", log)
                    self.assertIn(f"fn:{expected}:activate terminal-runner-py312", log)

    def test_home_miniforge3_and_mambaforge_discovered_without_path(self) -> None:
        for distro in ("miniforge3", "mambaforge"):
            with self.subTest(distro=distro):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    setup_copy, conda_log, install_log, env = self._prepare_fixture(
                        root, redirect_opt=True
                    )
                    _write_fake_conda_sh(root / "home" / distro, f"home-{distro}")

                    result = self._run_setup(setup_copy, env)
                    self._assert_setup_succeeded(result, install_log, setup_copy)
                    log = conda_log.read_text(encoding="utf-8")
                    self.assertIn(f"init:home-{distro}", log)
                    self.assertIn(
                        f"fn:home-{distro}:activate terminal-runner-py312", log
                    )

    def test_opt_conda_miniforge_mambaforge_discovered_without_path(self) -> None:
        cases = (
            ("conda", "sh"),
            ("conda", "bin-hook"),
            ("miniforge3", "sh"),
            ("mambaforge", "sh"),
        )
        for distro, layout in cases:
            with self.subTest(distro=distro, layout=layout):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    setup_copy, conda_log, install_log, env = self._prepare_fixture(
                        root, redirect_opt=True
                    )
                    prefix = root / "fake-opt" / distro
                    tag = f"opt-{distro}-{layout}"
                    if layout == "sh":
                        _write_fake_conda_sh(prefix, tag)
                    else:
                        _write_fake_conda_bin(
                            prefix / "bin" / "conda",
                            base_dir=prefix,
                            info_base_rc=1,
                            hook_tag=tag,
                        )

                    result = self._run_setup(setup_copy, env)
                    self._assert_setup_succeeded(result, install_log, setup_copy)
                    log = conda_log.read_text(encoding="utf-8")
                    self.assertIn(f"init:{tag}", log)
                    self.assertIn(f"fn:{tag}:activate terminal-runner-py312", log)

    def test_active_path_conda_takes_precedence_over_home_miniconda3(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            active_prefix = root / "active-miniforge"
            _write_fake_conda_sh(active_prefix, "active-path")
            _write_fake_conda_bin(active_prefix / "bin" / "conda", base_dir=active_prefix)
            setup_copy, conda_log, install_log, env = self._prepare_fixture(
                root, redirect_opt=True, extra_path=[active_prefix / "bin"]
            )
            _write_fake_conda_sh(root / "home" / "miniconda3", "stale-home-miniconda3")

            result = self._run_setup(setup_copy, env)
            self._assert_setup_succeeded(result, install_log, setup_copy)
            log = conda_log.read_text(encoding="utf-8")
            self.assertIn("init:active-path", log)
            self.assertNotIn("stale-home-miniconda3", log)

    def test_exported_conda_function_takes_precedence_over_home_miniconda3(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            setup_copy, conda_log, install_log, env = self._prepare_fixture(
                root, redirect_opt=True
            )
            _write_fake_conda_sh(root / "home" / "miniconda3", "stale-home-miniconda3")

            wrapper = (
                _conda_function_body("exported-fn")
                + "export -f conda\n"
                + f'exec {shlex.quote(BASH)} {shlex.quote(str(setup_copy))}\n'
            )
            result = subprocess.run(
                [BASH, "-c", wrapper],
                env=env,
                text=True,
                capture_output=True,
                timeout=20,
                check=False,
            )
            self._assert_setup_succeeded(result, install_log, setup_copy)
            log = conda_log.read_text(encoding="utf-8")
            self.assertIn("fn:exported-fn:activate terminal-runner-py312", log)
            self.assertNotIn("stale-home-miniconda3", log)

    def test_unset_home_does_not_crash_under_nounset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prefix = root / "container-conda"
            _write_fake_conda_sh(prefix, "unset-home")
            _write_fake_conda_bin(prefix / "bin" / "conda", base_dir=prefix)
            setup_copy, conda_log, install_log, env = self._prepare_fixture(
                root,
                redirect_opt=True,
                extra_path=[prefix / "bin"],
                unset_home=True,
            )

            result = self._run_setup(setup_copy, env)
            self._assert_setup_succeeded(result, install_log, setup_copy)
            self.assertIn("init:unset-home", conda_log.read_text(encoding="utf-8"))

    def test_conda_sh_with_unset_variable_does_not_abort_setup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prefix = root / "legacy-conda"
            _write_fake_conda_sh(prefix, "legacy-nounset", reference_unset_var=True)
            _write_fake_conda_bin(prefix / "bin" / "conda", base_dir=prefix)
            setup_copy, conda_log, install_log, env = self._prepare_fixture(
                root, redirect_opt=True, extra_path=[prefix / "bin"]
            )
            env.pop("PS1", None)

            result = self._run_setup(setup_copy, env)
            self._assert_setup_succeeded(result, install_log, setup_copy)
            self.assertIn("init:legacy-nounset", conda_log.read_text(encoding="utf-8"))

    def test_uninitializable_bare_conda_binary_fails_init_before_env_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prefix = root / "broken-conda"
            _write_fake_conda_bin(
                prefix / "bin" / "conda",
                base_dir=prefix,
                info_base_rc=1,
                hook_rc=1,
            )
            setup_copy, conda_log, install_log, env = self._prepare_fixture(
                root, redirect_opt=True, extra_path=[prefix / "bin"]
            )

            result = self._run_setup(setup_copy, env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Python >= 3.12 is required", result.stderr)
            self.assertIn("conda not found", result.stderr)
            self.assertFalse(install_log.exists())
            log = conda_log.read_text(encoding="utf-8") if conda_log.exists() else ""
            self.assertNotIn("bin:env list", log)
            self.assertNotIn("bin:create", log)
            self.assertNotIn("bin:activate", log)

    def test_conda_init_with_spaces_in_base_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prefix = root / "my conda base"
            _write_fake_conda_sh(prefix, "spaced-base")
            _write_fake_conda_bin(prefix / "bin" / "conda", base_dir=prefix)
            setup_copy, conda_log, install_log, env = self._prepare_fixture(
                root, redirect_opt=True, extra_path=[prefix / "bin"]
            )

            result = self._run_setup(setup_copy, env)
            self._assert_setup_succeeded(result, install_log, setup_copy)
            self.assertIn("init:spaced-base", conda_log.read_text(encoding="utf-8"))

    def test_end_to_end_env_lookup_active_star_literal_dot_and_large_listing(self) -> None:
        large_tail = "\n".join(
            f"other-env-{idx:04d}   /opt/conda/envs/other-env-{idx:04d}"
            for idx in range(3000)
        )
        cases = (
            (
                "literal-dot-does-not-match-tb-200",
                "# conda environments:\ntb-200   /opt/conda/envs/tb-200\n",
                True,
            ),
            (
                "active-star-and-large-listing",
                f"# conda environments:\ntb-2.0  *  /opt/conda/envs/tb-2.0\n{large_tail}\n",
                False,
            ),
            (
                "tab-separated-listing",
                "# conda environments:\ntb-2.0\t/opt/conda/envs/tb-2.0\n",
                False,
            ),
        )
        for case_name, listing, expect_create in cases:
            with self.subTest(case=case_name):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    prefix = root / "opt-conda"
                    _write_fake_conda_sh(prefix, "e2e-conda")
                    _write_fake_conda_bin(prefix / "bin" / "conda", base_dir=prefix)
                    setup_copy, conda_log, install_log, env = self._prepare_fixture(
                        root,
                        redirect_opt=True,
                        extra_path=[prefix / "bin"],
                        env_listing=listing,
                        conda_env_name="tb-2.0",
                    )

                    result = self._run_setup(setup_copy, env)
                    self._assert_setup_succeeded(result, install_log, setup_copy)
                    log = conda_log.read_text(encoding="utf-8")
                    if expect_create:
                        self.assertIn("fn:e2e-conda:create -y -n tb-2.0 python=3.12", log)
                    else:
                        self.assertNotIn("create -y -n tb-2.0", log)
                    self.assertIn("fn:e2e-conda:activate tb-2.0", log)


if __name__ == "__main__":
    unittest.main()
