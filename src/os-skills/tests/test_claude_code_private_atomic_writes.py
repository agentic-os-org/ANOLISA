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

"""Regression tests for private atomic settings writes in install-claude-code.sh.

Covers credential-staging security defects in
src/os-skills/ai/install-claude-code/scripts/install-claude-code.sh:
1. The python3 merge helper opened a predictable `<settings>.tmp` under the
   caller's umask and wrote the cleartext `ANTHROPIC_AUTH_TOKEN` before calling
   `os.chmod()`, exposing a pre-chmod world-readable window and clobbering or
   following a pre-existing `<settings>.tmp` file/symlink.
2. The python3 backup step used `shutil.copy2()` before `os.chmod(backup, 0o600)`,
   exposing rotated tokens in a world-readable backup until chmod completed and
   following a pre-existing symlink at the backup path.
3. The python3-less fallback created `settings.json` with `: >` under the
   caller's umask before `chmod 600`, leaving a pre-chmod window and following
   a dangling symlink at `settings.json`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

INSTALLER = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-claude-code"
    / "scripts"
    / "install-claude-code.sh"
)

API_KEY = "sk-test-placeholder-not-a-real-key"
ROTATED_KEY = "sk-old-placeholder-not-a-real-key"

CURL_STUB = """#!/usr/bin/env bash
mkdir -p "$HOME/.local/bin"
printf '#!/usr/bin/env bash\\necho "9.9.9-stub"\\n' > "$HOME/.local/bin/claude"
chmod 755 "$HOME/.local/bin/claude"
echo ':'
"""

STUBS = {
    "dpkg-query": "#!/bin/sh\necho 'ok installed'\n",
    "apt-get": "#!/bin/sh\nexit 1\n",
    "rpm": "#!/usr/bin/env bash\nexit 0\n",
    "sudo": "#!/usr/bin/env bash\nexit 0\n",
    "dnf": "#!/usr/bin/env bash\nexit 0\n",
    "curl": CURL_STUB,
    "claude": '#!/usr/bin/env bash\necho "9.9.9-stub"\n',
}


def _extract_python_merge_helper() -> str:
    text = INSTALLER.read_text(encoding="utf-8")
    match = re.search(
        r"python3\s+-\s+\"\$settings_file\"\s+\"\$backup\"\s+<<'PYEOF'.*?\n(.*?)\nPYEOF",
        text,
        re.DOTALL,
    )
    if match is None:
        raise AssertionError("embedded python3 merge helper not found in install-claude-code.sh")
    return match.group(1)


def _mode_of(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


class ClaudeCodeEmbeddedMergeHelperTestCase(unittest.TestCase):
    """Cross-platform regression tests exercising the embedded python3 helper."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.settings = self.root / "settings.json"
        self.backup = self.root / "settings.json.bak.1700000000"
        self.helper_code = _extract_python_merge_helper()

    def _run_helper(
        self,
        *,
        api_key: str = API_KEY,
        backup: Path | None = None,
        prologue: str = "",
    ) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["CLAUDE_SETTINGS_API_KEY"] = api_key
        script = f"{prologue}\n{self.helper_code}" if prologue else self.helper_code
        args = [sys.executable, "-c", script, str(self.settings)]
        if backup is not None:
            args.append(str(backup))
        return subprocess.run(
            args,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )

    def _symlink_or_skip(self, link_path: Path, target_path: Path) -> None:
        try:
            link_path.symlink_to(target_path)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks are unavailable in this environment: {exc}")

    def test_merge_ignores_preexisting_fixed_tmp_file(self) -> None:
        decoy_tmp = self.root / "settings.json.tmp"
        decoy_tmp.write_text("unrelated-content", encoding="utf-8")

        result = self._run_helper()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(self.settings.read_text(encoding="utf-8"))["env"][
                "ANTHROPIC_AUTH_TOKEN"
            ],
            API_KEY,
        )
        self.assertTrue(decoy_tmp.exists())
        self.assertEqual(decoy_tmp.read_text(encoding="utf-8"), "unrelated-content")

    def test_merge_does_not_follow_preexisting_tmp_symlink(self) -> None:
        victim = self.root / "victim.txt"
        victim.write_text("do-not-overwrite", encoding="utf-8")
        tmp_link = self.root / "settings.json.tmp"
        self._symlink_or_skip(tmp_link, victim)

        result = self._run_helper()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(victim.read_text(encoding="utf-8"), "do-not-overwrite")
        self.assertTrue(tmp_link.is_symlink())

    def test_same_second_backups_retain_each_settings_version(self) -> None:
        self.settings.write_bytes(b'{"env": {}, "keep": true}\r\n')
        snapshots = []
        for index in range(3):
            snapshots.append(self.settings.read_bytes())
            result = self._run_helper(api_key=f"fixture-{index}", backup=self.backup)
            self.assertEqual(result.returncode, 0, result.stderr)
            backups = list(self.root.glob("settings.json.bak.*"))
            self.assertCountEqual([path.read_bytes() for path in backups], snapshots)
            current = next(
                path for path in backups if path.read_bytes() == snapshots[-1]
            )
            self.assertIn(f"Existing settings backed up to {current}\n", result.stdout)
            if os.name == "posix":
                self.assertEqual(_mode_of(current), 0o600)

        self.assertEqual(self.backup.read_bytes(), snapshots[0])
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_merge_preserves_settings_changed_during_staging(self) -> None:
        edited = b'{"theme":"blue","keep":true}\n'
        for existing, step in ((False, 1), (True, 1), (True, 2)):
            with self.subTest(existing=existing, fsync=step):
                original = b'{"theme":"dark","keep":true}\n'
                if existing:
                    self.settings.write_bytes(original)
                prologue = (
                    "import os, sys\n"
                    "real_fsync = os.fsync\n"
                    "calls = 0\n"
                    "def save_edit(fd):\n"
                    "    global calls\n"
                    "    real_fsync(fd)\n"
                    "    calls += 1\n"
                    f"    if calls == {step}:\n"
                    "        with open(sys.argv[1], 'wb') as other:\n"
                    f"            other.write({edited!r})\n"
                    "os.fsync = save_edit\n"
                )
                result = self._run_helper(
                    backup=self.backup if existing else None, prologue=prologue
                )

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("changed", result.stderr)
                self.assertNotIn(API_KEY, result.stderr + result.stdout)
                self.assertEqual(self.settings.read_bytes(), edited)
                self.assertEqual(self.backup.exists(), step == 2)
                if step == 2:
                    self.assertEqual(self.backup.read_bytes(), original)
                self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_failed_backup_publication_keeps_settings_untouched(self) -> None:
        original = b'{"keep": true}\n'
        self.settings.write_bytes(original)
        result = self._run_helper(
            backup=self.backup,
            prologue=(
                "import os\n"
                "def fail_link(*args):\n"
                "    raise OSError('backup unavailable')\n"
                "os.link = fail_link\n"
            ),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("backup unavailable", result.stderr)
        self.assertEqual(self.settings.read_bytes(), original)
        self.assertEqual(list(self.root.iterdir()), [self.settings])

    def test_backup_replaces_preexisting_symlink_instead_of_following_it(self) -> None:
        self.settings.write_text(
            json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": ROTATED_KEY}}) + "\n",
            encoding="utf-8",
        )
        victim = self.root / "victim.txt"
        victim.write_text("do-not-overwrite", encoding="utf-8")
        self._symlink_or_skip(self.backup, victim)

        result = self._run_helper(backup=self.backup)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(victim.read_text(encoding="utf-8"), "do-not-overwrite")
        self.assertFalse(self.backup.is_symlink())
        self.assertIn(ROTATED_KEY, self.backup.read_text(encoding="utf-8"))

    def test_failed_replace_cleans_up_staging_files(self) -> None:
        self.settings.write_text(
            json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": ROTATED_KEY}}) + "\n",
            encoding="utf-8",
        )
        prologue = (
            "import os\n"
            "def _fail_replace(*args, **kwargs):\n"
            "    raise OSError('simulated replace failure')\n"
            "os.replace = _fail_replace\n"
        )
        result = self._run_helper(backup=self.backup, prologue=prologue)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(self.root.glob("*.tmp")), [])
        self.assertIn(ROTATED_KEY, self.settings.read_text(encoding="utf-8"))

    def test_failed_settings_staging_does_not_create_backup(self) -> None:
        original = json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": ROTATED_KEY}}) + "\n"
        self.settings.write_text(original, encoding="utf-8")
        scenarios = (
            (
                "dump",
                "import json\n"
                "def _fail(*a, **kw):\n"
                "    raise OSError('simulated staging write failure')\n"
                "json.dump = _fail\n",
                "simulated staging write failure",
            ),
            (
                "fsync",
                "import json, os\n"
                "_real_dump, _real_fsync, _dumped = json.dump, os.fsync, False\n"
                "def _spy_dump(*a, **kw):\n"
                "    global _dumped; _dumped = True; return _real_dump(*a, **kw)\n"
                "def _fail_fsync(fd):\n"
                "    if _dumped: raise OSError('simulated fsync failure')\n"
                "    return _real_fsync(fd)\n"
                "json.dump, os.fsync = _spy_dump, _fail_fsync\n",
                "simulated fsync failure",
            ),
        )
        for label, prologue, expected_err in scenarios:
            with self.subTest(stage=label):
                result = self._run_helper(backup=self.backup, prologue=prologue)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected_err, result.stderr)
                self.assertNotIn("Existing settings backed up", result.stdout)
                self.assertEqual(self.settings.read_text(encoding="utf-8"), original)
                self.assertEqual(list(self.root.iterdir()), [self.settings])

    def test_backup_publishes_after_staging_and_before_replace(self) -> None:
        original = json.dumps({"env": {"ANTHROPIC_AUTH_TOKEN": ROTATED_KEY}}) + "\n"
        self.settings.write_text(original, encoding="utf-8")
        events_log = self.root / "events.json"
        prologue = (
            "import atexit, json, os\n"
            "_ev, _dump, _link, _rep = [], json.dump, os.link, os.replace\n"
            "json.dump = lambda *a, **kw: (_ev.append('dump'), _dump(*a, **kw))[1]\n"
            "os.link = lambda *a, **kw: (_ev.append('backup'), _link(*a, **kw))[1]\n"
            "os.replace = lambda *a, **kw: (_ev.append('replace'), _rep(*a, **kw))[1]\n"
            f"atexit.register(lambda: open({str(events_log)!r}, 'w').write(json.dumps(_ev)))\n"
        )
        result = self._run_helper(backup=self.backup, prologue=prologue)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(events_log.read_text(encoding="utf-8")),
            ["dump", "backup", "replace"],
        )

    @unittest.skipUnless(os.name == "posix", "POSIX file modes are required")
    def test_fresh_settings_and_backup_are_0600_from_creation_before_write(self) -> None:
        """Verify mode is 0600 before json.dump writes a byte and without chmod."""
        mode_log = self.root / "observed-modes.json"
        prologue = (
            "import json, os, stat\n"
            "os.umask(0o022)\n"
            "_modes = []\n"
            "_real_dump = json.dump\n"
            "def _spy_dump(obj, fp, *a, **kw):\n"
            "    _modes.append(stat.S_IMODE(os.fstat(fp.fileno()).st_mode))\n"
            "    return _real_dump(obj, fp, *a, **kw)\n"
            "json.dump = _spy_dump\n"
            "_real_chmod = os.chmod\n"
            "def _noop_chmod(p, m):\n"
            "    return None\n"
            "os.chmod = _noop_chmod\n"
            "import atexit\n"
            f"atexit.register(lambda: open({str(mode_log)!r}, 'w').write(json.dumps(_modes)))\n"
        )
        # 1. Fresh settings file must be 0600 at dump time even without chmod.
        result = self._run_helper(prologue=prologue)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(mode_log.read_text(encoding="utf-8")), [0o600])
        self.assertEqual(_mode_of(self.settings), 0o600)

        # 2. Backup of a 0644 existing file must ALSO be 0600 without chmod.
        self.settings.chmod(0o644)
        result = self._run_helper(backup=self.backup, prologue=prologue)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(mode_log.read_text(encoding="utf-8")), [0o600])
        self.assertEqual(_mode_of(self.backup), 0o600)


