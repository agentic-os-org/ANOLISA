#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Keep install-claude-code.sh parseable on bash 4.3 and earlier."""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai/install-claude-code/scripts/install-claude-code.sh"
)
UNQUOTED_ESAC_PATTERN = (
    "then|do|else|elif|if|while|until|'!'|fi|done|esac)"
)
QUOTED_ESAC_PATTERN = (
    "then|do|else|elif|if|while|until|'!'|fi|done|'esac')"
)


class ClaudeCodeBash43ParseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest(f"missing script: {SCRIPT}")
        cls.source = SCRIPT.read_text(encoding="utf-8")

    def test_esac_case_pattern_is_quoted(self) -> None:
        # bash 4.3 treats an unquoted esac in a case pattern as the end of
        # the case statement and aborts with a syntax error.
        self.assertTrue(
            QUOTED_ESAC_PATTERN in self.source,
            "expected the esac case pattern to be quoted",
        )
        self.assertFalse(
            UNQUOTED_ESAC_PATTERN in self.source,
            "unquoted esac case pattern breaks bash 4.3 parsing",
        )

    def test_script_parses_with_host_bash(self) -> None:
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("bash not available")
        result = subprocess.run(
            [bash, "-n", str(SCRIPT)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
