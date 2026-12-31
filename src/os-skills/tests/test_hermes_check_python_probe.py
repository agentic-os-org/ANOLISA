# SPDX-License-Identifier: Apache-2.0
"""Verify check_python() probes candidate interpreters before trusting or completing installation."""

from __future__ import annotations

import os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
LOG_STUBS = 'set -e\nlog_info() { printf "INFO: %s\\n" "$*"; }; log_warn() { printf "WARN: %s\\n" "$*"; }\nlog_success() { printf "SUCCESS: %s\\n" "$*"; }; log_error() { printf "ERROR: %s\\n" "$*"; }\n'


def _write_exec(path: Path, body: str, mode: int = 0o755) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True); path.write_text("#!/bin/sh\n" + body, encoding="utf-8"); path.chmod(mode); return path


def _populate_bin(bindir: Path, tools: tuple[str, ...] = ("sh", "cp", "chmod")) -> None:
    bindir.mkdir(parents=True, exist_ok=True)
    for tool in tools:
        resolved = shutil.which(tool)
        if resolved and not (bindir / tool).exists(): (bindir / tool).symlink_to(resolved)


def _extract_check_python() -> str:
    source = SCRIPT.read_text(encoding="utf-8")
    start = source.index("check_python() {")
    return source[start : source.index("\n}", start) + 2]


