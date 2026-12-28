"""The ktuner skill must let a reader inspect a rollback before writing."""

import json
import re
import shlex
import unittest
from pathlib import Path

GUIDE = Path(__file__).resolve().parents[1] / "system-admin/ktuner/SKILL.md"


class KtunerRollbackDocsTests(unittest.TestCase):
    def test_rollback_commands_have_separate_matching_previews(self):
        text = GUIDE.read_text(encoding="utf-8")
        previews = set()
        restores = set()
        for block in re.findall(r"```bash\n(.*?)```", text, re.S):
            argv = shlex.split(block, comments=True)
            if argv[:3] != ["sudo", "ktuner", "rollback"]:
                continue
            self.assertEqual(argv.count("ktuner"), 1, block)
            if "--list" in argv:
                previews.add(tuple(arg for arg in argv[3:] if arg != "--list"))
            else:
                scope = tuple(argv[3:])
                self.assertIn(scope, previews, block)
                restores.add(scope)
        self.assertIn((), restores)
        self.assertIn(("vm.dirty_bytes",), restores)

    def test_targeted_result_includes_the_recorded_sibling(self):
        text = GUIDE.read_text(encoding="utf-8")
        results = [json.loads(body) for body in re.findall(r"```json\n(.*?)```", text, re.S)]
        (result,) = [row for row in results if "restored_params" in row]
        self.assertEqual(result.get("param"), "vm.dirty_bytes")
        self.assertCountEqual(result["restored_params"], ["vm.dirty_bytes", "vm.dirty_ratio"])
        self.assertEqual(result["restored"], len(result["restored_params"]))


if __name__ == "__main__":
    unittest.main()
