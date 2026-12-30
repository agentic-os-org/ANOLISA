"""Exercise the datadir helper and the documented disk checks without MySQL."""

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "devops/mysql-admin"
QUICKREF = SKILL / "references/diagnostics-quickref.md"
HELPER = 'bash "<skill-dir>/scripts/mysql_datadir.sh"'
DIRECTORY = "/srv/db one/[prod] */"
QUERY = b"<--batch><--skip-vertical><--skip-auto-vertical-output><--raw><-N><-e><SELECT @@datadir;>\n"
DATA_CHECK = f"<-h><{DIRECTORY}>\n".encode()
DEST_CHECK = b"<-h><.>\n"

# PATH excludes real clients. Trace mysql arguments on stderr so stdout
# remains the exact input to df. Leave errexit off to test the examples' &&.
STUBS = r"""
set -o pipefail
bash() { /bin/bash "$@"; }
mysql() { printf '<%s>' "$@" >&2; printf '\n' >&2; printf '%s' "$ROW"; return "$MYSQL_RC"; }
export -f mysql
if [[ $MISSING == 1 ]]; then unset -f mysql; fi
df() { printf '<%s>' "$@"; printf '\n'; if [[ $2 == . ]]; then return "$DEST_RC"; fi; return "$DATA_RC"; }
"""


def run_check(command=HELPER, *, row=DIRECTORY + "\n", mysql_rc=0, missing=False,
              data_rc=0, dest_rc=0):
    command = command.replace("<skill-dir>", "$SKILL_DIR")
    return subprocess.run(
        ["/bin/bash", "--noprofile", "--norc", "-c", STUBS + command],
        env={"PATH": "/dev/null", "SKILL_DIR": str(SKILL), "ROW": row,
             "MYSQL_RC": str(mysql_rc), "MISSING": str(int(missing)),
             "DATA_RC": str(data_rc), "DEST_RC": str(dest_rc)},
        capture_output=True, timeout=5,
    )


def documented_checks() -> tuple[str, str]:
    skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    quickref = QUICKREF.read_text(encoding="utf-8")
    blocks = re.findall(r"```bash\n(.*?)\n```", skill, re.DOTALL)
    [backup] = [block for block in blocks if "df -h" in block]
    [diagnostic] = re.findall(r"^\| `([^`]*df -h[^`]*)` \|", quickref, re.M)
    return backup, diagnostic


class MysqlDatadirTests(unittest.TestCase):
    def test_preserves_path_and_removes_one_line_ending(self) -> None:
        for path in (DIRECTORY, "/srv/db. ", "/srv/db."):
            for ending in ("", "\n", "\r\n"):
                with self.subTest(path=path, ending=ending):
                    result = run_check(row=path + ending)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, (path + "\n").encode())
                    self.assertEqual(result.stderr, QUERY)

    def test_explicit_defaults_file_is_the_first_client_argument(self) -> None:
        option = "--defaults-extra-file=/example dir/extra.cnf"
        result = run_check(f'{HELPER} "{option}"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, f"<{option}>".encode() + QUERY)

    def test_rejects_other_arguments_before_querying(self) -> None:
        invalid = ("--defaults-extra-file=", "-N", "--defaults-extra-file=x -N")
        for args in invalid:
            with self.subTest(args=args):
                result = run_check(f"{HELPER} {args}")
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"usage", result.stderr)
                self.assertNotIn(QUERY, result.stderr)

    def test_client_failure_discards_even_a_plausible_directory(self) -> None:
        for command in (HELPER, *documented_checks()):
            for row in (DIRECTORY + "\n", ""):
                with self.subTest(command=command, row=row):
                    result = run_check(command, row=row, mysql_rc=7)
                    self.assertEqual(result.returncode, 7)
                    self.assertEqual(result.stdout, b"")
                    self.assertEqual(result.stderr.count(QUERY), 1)
                    self.assertIn(b"7", result.stderr)

    def test_missing_client_stops_before_df(self) -> None:
        for command in (HELPER, *documented_checks()):
            with self.subTest(command=command):
                result = run_check(command, missing=True)
                self.assertEqual(result.returncode, 127)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"mysql", result.stderr)

    def test_only_one_absolute_path_can_reach_df(self) -> None:
        rows = ("", "\n", "db/", "/a\n/b\n", "/a\n\n", "/a\r\n\r\n", "/a\rb", "/a\r")
        for command in (HELPER, *documented_checks()):
            for row in rows:
                with self.subTest(command=command, row=row):
                    result = run_check(command, row=row)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, b"")
                    self.assertIn(b"absolute path", result.stderr)

    def test_documented_checks_preserve_argument_boundaries_and_order(self) -> None:
        backup, diagnostic = documented_checks()
        checks = ((backup, DATA_CHECK + DEST_CHECK), (diagnostic, DATA_CHECK))
        for command, expected in checks:
            with self.subTest(command=command):
                result = run_check(command, row=DIRECTORY + "\r\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, QUERY)
                self.assertEqual(result.stdout, expected)

    def test_data_disk_failure_stops_before_destination(self) -> None:
        for command in documented_checks():
            with self.subTest(command=command):
                result = run_check(command, data_rc=9)
                self.assertEqual(result.returncode, 9)
                self.assertEqual(result.stdout, DATA_CHECK)

    def test_destination_failure_reaches_caller(self) -> None:
        backup, _ = documented_checks()
        result = run_check(backup, dest_rc=11)
        self.assertEqual(result.returncode, 11)
        self.assertEqual(result.stdout, DATA_CHECK + DEST_CHECK)


if __name__ == "__main__":
    unittest.main()
