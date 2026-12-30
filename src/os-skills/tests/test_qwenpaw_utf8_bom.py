#!/usr/bin/env python3
"""Regression tests for UTF-8 BOM JSON handling in install-qwenpaw setup.sh."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1] / "ai" / "install-qwenpaw"


def _create_stubs(stub_dir: Path) -> None:
    stub_dir.mkdir(parents=True, exist_ok=True)
    stubs = {
        "uv": "#!/usr/bin/env bash\necho 'uv 0.6.0-stub'\n",
        "pgrep": "#!/usr/bin/env bash\nexit 1\n",
        "sleep": "#!/usr/bin/env bash\nexit 0\n",
        "curl": "#!/usr/bin/env bash\nprintf '200'\n",
        "qwenpaw": (
            "#!/usr/bin/env bash\n"
            "if [ \"${1:-}\" = \"--version\" ]; then echo 'qwenpaw 0.1.0-stub'; exit 0; fi\n"
            "exit 0\n"
        ),
    }
    for name, content in stubs.items():
        path = stub_dir / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)


@unittest.skipUnless(os.name == "posix", "POSIX bash is required")
class QwenPawUtf8BomTestCase(unittest.TestCase):
    def _run_setup(
        self,
        script: Path,
        home_dir: Path,
        stub_dir: Path,
    ) -> subprocess.CompletedProcess[str]:
        env = {
            "HOME": str(home_dir),
            "PATH": f"{stub_dir}:/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
        }
        return subprocess.run(
            ["bash", str(script), "sk-test", "ding-id", "ding-secret", "qwen3-max"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_bom_prefixed_templates_render_and_validate_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            skill_copy = tmp / "install-qwenpaw"
            shutil.copytree(SKILL_DIR, skill_copy)
            for rel in ("config.json.example", "dashscope.json", "active_model.json"):
                tpl = skill_copy / "reference" / rel
                tpl.write_bytes(b"\xef\xbb\xbf" + tpl.read_bytes())

            home = tmp / "home"
            home.mkdir()
            stubs = tmp / "stubs"
            _create_stubs(stubs)

            res = self._run_setup(skill_copy / "scripts" / "setup.sh", home, stubs)
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)

            config = json.loads((home / ".qwenpaw" / "config.json").read_text(encoding="utf-8"))
            dashscope = json.loads(
                (home / ".qwenpaw.secret" / "providers" / "builtin" / "dashscope.json").read_text(
                    encoding="utf-8"
                )
            )
            active_model = json.loads(
                (home / ".qwenpaw.secret" / "providers" / "active_model.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(config["channels"]["dingtalk"]["client_id"], "ding-id")
            self.assertEqual(dashscope["api_key"], "sk-test")
            self.assertEqual(active_model["model"], "qwen3-max")

    def test_step5_validation_loop_handles_bom_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            qwenpaw_dir = tmp / ".qwenpaw"
            secret_dir = tmp / ".qwenpaw.secret"
            (secret_dir / "providers" / "builtin").mkdir(parents=True)
            qwenpaw_dir.mkdir(parents=True)
            for p in (
                qwenpaw_dir / "config.json",
                secret_dir / "providers" / "builtin" / "dashscope.json",
                secret_dir / "providers" / "active_model.json",
            ):
                p.write_bytes(b"\xef\xbb\xbf{\"ok\": true}\n")

            script_lines = (SKILL_DIR / "scripts" / "setup.sh").read_text(encoding="utf-8").splitlines()
            start = next(i for i, line in enumerate(script_lines) if line.startswith("# 验证 JSON 合法性"))
            end = next(i for i, line in enumerate(script_lines[start:], start) if line == "done")
            snippet = "\n".join(
                [
                    "set -euo pipefail",
                    f'QWENPAW_DIR="{qwenpaw_dir}"',
                    f'SECRET_DIR="{secret_dir}"',
                    "ALL_OK=true",
                    *script_lines[start : end + 1],
                    'test "$ALL_OK" = true',
                ]
            )
            res = subprocess.run(["bash", "-c", snippet], capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)

    def test_bom_template_rejects_lone_surrogate_and_accepts_valid_pair(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            skill_copy, home, stubs = Path(td) / "install-qwenpaw", Path(td) / "home", Path(td) / "stubs"
            shutil.copytree(SKILL_DIR, skill_copy)
            home.mkdir()
            _create_stubs(stubs)
            tpl = skill_copy / "reference" / "active_model.json"
            tpl.write_bytes(b'\xef\xbb\xbf{"model": "{MODEL_NAME}", "bad": "\\ud800"}\n')
            bad = self._run_setup(skill_copy / "scripts" / "setup.sh", home, stubs)
            self.assertTrue(bad.returncode != 0 and "Traceback (most recent call last)" not in bad.stderr and "active_model.json" in bad.stderr)
            tpl.write_bytes(b'\xef\xbb\xbf{"model": "{MODEL_NAME}", "ok": "\\ud83d\\ude00"}\n')
            good = self._run_setup(skill_copy / "scripts" / "setup.sh", home, stubs)
            self.assertEqual(good.returncode, 0, msg=good.stdout + good.stderr)
            rendered = json.loads((home / ".qwenpaw.secret" / "providers" / "active_model.json").read_text(encoding="utf-8"))
            self.assertEqual(rendered["ok"], "\U0001f600")


if __name__ == "__main__":
    unittest.main()
