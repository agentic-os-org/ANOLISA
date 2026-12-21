#!/usr/bin/env python3
"""Regression tests for lone Unicode surrogate rejection and OSError handling in install-qwenpaw setup.sh."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SKILL_DIR = Path(__file__).resolve().parents[1] / "ai" / "install-qwenpaw"


def _create_stubs(stub_dir: Path) -> None:
    stub_dir.mkdir(parents=True, exist_ok=True)
    for name, body in (
        ("uv", "echo 'uv 0.6.0-stub'"),
        ("sleep", "exit 0"),
        ("curl", "printf '200'"),
        ("qwenpaw", "[ \"${1:-}\" = \"--version\" ] && echo 'qwenpaw 0.1.0-stub'\nexit 0"),
    ):
        path = stub_dir / name
        path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
        path.chmod(0o755)


def _seed_existing_configs(home: Path) -> dict[Path, bytes]:
    providers = home / ".qwenpaw.secret" / "providers"
    seeded = {
        home / ".qwenpaw" / "config.json": b'{"channels": {"dingtalk": {"client_id": "prev-client"}}}\n',
        providers / "builtin" / "dashscope.json": b'{"api_key": "sk-prev"}\n',
        providers / "active_model.json": b'{"model": "prev-model"}\n',
    }
    for path, content in seeded.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(0o600)
    return seeded


@unittest.skipUnless(os.name == "posix", "POSIX bash is required")
class QwenPawUnicodeSurrogatesTestCase(unittest.TestCase):
    def _run_setup_bytes(
        self, script: Path, home_dir: Path, stub_dir: Path, args: list[bytes | str], extra_env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        env = {"HOME": str(home_dir), "PATH": f"{stub_dir}:/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
        if extra_env:
            env.update(extra_env)
        return subprocess.run(["bash", str(script), *args], env=env, capture_output=True, timeout=30)

    def _assert_clean_failure(self, res: subprocess.CompletedProcess[bytes], seeded: dict[Path, bytes]) -> str:
        stderr = res.stderr.decode("utf-8", "replace")
        self.assertTrue(res.returncode != 0 and "Traceback (most recent call last)" not in stderr and "UnicodeEncodeError" not in stderr, msg=stderr)
        for path, original in seeded.items():
            self.assertEqual((path.read_bytes(), stat.S_IMODE(path.stat().st_mode), list(path.parent.glob(f".{path.name}.*"))), (original, 0o600, []))
        return stderr

    def test_rejects_non_utf8_cli_bytes_across_all_positional_arguments(self) -> None:
        cases = (
            ([b"sk-\xff", b"ding-id", b"ding-sec", b"qwen3-max"], "dashscope.json", "api_key"),
            ([b"sk-test", b"ding\x80id", b"ding-sec", b"qwen3-max"], "config.json.example", "channels.dingtalk.client_id"),
            ([b"sk-test", b"ding-id", b"sec\xfeval", b"qwen3-max"], "config.json.example", "channels.dingtalk.client_secret"),
            ([b"sk-test", b"ding-id", b"ding-sec", b"qwen\xc3"], "active_model.json", "model"),
        )
        for args, template_name, field_path in cases:
            with self.subTest(field=field_path), tempfile.TemporaryDirectory() as td:
                home, stubs = Path(td) / "home", Path(td) / "stubs"
                seeded = _seed_existing_configs(home)
                _create_stubs(stubs)
                stderr = self._assert_clean_failure(self._run_setup_bytes(SKILL_DIR / "scripts" / "setup.sh", home, stubs, args), seeded)
                self.assertTrue(template_name in stderr and field_path in stderr and "UTF-8 surrogate" in stderr, msg=stderr)

    def test_rejects_lone_surrogates_in_template_values_lists_and_keys(self) -> None:
        cases = (
            ("string-value", '{"api_key": "", "note": "\\ud800"}\n', "note"),
            ("nested-list", '{"api_key": "", "nested": ["ok", "\\udfff"]}\n', "nested[1]"),
            ("reversed-pair", '{"api_key": "", "pair": "\\udc00\\ud800"}\n', "pair"),
            ("dict-key", '{"api_key": "", "meta": {"\\ud83d": "bad"}}\n', "in key at meta"),
        )
        for label, payload, expected_loc in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                skill_copy, home, stubs = Path(td) / "install-qwenpaw", Path(td) / "home", Path(td) / "stubs"
                shutil.copytree(SKILL_DIR, skill_copy)
                (skill_copy / "reference" / "dashscope.json").write_text(payload, encoding="utf-8")
                seeded = _seed_existing_configs(home)
                _create_stubs(stubs)
                stderr = self._assert_clean_failure(self._run_setup_bytes(skill_copy / "scripts" / "setup.sh", home, stubs, ["sk-test", "ding-id", "ding-sec", "qwen3-max"]), seeded)
                self.assertTrue("dashscope.json" in stderr and expected_loc in stderr, msg=stderr)

    def test_iterative_validator_handles_deep_nesting_and_valid_astral_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            skill_copy, home, stubs = Path(td) / "install-qwenpaw", Path(td) / "home", Path(td) / "stubs"
            shutil.copytree(SKILL_DIR, skill_copy)
            (skill_copy / "reference" / "active_model.json").write_text('{"model": "", "deep": ' + "[" * 250 + '"\\ud800"' + "]" * 250 + "}\n", encoding="utf-8")
            seeded = _seed_existing_configs(home)
            _create_stubs(stubs)
            stderr = self._assert_clean_failure(self._run_setup_bytes(skill_copy / "scripts" / "setup.sh", home, stubs, ["sk-test", "ding-id", "ding-sec", "qwen3-max"]), seeded)
            self.assertTrue("active_model.json" in stderr and "RecursionError" not in stderr, msg=stderr)
            (skill_copy / "reference" / "active_model.json").write_text('{"model": "", "badge": "\\ud83d\\ude80"}\n', encoding="utf-8")
            ok = self._run_setup_bytes(skill_copy / "scripts" / "setup.sh", home, stubs, ["sk-test", "ding-中文", "秘钥🔐", "模型-🚀"])
            self.assertEqual(ok.returncode, 0, msg=(ok.stdout + ok.stderr).decode("utf-8", "replace"))
            active = json.loads((home / ".qwenpaw.secret" / "providers" / "active_model.json").read_text(encoding="utf-8"))
            self.assertEqual((active["model"], active["badge"]), ("模型-🚀", "\U0001f680"))

    def test_oserror_on_template_open_and_os_replace_emits_clean_diagnostic_without_leaks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp, stubs = Path(td), Path(td) / "stubs"
            _create_stubs(stubs)
            hook_open, home_open = tmp / "hook_open", tmp / "home_open"
            hook_open.mkdir()
            seeded = _seed_existing_configs(home_open)
            (hook_open / "sitecustomize.py").write_text(
                "import errno\nfrom pathlib import Path\n_o = Path.open\n"
                "Path.open = lambda self, *a, **kw: (_ for _ in ()).throw(PermissionError(errno.EACCES, 'simulated template read denied', str(self))) if self.name == 'dashscope.json' else _o(self, *a, **kw)\n",
                encoding="utf-8",
            )
            stderr = self._assert_clean_failure(self._run_setup_bytes(SKILL_DIR / "scripts" / "setup.sh", home_open, stubs, ["sk-test", "ding-id", "ding-sec"], {"PYTHONPATH": str(hook_open)}), seeded)
            self.assertTrue("dashscope.json" in stderr and "simulated template read denied" in stderr, msg=stderr)

            hook_rep, home_rep = tmp / "hook_rep", tmp / "home_rep"
            hook_rep.mkdir()
            _seed_existing_configs(home_rep)
            (hook_rep / "sitecustomize.py").write_text(
                "import errno, os\n_o = os.replace\n"
                "os.replace = lambda s, d, *a, **kw: (_ for _ in ()).throw(OSError(errno.EIO, 'simulated atomic replace failure', str(d))) if str(d).endswith('active_model.json') else _o(s, d, *a, **kw)\n",
                encoding="utf-8",
            )
            res_rep = self._run_setup_bytes(SKILL_DIR / "scripts" / "setup.sh", home_rep, stubs, ["sk-test", "ding-id", "ding-sec"], {"PYTHONPATH": str(hook_rep)})
            rep_err = res_rep.stderr.decode("utf-8", "replace")
            self.assertTrue(res_rep.returncode != 0 and "Traceback (most recent call last)" not in rep_err and "active_model.json" in rep_err and "simulated atomic replace failure" in rep_err, msg=rep_err)
            providers = home_rep / ".qwenpaw.secret" / "providers"
            self.assertEqual(list((home_rep / ".qwenpaw").glob(".config.json.*")) + list((providers / "builtin").glob(".dashscope.json.*")) + list(providers.glob(".active_model.json.*")), [])
            if os.geteuid() != 0:
                skill_ro, home_ro = tmp / "skill_ro", tmp / "home_ro"
                shutil.copytree(SKILL_DIR, skill_ro)
                tpl_ro = skill_ro / "reference" / "dashscope.json"
                tpl_ro.chmod(0o000)
                try:
                    seeded_ro = _seed_existing_configs(home_ro)
                    self.assertIn("dashscope.json", self._assert_clean_failure(self._run_setup_bytes(skill_ro / "scripts" / "setup.sh", home_ro, stubs, ["sk-test", "ding-id", "ding-sec"]), seeded_ro))
                finally:
                    tpl_ro.chmod(0o644)

    def test_validation_failure_in_later_template_creates_zero_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            skill_copy, home, stubs, hook = tmp / "install-qwenpaw", tmp / "home", tmp / "stubs", tmp / "hook"
            shutil.copytree(SKILL_DIR, skill_copy)
            hook.mkdir()
            (skill_copy / "reference" / "active_model.json").write_text('{"model": "", "bad": "\\ud800"}\n', encoding="utf-8")
            seeded = _seed_existing_configs(home)
            _create_stubs(stubs)
            (hook / "sitecustomize.py").write_text(
                "import tempfile\n"
                "def _forbid(*a, **kw): raise AssertionError('NamedTemporaryFile must not be called before all templates validate')\n"
                "tempfile.NamedTemporaryFile = _forbid\n",
                encoding="utf-8",
            )
            stderr = self._assert_clean_failure(
                self._run_setup_bytes(skill_copy / "scripts" / "setup.sh", home, stubs, ["sk-test", "ding-id", "ding-sec", "qwen3-max"], {"PYTHONPATH": str(hook)}),
                seeded,
            )
            self.assertTrue("active_model.json" in stderr and "UTF-8 surrogate" in stderr and "AssertionError" not in stderr, msg=stderr)

    def test_cleanup_unlink_failure_reports_leftover_temp_path_on_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home, stubs, hook = tmp / "home", tmp / "stubs", tmp / "hook"
            hook.mkdir()
            _seed_existing_configs(home)
            _create_stubs(stubs)
            (hook / "sitecustomize.py").write_text(
                "import errno, os\n_r, _u = os.replace, os.unlink\n"
                "os.replace = lambda s, d, *a, **kw: (_ for _ in ()).throw(OSError(errno.EIO, 'simulated replace failure', str(d))) if str(d).endswith('active_model.json') else _r(s, d, *a, **kw)\n"
                "os.unlink = lambda p, *a, **kw: (_ for _ in ()).throw(PermissionError(errno.EACCES, 'simulated unlink denied', str(p))) if '.active_model.json.' in str(p) else _u(p, *a, **kw)\n",
                encoding="utf-8",
            )
            res = self._run_setup_bytes(SKILL_DIR / "scripts" / "setup.sh", home, stubs, ["sk-test", "ding-id", "ding-sec"], {"PYTHONPATH": str(hook)})
            stderr = res.stderr.decode("utf-8", "replace")
            self.assertTrue(res.returncode != 0 and "Traceback (most recent call last)" not in stderr, msg=stderr)
            leftovers = list((home / ".qwenpaw.secret" / "providers").glob(".active_model.json.*"))
            self.assertEqual(len(leftovers), 1, msg=stderr)
            self.assertTrue(str(leftovers[0]) in stderr and "simulated unlink denied" in stderr and "清理临时配置文件失败" in stderr, msg=stderr)


if __name__ == "__main__":
    unittest.main()
