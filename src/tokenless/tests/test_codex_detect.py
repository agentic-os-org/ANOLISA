from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


DETECT = (
    Path(__file__).resolve().parents[1] / "adapters/tokenless/codex/scripts/detect.sh"
)


@unittest.skipUnless(os.name == "posix", "the fixture uses POSIX file names")
class CodexDetectTest(unittest.TestCase):
    def test_fallback_json_preserves_executable_paths(self) -> None:
        bash = shutil.which("bash")
        self.assertIsNotNone(bash)
        names = [
            "ordinary",
            "with spaces",
            'double"quote',
            r"back\slash",
            r"literal\n",
            "percent%s",
            "多字节",
            *(f"control-{byte:02x}-{chr(byte)}" for byte in (*range(1, 32), 127)),
        ]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            tools = root / "tools"
            tools.mkdir()
            for tool in ("cat", "grep", "head"):
                source = shutil.which(tool)
                self.assertIsNotNone(source, tool)
                (tools / tool).symlink_to(source)

            for name in names:
                with self.subTest(name=name):
                    bin_dir = root / name
                    bin_dir.mkdir()
                    tokenless = bin_dir / "tokenless"
                    tokenless.write_text(
                        "#!/bin/sh\nprintf '%s\\n' 'tokenless 1.2.3'\n",
                        encoding="utf-8",
                    )
                    tokenless.chmod(0o755)
                    result = subprocess.run(
                        [bash, DETECT],
                        env={"PATH": f"{tools}:{bin_dir}", "LC_ALL": "C"},
                        capture_output=True,
                        timeout=10,
                    )
                    expected = {
                        "installed": True,
                        "version": "1.2.3",
                        "path": str(tokenless),
                    }
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, b"")
                    self.assertEqual(json.loads(result.stdout), expected)
                    # jq pretty-prints with two-space indentation and escapes DEL.
                    wire = json.dumps(expected, ensure_ascii=False, indent=2)
                    wire = wire.replace("\x7f", r"\u007f") + "\n"
                    self.assertEqual(result.stdout.decode("utf-8"), wire)


if __name__ == "__main__":
    unittest.main()
