#!/usr/bin/env python3
"""Regression tests for install-qwenpaw/scripts/setup.sh credential hardening.

Covers:
1. Special characters (`&`, `|`, `"`, `\\`, `$`, newlines) in credentials and
   model name are serialized as valid JSON verbatim instead of being corrupted
   or breaking `sed` delimiters.
2. `config.json`, `dashscope.json`, and `active_model.json` are staged
   atomically and published with owner-only `0600` permissions (including
   tightening a pre-existing world-readable `0644` `config.json`).
3. Existing config files are preserved untouched if template rendering fails
   (no `>` pre-truncation to 0 bytes).
4. `$HOME` paths containing single quotes or spaces pass step 5 JSON
   validation without syntax errors or code injection.
5. Temporary `QP_*` environment variables do not leak into the launched
   `qwenpaw app` process.
"""

import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1] / "ai" / "install-qwenpaw"
SETUP_SCRIPT = SKILL_DIR / "scripts" / "setup.sh"


def _mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _create_stubs(stub_dir: Path, env_dump_path: Path | None = None) -> None:
    stub_dir.mkdir(parents=True, exist_ok=True)
    stubs = {
        "uv": "#!/usr/bin/env bash\necho 'uv 0.6.0-stub'\n",
        "pgrep": "#!/usr/bin/env bash\nexit 1\n",
        "sleep": "#!/usr/bin/env bash\nexit 0\n",
        "curl": "#!/usr/bin/env bash\nprintf '200'\n",
    }
    if env_dump_path is not None:
        stubs["qwenpaw"] = (
            "#!/usr/bin/env bash\n"
            "if [ \"${1:-}\" = \"--version\" ]; then echo 'qwenpaw 0.1.0-stub'; exit 0; fi\n"
            f"env > '{env_dump_path}'\n"
            "exit 0\n"
        )
    else:
        stubs["qwenpaw"] = (
            "#!/usr/bin/env bash\n"
            "if [ \"${1:-}\" = \"--version\" ]; then echo 'qwenpaw 0.1.0-stub'; exit 0; fi\n"
            "exit 0\n"
        )
    for name, content in stubs.items():
        path = stub_dir / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)


