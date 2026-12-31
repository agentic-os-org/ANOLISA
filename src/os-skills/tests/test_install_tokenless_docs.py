# SPDX-License-Identifier: Apache-2.0
"""Check the install example's actual input without installing Tokenless."""

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

GUIDE = Path(__file__).resolve().parents[1] / "ai/install-tokenless/SKILL.md"


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires Bash")
class TokenlessInstallExampleTests(unittest.TestCase):
    def test_compression_example_has_a_lossless_shorter_form(self):
        text = GUIDE.read_text(encoding="utf-8").split(
            "### Step 4: Test Compression", 1
        )[1]
        example = text.split("```bash\n", 1)[1].split("```", 1)[0]
        # Capture what reaches the CLI. An already compact sample can pass
        # through unchanged, even on a working installation.
        capture = r"""
tokenless() {
    [[ $# == 1 && $1 == compress-response ]] || return 2
    printf '%s %s %s' "$TOKENLESS_COMPRESSION_ENABLED" \
        "$TOKENLESS_STATS_ENABLED" "$TOKENLESS_SLS_ENABLED" >&2
    cat
}
"""
        result = subprocess.run(
            ["bash", "-ec", capture + example],
            env={
                "PATH": os.defpath,
                "TOKENLESS_COMPRESSION_ENABLED": "0",
                "TOKENLESS_STATS_ENABLED": "1",
                "TOKENLESS_SLS_ENABLED": "1",
            },
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        sample = result.stdout.strip()
        data = json.loads(sample)
        compact = json.dumps(data, separators=(",", ":"))
        self.assertLess(len(compact), len(sample))
        self.assertEqual(result.stderr, "1 0 0")
        expected = text.split("```json\n", 1)[1].split("```", 1)[0]
        self.assertEqual(json.loads(expected), data)


if __name__ == "__main__":
    unittest.main()
