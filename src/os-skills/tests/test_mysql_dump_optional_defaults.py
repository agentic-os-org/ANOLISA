"""Guard mysql_dump.sh against empty-array expansion under set -u."""

import re
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "devops/mysql-admin/scripts/mysql_dump.sh"


class MysqlDumpOptionalDefaultsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest(f"missing script: {SCRIPT}")
        cls.source = SCRIPT.read_text(encoding="utf-8")

    def test_optional_defaults_array_is_never_expanded(self) -> None:
        self.assertNotIn('"${defaults[@]}"', self.source)
        self.assertNotIn('"${anchor[@]}"', self.source)

    def test_dump_arguments_are_built_into_a_non_empty_array(self) -> None:
        self.assertIn("dump_args=(--single-transaction)", self.source)
        self.assertIn('mysqldump "${dump_args[@]}"', self.source)

    def test_defaults_file_is_added_only_when_provided(self) -> None:
        pattern = re.compile(
            r'if \[ -n "\$defaults_flag" \]; then\s*\n'
            r'\s+dump_args=\("\$defaults_flag" --single-transaction\)',
        )
        self.assertIsNotNone(pattern.search(self.source))

    def test_mode_anchor_flags_are_selected_after_parsing(self) -> None:
        self.assertIn("gtid)    dump_args+=(--set-gtid-purged=ON) ;;", self.source)
        self.assertIn(
            "filepos) dump_args+=(--source-data=2 --set-gtid-purged=OFF) ;;",
            self.source,
        )


if __name__ == "__main__":
    unittest.main()