@unittest.skipUnless(os.name == "posix", "POSIX file modes and bash are required")
@unittest.skipUnless(shutil.which("bash"), "bash is required to run the installer")
class ClaudeCodeNoPythonFallbackStagingTestCase(unittest.TestCase):
    """End-to-end POSIX regression tests for the python3-less fallback path."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.settings = self.home / ".claude" / "settings.json"
        self.stub_dir = self.root / "stubs"
        self.stub_dir.mkdir()
        for name, source in STUBS.items():
            stub = self.stub_dir / name
            stub.write_text(source, encoding="utf-8")
            stub.chmod(0o755)

    def _without_python3(self, *, disable_chmod: bool = False) -> str:
        curated = self.root / ("no-py-no-chmod" if disable_chmod else "no-py")
        curated.mkdir(exist_ok=True)
        for entry in Path("/usr/bin").iterdir():
            if entry.name.startswith("python"):
                continue
            if disable_chmod and entry.name == "chmod":
                continue
            target = curated / entry.name
            if not target.exists():
                target.symlink_to(entry)
        if disable_chmod:
            noop_chmod = curated / "chmod"
            noop_chmod.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            noop_chmod.chmod(0o755)
        return str(curated)

    def _run_installer_no_python(self, *, disable_chmod: bool = False) -> subprocess.CompletedProcess:
        search_path = self._without_python3(disable_chmod=disable_chmod)
        env = {
            "HOME": str(self.home),
            "PATH": os.pathsep.join(
                [str(self.stub_dir), str(self.home / ".local" / "bin"), search_path]
            ),
            "CLAUDE_API_KEY": API_KEY,
            "LC_ALL": "C",
        }
        return subprocess.run(
            [
                "bash",
                "-c",
                'umask 022; exec bash "$@"',
                "install-claude-code.sh",
                str(INSTALLER),
                "--config",
                "--skip-tokenless",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )

    def test_no_python3_replaces_dangling_settings_symlink(self) -> None:
        self.settings.parent.mkdir(parents=True)
        victim = self.root / "victim.txt"
        self.settings.symlink_to(victim)

        result = self._run_installer_no_python()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(victim.exists(), "dangling settings.json symlink must not be followed")
        self.assertFalse(self.settings.is_symlink())
        self.assertEqual(_mode_of(self.settings), 0o600)
        self.assertEqual(
            json.loads(self.settings.read_text(encoding="utf-8"))["env"][
                "ANTHROPIC_AUTH_TOKEN"
            ],
            API_KEY,
        )

    def test_no_python3_creates_settings_0600_from_birth_without_chmod(self) -> None:
        result = self._run_installer_no_python(disable_chmod=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            _mode_of(self.settings),
            0o600,
            "settings.json must be created 0600 via umask 077 + mktemp without relying on post-create chmod",
        )


if __name__ == "__main__":
    unittest.main()