@unittest.skipUnless(os.name == "posix" and Path("/bin/bash").is_file(), "POSIX bash required")
class HermesCheckPythonProbeTest(unittest.TestCase):
    def _run_uv(self, *, pre_out: str, pre_rc: int = 0, inst_rc: int = 0, post_out: str = "", post_rc: int = 0, pre_body: str | None = None, post_body: str | None = None, pre_mode: int = 0o755, post_mode: int = 0o755, pre_dir: bool = False, post_dir: bool = False) -> tuple[subprocess.CompletedProcess[str], dict[str, str], Path]:
        check_python_fn = _extract_check_python()
        with tempfile.TemporaryDirectory(prefix="hermes-check-py-") as directory:
            root, home, bindir = Path(directory), Path(directory) / "home", Path(directory) / "bin"
            home.mkdir(parents=True, exist_ok=True); _populate_bin(bindir)
            pre_path, post_path = home / "pre runtime" / "python3.11", home / "installed runtime" / "python3.11"
            if pre_dir: pre_path.mkdir(parents=True, exist_ok=True)
            elif pre_body is not None: _write_exec(pre_path, pre_body, pre_mode)
            if post_dir: post_path.mkdir(parents=True, exist_ok=True)
            elif post_body is not None: _write_exec(post_path, post_body, post_mode)
            flag, install_log = root / "uv-installed", root / "uv-install-calls"
            fmt = lambda s: s.replace("{PRE}", str(pre_path)).replace("{POST}", str(post_path))
            uv_bin = _write_exec(bindir / "uv", f'if [ "$1" = "python" ] && [ "$2" = "find" ]; then\n  if [ -f "{flag}" ]; then printf "%b" "{fmt(post_out)}"; exit {post_rc}; fi\n  printf "%b" "{fmt(pre_out)}"; exit {pre_rc}\nfi\nif [ "$1" = "python" ] && [ "$2" = "install" ]; then echo "$*" >> "{install_log}"; [ {inst_rc} -eq 0 ] && : > "{flag}"; exit {inst_rc}; fi\nexit 90\n')
            harness = f'{LOG_STUBS}{check_python_fn}\ncheck_python\nprintf "STATE:PYTHON_PATH=%s\\nSTATE:PYTHON_FOUND_VERSION=%s\\n" "${{PYTHON_PATH:-}}" "${{PYTHON_FOUND_VERSION:-}}"\n'
            res = subprocess.run(["/bin/bash", "-c", harness], cwd=root, env={"HOME": str(home), "PATH": str(bindir), "DISTRO": "ubuntu", "PYTHON_VERSION": "3.11", "UV_CMD": str(uv_bin), "LC_ALL": "C"}, capture_output=True, text=True, timeout=10, check=False)
            state = dict(line[6:].split("=", 1) for line in res.stdout.splitlines() if line.startswith("STATE:"))
            state["INSTALL_CALLS"] = str(len(install_log.read_text(encoding="utf-8").splitlines())) if install_log.exists() else "0"
            return res, state, post_path

    def test_unusable_preexisting_candidate_warns_and_falls_through_to_uv_install(self) -> None:
        good_py = 'printf "  Python 3.11.12  \\r\\n"\n'
        for label, pre_out, pre_body, pre_mode, is_dir in (("broken_exit_127", "{PRE}\\n", 'echo "libpython3.11.so: missing" >&2\nexit 127\n', 0o755, False), ("empty_stdout", "{PRE}\\n", "exit 0\n", 0o755, False), ("whitespace_stdout", "{PRE}\\r\\n", 'printf "   \\t\\r\\n"\nexit 0\n', 0o755, False), ("directory_candidate", "{PRE}\\n", None, 0o755, True), ("non_executable_file", "{PRE}\\n", 'echo "Python 3.11.9"\n', 0o644, False), ("missing_path", "{PRE}-missing\\n", None, 0o755, False), ("blank_find_stdout", "   \\t\\r\\n", None, 0o755, False)):
            with self.subTest(case=label):
                res, state, post_path = self._run_uv(pre_out=pre_out, post_out="  {POST}  \\r\\nextra\\n", pre_body=pre_body, post_body=good_py, pre_mode=pre_mode, pre_dir=is_dir)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("WARN:", res.stdout); self.assertIn("SUCCESS: Python installed: Python 3.11.12", res.stdout)
                self.assertEqual((state.get("INSTALL_CALLS"), state.get("PYTHON_PATH"), state.get("PYTHON_FOUND_VERSION")), ("1", str(post_path), "Python 3.11.12"))

    def test_post_install_probe_failures_emit_error_and_manual_guidance(self) -> None:
        for label, inst_rc, post_out, post_rc, post_body, post_mode, is_dir, expected_err in (("find_fails", 0, "", 1, None, 0o755, False, "no usable interpreter could be executed"), ("find_returns_dir", 0, "{POST}\\n", 0, None, 0o755, True, "no usable interpreter could be executed"), ("find_returns_non_exec", 0, "{POST}\\n", 0, 'echo "Python 3.11.12"\n', 0o644, False, "no usable interpreter could be executed"), ("version_fails", 0, "{POST}\\n", 0, 'echo "Exec format error" >&2\nexit 126\n', 0o755, False, "no usable interpreter could be executed"), ("version_empty", 0, "{POST}\\n", 0, 'printf "  \\r\\n"\nexit 0\n', 0o755, False, "no usable interpreter could be executed"), ("uv_install_fails", 1, "", 1, None, 0o755, False, "Failed to install Python 3.11")):
            with self.subTest(case=label):
                res, state, _ = self._run_uv(pre_out="", pre_rc=1, inst_rc=inst_rc, post_out=post_out, post_rc=post_rc, post_body=post_body, post_mode=post_mode, post_dir=is_dir)
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertIn("ERROR:", res.stdout); self.assertIn(expected_err, res.stdout)
                self.assertIn("uv python install 3.11", res.stdout); self.assertNotIn("SUCCESS: Python", res.stdout)
                self.assertEqual((state.get("INSTALL_CALLS"), state.get("PYTHON_PATH")), ("1", None))

    def test_uv_candidate_must_run_code_before_and_after_install(self) -> None:
        # CPython can print its version without initializing the standard library.
        version_only = (
            'if [ "$1" = "--version" ]; then echo "Python 3.11.9"; exit 0; fi\n'
            'echo "No module named encodings" >&2\nexit 1\n'
        )
        working = (
            'if [ "$1" = "--version" ]; then echo "Python 3.11.12"; exit 0; fi\n'
            '[ "$1" = "-c" ] || exit 91\n'
        )
        for recovered in (True, False):
            with self.subTest(recovered=recovered):
                result, state, installed = self._run_uv(
                    pre_out="{PRE}\\n",
                    post_out="{POST}\\n",
                    pre_body=version_only,
                    post_body=working if recovered else version_only,
                )
                self.assertEqual(state["INSTALL_CALLS"], "1", result.stdout)
                if recovered:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(state["PYTHON_PATH"], str(installed))
                else:
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertNotIn("PYTHON_PATH", state)
                    self.assertIn("no usable interpreter", result.stdout)

    def test_healthy_preexisting_python_succeeds_without_invoking_uv_install(self) -> None:
        for label, find_out, ver_out, expected_ver in (("standard", "{PRE}\\n", 'echo "Python 3.11.9"\n', "Python 3.11.9"), ("padded_crlf_multiline", "  {PRE}  \\r\\nignored\\n", 'printf "  Python 3.11.11 \\r\\nextra\\n"\n', "Python 3.11.11")):
            with self.subTest(case=label):
                res, state, _ = self._run_uv(pre_out=find_out, pre_body=ver_out)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn(f"SUCCESS: Python found: {expected_ver}", res.stdout); self.assertNotIn("WARN:", res.stdout)
                self.assertEqual((state.get("INSTALL_CALLS"), state.get("PYTHON_FOUND_VERSION")), ("0", expected_ver))
                self.assertTrue(state.get("PYTHON_PATH", "").endswith("pre runtime/python3.11"))

    def test_termux_pre_and_post_pkg_probe_behavior(self) -> None:
        check_python_fn = _extract_check_python()
        good_py, old_py = 'if [ "$1" = "-c" ]; then exit 0; fi\nprintf "  Python 3.12.7  \\r\\n"\n', 'if [ "$1" = "-c" ]; then exit 1; fi\necho "Python 3.10.14"\n'
        empty_py, broken_py = 'if [ "$1" = "-c" ]; then exit 0; fi\nprintf "  \\r\\n"\n', 'if [ "$1" = "-c" ]; then exit 0; fi\nexit 127\n'
        for label, pre_py, post_py, pkg_rc, exp_rc, exp_calls, exp_msg in (("pre_healthy_skips_pkg", good_py, None, 0, 0, "0", "SUCCESS: Python found: Python 3.12.7"), ("pre_old_installs_good", old_py, good_py, 0, 0, "1", "SUCCESS: Python installed: Python 3.12.7"), ("pre_empty_ver_installs_good", empty_py, good_py, 0, 0, "1", "SUCCESS: Python installed: Python 3.12.7"), ("post_old_python_errors", None, old_py, 0, 1, "1", "ERROR: Python installation via pkg did not produce a usable Python 3.11+ binary"), ("post_empty_version_errors", None, empty_py, 0, 1, "1", "ERROR: Python installation via pkg did not produce a usable Python 3.11+ binary"), ("post_broken_version_errors", None, broken_py, 0, 1, "1", "ERROR: Python installation via pkg did not produce a usable Python 3.11+ binary"), ("post_missing_python_errors", None, None, 0, 1, "1", "ERROR: Python installation via pkg did not produce a usable Python 3.11+ binary"), ("pkg_install_failure_errors", None, None, 1, 1, "1", "ERROR: Failed to install Python via pkg")):
            with self.subTest(case=label), tempfile.TemporaryDirectory(prefix="hermes-termux-py-") as directory:
                root, bindir, payload, pkg_log = Path(directory), Path(directory) / "bin", Path(directory) / "post-py", Path(directory) / "pkg-calls"
                _populate_bin(bindir)
                if pre_py is not None: _write_exec(bindir / "python", pre_py)
                if post_py is not None: _write_exec(payload, post_py)
                _write_exec(bindir / "pkg", f'echo "$*" >> "{pkg_log}"\n' + (f'if [ {pkg_rc} -eq 0 ]; then cp "{payload}" "{bindir}/python"; chmod 755 "{bindir}/python"; fi\n' if post_py else "") + f"exit {pkg_rc}\n")
                res = subprocess.run(["/bin/bash", "-c", f"{LOG_STUBS}{check_python_fn}\ncheck_python\n"], cwd=root, env={"HOME": str(root), "PATH": str(bindir), "DISTRO": "termux", "PYTHON_VERSION": "3.11", "LC_ALL": "C"}, capture_output=True, text=True, timeout=10, check=False)
                self.assertEqual(res.returncode, exp_rc, res.stdout + res.stderr); self.assertIn(exp_msg, res.stdout)
                self.assertEqual(str(len(pkg_log.read_text(encoding="utf-8").splitlines())) if pkg_log.exists() else "0", exp_calls)
                if exp_rc == 1: self.assertIn("pkg install python", res.stdout)

    def test_full_script_entrypoint_recovers_from_broken_python_before_check_git(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hermes-py-main-") as directory:
            root, home, bindir, flag = Path(directory), Path(directory) / "home", Path(directory) / "bin", Path(directory) / "installed"
            home.mkdir(parents=True, exist_ok=True); _populate_bin(bindir, tools=("sh",))
            for path, body in ((bindir / "uname", "echo Darwin\n"), (home / "broken-python", 'echo "bad interpreter" >&2\nexit 127\n'), (home / "fixed-python", 'echo "Python 3.11.12"\n'), (bindir / "uv", f'if [ "$1" = "--version" ]; then echo "uv 0.8.0"; exit 0; fi\nif [ "$1" = "python" ] && [ "$2" = "find" ]; then [ -f "{flag}" ] && echo "$HOME/fixed-python" || echo "$HOME/broken-python"; exit 0; fi\nif [ "$1" = "python" ] && [ "$2" = "install" ]; then : > "{flag}"; exit 0; fi\nexit 90\n')):
                _write_exec(path, body)
            bash_env = root / "bash-env"
            bash_env.write_text('set -T\ntrap \'if [[ "$BASH_COMMAND" == check_git ]]; then printf "ENTRYPOINT_STATE:PY=%s|VER=%s\\n" "$PYTHON_PATH" "$PYTHON_FOUND_VERSION"; exit 0; fi\' DEBUG\n', encoding="utf-8")
            result = subprocess.run(["/bin/bash", str(SCRIPT), "--skip-tokenless"], cwd=root, env={"BASH_ENV": str(bash_env), "HOME": str(home), "HERMES_HOME": str(home / ".hermes"), "PATH": str(bindir), "LC_ALL": "C"}, capture_output=True, text=True, timeout=10, check=False)
            combined = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, combined)
            self.assertIn("Python candidate at", combined); self.assertIn(f"ENTRYPOINT_STATE:PY={home / 'fixed-python'}|VER=Python 3.11.12", combined)


if __name__ == "__main__":
    unittest.main()