@unittest.skipUnless(os.name == "posix", "POSIX bash and file modes are required")
class QwenPawSetupHardeningTestCase(unittest.TestCase):
    def _run_setup(
        self,
        home_dir: Path,
        stub_dir: Path,
        api_key: str,
        client_id: str,
        client_secret: str,
        model: str = "qwen3-max",
        script: Path = SETUP_SCRIPT,
    ) -> subprocess.CompletedProcess[str]:
        env = {
            "HOME": str(home_dir),
            "PATH": f"{stub_dir}:/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
        }
        return subprocess.run(
            ["bash", str(script), api_key, client_id, client_secret, model],
            env=env,
            capture_output=True,
            text=True,
            preexec_fn=lambda: os.umask(0o022),
            timeout=30,
        )

    def test_special_characters_in_credentials_and_model_are_preserved(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            home.mkdir()
            stubs = tmp / "stubs"
            env_dump = tmp / "qwenpaw.env"
            _create_stubs(stubs, env_dump_path=env_dump)

            api_key = r'sk-a&b|c"d\e$f'
            client_id = r'ding&id|1"2\3'
            client_secret = r'sec&ret|with"quotes\and\nbackslash'
            model = r'qwen3-max&v1|custom"tag\x'

            res = self._run_setup(home, stubs, api_key, client_id, client_secret, model)
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)

            config_path = home / ".qwenpaw" / "config.json"
            dashscope_path = home / ".qwenpaw.secret" / "providers" / "builtin" / "dashscope.json"
            active_model_path = home / ".qwenpaw.secret" / "providers" / "active_model.json"

            config = json.loads(config_path.read_text(encoding="utf-8"))
            dashscope = json.loads(dashscope_path.read_text(encoding="utf-8"))
            active_model = json.loads(active_model_path.read_text(encoding="utf-8"))

            self.assertEqual(config["channels"]["dingtalk"]["client_id"], client_id)
            self.assertEqual(config["channels"]["dingtalk"]["client_secret"], client_secret)
            self.assertEqual(dashscope["api_key"], api_key)
            self.assertEqual(active_model["model"], model)

            # All credential/config files must be owner-only 0600 under umask 022.
            self.assertEqual(_mode_of(config_path), 0o600)
            self.assertEqual(_mode_of(dashscope_path), 0o600)
            self.assertEqual(_mode_of(active_model_path), 0o600)

            # No leftover staging temp files.
            self.assertEqual(list(config_path.parent.glob(".config.json.*")), [])
            self.assertEqual(list(dashscope_path.parent.glob(".dashscope.json.*")), [])
            self.assertEqual(list(active_model_path.parent.glob(".active_model.json.*")), [])

            # Temporary QP_* env vars must not leak to the launched qwenpaw process.
            for _ in range(50):
                if env_dump.exists() and env_dump.stat().st_size > 0:
                    break
                time.sleep(0.02)
            self.assertTrue(env_dump.exists(), "stub qwenpaw should record its environment")
            leaked = env_dump.read_text(encoding="utf-8")
            self.assertNotIn("QP_DINGTALK_CLIENT_SECRET=", leaked)
            self.assertNotIn("QP_DASHSCOPE_API_KEY=", leaked)

    def test_rerun_tightens_existing_world_readable_config_permissions(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            qwenpaw_dir = home / ".qwenpaw"
            qwenpaw_dir.mkdir(parents=True)
            config_path = qwenpaw_dir / "config.json"
            config_path.write_text('{"old": true}\n', encoding="utf-8")
            config_path.chmod(0o644)

            stubs = tmp / "stubs"
            _create_stubs(stubs)

            res = self._run_setup(home, stubs, "sk-rotated", "ding-new", "sec-new")
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertEqual(_mode_of(config_path), 0o600)
            config = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(config["channels"]["dingtalk"]["client_secret"], "sec-new")

    def test_failed_template_render_does_not_truncate_existing_config(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            skill_copy = tmp / "install-qwenpaw"
            shutil.copytree(SKILL_DIR, skill_copy)
            # Corrupt the template so rendering fails; prior config must remain intact.
            (skill_copy / "reference" / "config.json.example").write_text(
                "{not valid json", encoding="utf-8"
            )

            home = tmp / "home"
            qwenpaw_dir = home / ".qwenpaw"
            qwenpaw_dir.mkdir(parents=True)
            config_path = qwenpaw_dir / "config.json"
            original = '{"existing": "keep-me"}\n'
            config_path.write_text(original, encoding="utf-8")

            stubs = tmp / "stubs"
            _create_stubs(stubs)

            res = self._run_setup(
                home,
                stubs,
                "sk-testkey",
                "ding123",
                "sec|ret",
                script=skill_copy / "scripts" / "setup.sh",
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual(config_path.read_text(encoding="utf-8"), original)
            self.assertEqual(list(qwenpaw_dir.glob(".config.json.*")), [])

    def test_late_template_failure_preserves_the_whole_config_set(self) -> None:
        for name, content in (
            ("dashscope.json", None),
            ("active_model.json", "{invalid"),
            ("active_model.json", "{}"),
        ):
            with (
                self.subTest(template=name, content=content),
                tempfile.TemporaryDirectory() as td,
            ):
                tmp = Path(td)
                skill = tmp / "install-qwenpaw"
                shutil.copytree(SKILL_DIR, skill)
                template = skill / "reference" / name
                if content is None:
                    template.unlink()
                else:
                    template.write_text(content, encoding="utf-8")

                home = tmp / "home"
                providers = home / ".qwenpaw.secret" / "providers"
                previous = {
                    home / ".qwenpaw" / "config.json": b'{"channels": {}}\n',
                    providers / "builtin" / "dashscope.json": b'{"id": "local"}\n',
                    providers / "active_model.json": b'{"model": "old"}\n',
                }
                for path, original in previous.items():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(original)
                    path.chmod(0o600)

                stubs = tmp / "stubs"
                _create_stubs(stubs)
                res = self._run_setup(
                    home,
                    stubs,
                    "sk-test",
                    "ding-test",
                    "test",
                    script=skill / "scripts" / "setup.sh",
                )
                self.assertNotEqual(res.returncode, 0)
                for path, original in previous.items():
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(_mode_of(path), 0o600)
                    self.assertEqual(list(path.parent.glob(f".{path.name}.*")), [])
                self.assertIn(name, res.stderr)

    def test_blocked_model_path_does_not_publish_a_partial_install(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            providers = home / ".qwenpaw.secret" / "providers"
            model = providers / "active_model.json"
            model.mkdir(parents=True)
            stubs = tmp / "stubs"
            _create_stubs(stubs)

            res = self._run_setup(home, stubs, "sk-test", "ding-test", "test")

            self.assertNotEqual(res.returncode, 0)
            self.assertIn("active_model.json", res.stderr)
            self.assertTrue(model.is_dir())
            for path in (
                home / ".qwenpaw" / "config.json",
                providers / "builtin" / "dashscope.json",
            ):
                self.assertFalse(path.exists())
                self.assertEqual(list(path.parent.glob(f".{path.name}.*")), [])

    def test_home_with_single_quote_and_space_passes_json_validation(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "o'brien home"
            home.mkdir()
            stubs = tmp / "stubs"
            _create_stubs(stubs)

            res = self._run_setup(home, stubs, "sk-testkey", "ding123", "clean&secret|ok")
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertIn("JSON OK:", res.stdout)
            self.assertNotIn("JSON ERROR:", res.stdout)

    def test_markdown_copy_replaces_symlinks_without_writing_targets(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            qwenpaw_dir = home / ".qwenpaw"
            qwenpaw_dir.mkdir(parents=True)

            external = tmp / "external-secret.md"
            external.write_text("DO NOT OVERWRITE\n", encoding="utf-8")
            soul = qwenpaw_dir / "SOUL.md"
            soul.symlink_to(external)

            dangling = qwenpaw_dir / "MEMORY.md"
            dangling.symlink_to(tmp / "nonexistent-memory.md")

            stubs = tmp / "stubs"
            _create_stubs(stubs)

            res = self._run_setup(home, stubs, "sk-testkey", "ding123", "secok")
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertFalse(soul.is_symlink())
            self.assertTrue(soul.is_file())
            self.assertEqual(external.read_text(encoding="utf-8"), "DO NOT OVERWRITE\n")
            self.assertFalse(dangling.is_symlink())
            self.assertTrue(dangling.is_file())
            self.assertEqual(list(qwenpaw_dir.glob(".SOUL.md.*")), [])

    def test_rejects_symlinked_qwenpaw_dir_without_writing_target(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            home.mkdir()
            external = tmp / "external-qwenpaw"
            external.mkdir()
            (home / ".qwenpaw").symlink_to(external)

            stubs = tmp / "stubs"
            _create_stubs(stubs)

            res = self._run_setup(home, stubs, "sk-testkey", "ding123", "secok")
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual(list(external.iterdir()), [])

    def test_rejects_symlinked_qwenpaw_log_without_clobbering_target(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            qwenpaw_dir = home / ".qwenpaw"
            qwenpaw_dir.mkdir(parents=True)
            external = tmp / "external-log.txt"
            external.write_text("DO NOT CLOBBER\n", encoding="utf-8")
            (qwenpaw_dir / "qwenpaw.log").symlink_to(external)

            stubs = tmp / "stubs"
            _create_stubs(stubs)

            res = self._run_setup(home, stubs, "sk-testkey", "ding123", "secok")
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual(external.read_text(encoding="utf-8"), "DO NOT CLOBBER\n")

    def test_rejects_directory_qwenpaw_log(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            qwenpaw_dir = home / ".qwenpaw"
            (qwenpaw_dir / "qwenpaw.log").mkdir(parents=True)

            stubs = tmp / "stubs"
            _create_stubs(stubs)

            res = self._run_setup(home, stubs, "sk-testkey", "ding123", "secok")
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("qwenpaw.log", res.stderr)
            self.assertFalse((qwenpaw_dir / "qwenpaw.pid").exists())

    def test_unusable_log_and_pid_paths_preserve_existing_state(self) -> None:
        for state_name, kind in (
            ("qwenpaw.log", "symlink"),
            ("qwenpaw.log", "directory"),
            ("qwenpaw.pid", "symlink"),
            ("qwenpaw.pid", "directory"),
        ):
            with (
                self.subTest(state_name=state_name, kind=kind),
                tempfile.TemporaryDirectory() as td,
            ):
                tmp = Path(td)
                home = tmp / "home"
                qwenpaw_dir = home / ".qwenpaw"
                providers = home / ".qwenpaw.secret" / "providers"
                previous = {
                    qwenpaw_dir / "config.json": b'{"channels": {"keep": true}}\n',
                    providers / "builtin" / "dashscope.json": b'{"api_key": "sk-keep"}\n',
                    providers / "active_model.json": b'{"model": "keep"}\n',
                    qwenpaw_dir / "SOUL.md": b"KEEP SOUL\n",
                    home / ".bashrc": b"export PATH=/keep\n",
                }
                for path, original in previous.items():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(original)
                    path.chmod(0o600)

                external = tmp / "external-state.txt"
                external.write_bytes(b"DO NOT CLOBBER\n")
                state_path = qwenpaw_dir / state_name
                if kind == "symlink":
                    state_path.symlink_to(external)
                else:
                    state_path.mkdir()

                stubs = tmp / "stubs"
                _create_stubs(stubs)
                res = self._run_setup(home, stubs, "sk-testkey", "ding123", "secok")
                self.assertNotEqual(res.returncode, 0)
                self.assertIn(state_name, res.stderr)
                for path, original in previous.items():
                    self.assertEqual(
                        (path.read_bytes(), _mode_of(path)), (original, 0o600)
                    )
                self.assertEqual(external.read_bytes(), b"DO NOT CLOBBER\n")

    def test_unwritable_or_special_qwenpaw_log_preserves_existing_state(self) -> None:
        for kind in ("unwritable", "fifo"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                home = tmp / "home"
                qwenpaw_dir = home / ".qwenpaw"
                providers = home / ".qwenpaw.secret" / "providers"
                previous = {
                    qwenpaw_dir / "config.json": b'{"channels": {"keep": true}}\n',
                    providers / "builtin" / "dashscope.json": b'{"api_key": "sk-keep"}\n',
                    providers / "active_model.json": b'{"model": "keep"}\n',
                    qwenpaw_dir / "SOUL.md": b"KEEP SOUL\n",
                }
                for path, original in previous.items():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(original)
                    path.chmod(0o600)

                log_path = qwenpaw_dir / "qwenpaw.log"
                if kind == "unwritable":
                    log_path.write_bytes(b"existing log\n")
                    log_path.chmod(0o444)
                else:
                    os.mkfifo(log_path)

                stubs = tmp / "stubs"
                _create_stubs(stubs)
                res = self._run_setup(home, stubs, "sk-testkey", "ding123", "secok")
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("qwenpaw.log", res.stderr)
                for path, original in previous.items():
                    self.assertEqual(
                        (path.read_bytes(), _mode_of(path)), (original, 0o600)
                    )
                self.assertFalse((qwenpaw_dir / "qwenpaw.pid").exists())

    def test_existing_writable_qwenpaw_log_still_deploys(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home = tmp / "home"
            qwenpaw_dir = home / ".qwenpaw"
            qwenpaw_dir.mkdir(parents=True)
            log_path = qwenpaw_dir / "qwenpaw.log"
            log_path.write_bytes(b"old log\n")
            log_path.chmod(0o644)

            stubs = tmp / "stubs"
            _create_stubs(stubs)
            res = self._run_setup(home, stubs, "sk-testkey", "ding123", "secok")
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertTrue(log_path.is_file() and not log_path.is_symlink())

    def test_rejects_symlinked_qwenpaw_pid_and_writes_regular_pid_atomically(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            home, stubs, external = tmp / "home", tmp / "stubs", tmp / "external-pid.txt"
            qwenpaw_dir = home / ".qwenpaw"
            qwenpaw_dir.mkdir(parents=True)
            _create_stubs(stubs)
            external.write_text("DO NOT CLOBBER\n", encoding="utf-8")
            pid_file = qwenpaw_dir / "qwenpaw.pid"
            pid_file.symlink_to(external)
            self.assertNotEqual(self._run_setup(home, stubs, "sk-testkey", "ding123", "secok").returncode, 0)
            self.assertEqual(external.read_text(encoding="utf-8"), "DO NOT CLOBBER\n")
            pid_file.unlink()
            pid_file.write_text("stale-malformed-pid\n", encoding="utf-8")
            pid_file.chmod(0o644)
            ok = self._run_setup(home, stubs, "sk-testkey", "ding123", "secok")
            self.assertEqual(ok.returncode, 0, msg=ok.stdout + ok.stderr)
            self.assertEqual(_mode_of(pid_file), 0o600)
            self.assertTrue(int(pid_file.read_text(encoding="utf-8").strip()) > 1 and not list(qwenpaw_dir.glob(".qwenpaw.pid.*")))

    def test_surrogate_rejection_preserves_existing_configs_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, stubs = Path(td) / "home", Path(td) / "stubs"
            providers = home / ".qwenpaw.secret" / "providers"
            previous = {
                home / ".qwenpaw" / "config.json": b'{"channels": {"dingtalk": {"client_id": "keep"}}}\n',
                providers / "builtin" / "dashscope.json": b'{"api_key": "sk-keep"}\n',
                providers / "active_model.json": b'{"model": "keep"}\n',
            }
            for path, original in previous.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(original)
                path.chmod(0o600)
            _create_stubs(stubs)
            res = subprocess.run(
                ["bash", str(SETUP_SCRIPT), b"sk-\xff", b"ding-new", b"sec-new", b"qwen3-max"],
                env={"HOME": str(home), "PATH": f"{stubs}:/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"},
                capture_output=True,
                timeout=30,
            )
            stderr = res.stderr.decode("utf-8", "replace")
            self.assertTrue(res.returncode != 0 and "Traceback (most recent call last)" not in stderr and "dashscope.json" in stderr)
            for path, original in previous.items():
                self.assertEqual((path.read_bytes(), _mode_of(path), list(path.parent.glob(f".{path.name}.*"))), (original, 0o600, []))

    def test_missing_reference_markdown_preserves_existing_configs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            skill = tmp / "install-qwenpaw"
            shutil.copytree(SKILL_DIR, skill)
            (skill / "reference" / "HEARTBEAT.md").unlink()

            home = tmp / "home"
            providers = home / ".qwenpaw.secret" / "providers"
            previous = {
                home / ".qwenpaw" / "config.json": b'{"channels": {"dingtalk": {"client_id": "keep"}}}\n',
                providers / "builtin" / "dashscope.json": b'{"api_key": "sk-keep"}\n',
                providers / "active_model.json": b'{"model": "keep"}\n',
            }
            for path, original in previous.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(original)
                path.chmod(0o600)

            stubs = tmp / "stubs"
            _create_stubs(stubs)
            res = self._run_setup(
                home,
                stubs,
                "sk-new",
                "ding-new",
                "sec-new",
                script=skill / "scripts" / "setup.sh",
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("HEARTBEAT.md", res.stderr)
            self.assertNotIn("Markdown 文件已复制", res.stdout)
            for path, original in previous.items():
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(_mode_of(path), 0o600)
                self.assertEqual(list(path.parent.glob(f".{path.name}.*")), [])


if __name__ == "__main__":
    unittest.main()
