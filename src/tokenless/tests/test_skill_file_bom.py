#!/usr/bin/env python3
"""A UTF-8 BOM must not hide YAML frontmatter from the shared skill classifier.

``is_skill_file`` is the common pass-through gate used by every adapter's
response hook. A skill document read with a leading BOM is still a skill
document; without the BOM handling the hook compresses it and corrupts the
frontmatter.
"""

import sys
import unittest
from pathlib import Path

HOOKS = Path(__file__).resolve().parents[1] / "adapters" / "tokenless" / "common" / "hooks"
sys.path.insert(0, str(HOOKS))

from hook_utils import is_skill_file  # noqa: E402


class SkillFileBomTests(unittest.TestCase):
    def test_bom_prefixed_frontmatter_is_detected(self):
        text = "---\r\nname: demo\r\n---\r\nBody"
        self.assertTrue(is_skill_file(text))
        self.assertTrue(is_skill_file("\ufeff" + text))

    def test_plain_text_without_frontmatter_is_not_a_skill(self):
        self.assertFalse(is_skill_file("\ufeffplain body"))


if __name__ == "__main__":
    unittest.main()
