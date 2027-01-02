"""Benchmark artifacts must round-trip as UTF-8 on hosts without a UTF-8 locale."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

COMPONENT = Path(__file__).resolve().parents[3]
SINGLE_RUN = Path(__file__).parents[1] / "single_run"

NON_ASCII = "\u4e2d\u6587"


def non_utf8_locale_env() -> dict:
    """Force a locale whose default codec cannot decode UTF-8 text."""
    return {
        **os.environ,
        "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0",
        "LC_ALL": "C",
        "LANG": "C",
    }


class SystemdRenderEncodingTests(unittest.TestCase):
    def test_render_keeps_non_ascii_bindir_in_utf8_units(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bindir = f"/opt/{NON_ASCII}/bin"
            result = subprocess.run(
                [
                    sys.executable,
                    str(COMPONENT / "packaging/systemd/render.py"),
                    "--bindir",
                    bindir,
                    "--launcher",
                    str(root / "agentsight-start.sh"),
                    "--unitdir",
                    str(root / "units"),
                ],
                env=non_utf8_locale_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            unit = (root / "units/agentsight.service").read_bytes().decode("utf-8")
            self.assertIn(bindir, unit)


@unittest.skipUnless(os.name == "posix", "resource_run requires POSIX file locking")
class ResourceRunEncodingTests(unittest.TestCase):
    def test_wait_for_clients_reads_utf8_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = {"pids": [1], "request_ids": [f"preflight-{NON_ASCII}"]}
            (root / "clients-ready.json").write_bytes(
                json.dumps(state, ensure_ascii=False).encode("utf-8")
            )
            helper = root / "clients.py"
            helper.write_text(
                "import json, sys\n"
                "from pathlib import Path\n"
                f"sys.path.insert(0, {str(SINGLE_RUN)!r})\n"
                "import resource_run\n"
                "class Runner:\n"
                "    def poll(self):\n"
                "        return 0\n"
                "state = resource_run.wait_for_clients(Path(sys.argv[1]), Runner())\n"
                "print(json.dumps(state))\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                [sys.executable, str(helper), str(root)],
                env=non_utf8_locale_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            loaded = json.loads(result.stdout)
            self.assertEqual(loaded["request_ids"], [f"preflight-{NON_ASCII}"])


if __name__ == "__main__":
    unittest.main()
