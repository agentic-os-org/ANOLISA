# SPDX-License-Identifier: Apache-2.0
"""Exercise SQL dump destinations with real temporary files and stub exporters."""

import gzip
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "system-admin/backup-restore/scripts/dump_sql_gzip.sh"
BASH = shutil.which("bash")
CLIENTS = ("mysqldump", "mariadb-dump", "pg_dump", "pg_dumpall")
SQL = b"SELECT 42;\n"


@unittest.skipUnless(os.name == "posix" and BASH, "requires Bash and POSIX files")
class DumpSqlPathTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="sql paths ")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.bin = root / "bin"
        self.out = root / "out"
        self.tmp = root / "tmp"
        self.log = root / "commands"
        for directory in (self.bin, self.out, self.tmp):
            directory.mkdir()
        self.env = {
            "HOME": str(root),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "TMPDIR": str(self.tmp),
            "LOG": str(self.log),
        }
        self.stub("mktemp", 'echo mktemp >> "$LOG"\nexec /usr/bin/mktemp "$@"')
        for client in CLIENTS:
            self.stub(client, 'echo dump >> "$LOG"\necho "SELECT 42;"')
        if sys.platform == "darwin":
            # BSD ln lacks -T. link(1) takes exactly two paths, like GNU ln -T.
            self.stub(
                "ln",
                '[ "$#" = 4 ] && [ "$1" = -T ] && [ "$2" = -- ] || exit 64\n'
                'exec /bin/link "$3" "$4"',
            )

    def stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        path.chmod(0o700)

    def dump(self, output, client="pg_dump", *args):
        self.log.write_bytes(b"")
        result = subprocess.run(
            [BASH, str(SCRIPT), output, client, *args],
            env=self.env, cwd=str(self.out), timeout=10, universal_newlines=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.assertEqual(result.stdout, "")
        self.assertEqual(list(self.tmp.iterdir()), [])
        return result

    def reject(self, output, reason, client="pg_dump"):
        before = set(self.out.iterdir())
        result = self.dump(output, client)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("dump_sql_gzip: output", result.stderr)
        self.assertIn(reason, result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertNotIn("injected", result.stderr)
        self.assertEqual(self.log.read_bytes(), b"", "mktemp or exporter ran")
        self.assertEqual(set(self.out.iterdir()), before)

    def publish(self, output, client="pg_dump"):
        result = self.dump(output, client)
        self.assertEqual(result.returncode, 0, result.stderr)
        archive = self.out / output
        self.assertEqual(gzip.decompress(archive.read_bytes()), SQL)
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
        self.assertEqual(archive.stat().st_nlink, 1)
        archive.unlink()

    def test_missing_filename_stops_before_staging(self):
        (self.out / "daily").mkdir()
        for name in ("", "./", "daily/", "daily///", "missing/"):
            with self.subTest(output=name):
                self.reject(name, "filename")
                self.assertEqual(list((self.out / "daily").iterdir()), [])

    def test_directory_markers_are_never_archive_names(self):
        for name in (".", "..", "missing/.", "missing/..", "./."):
            with self.subTest(output=name):
                self.reject(name, "filename")

    def test_bare_dash_and_implicit_options_are_rejected(self):
        for name in ("-", "--", "--help", "-db.sql.gz", "-daily/file"):
            with self.subTest(output=name):
                self.reject(name, "dash")

    def test_control_bytes_do_not_reach_archive_or_diagnostic(self):
        for code in (*range(1, 32), 127):
            with self.subTest(code=code):
                self.reject("db" + chr(code) + "injected.sql.gz", "control character")

    def test_control_check_covers_parent_components(self):
        for name in ("line\nbreak", "old\rlog", "db\tname"):
            with self.subTest(parent=name):
                parent = self.out / name
                parent.mkdir()
                self.reject(str(parent / "db.sql.gz"), "control character")
                self.assertEqual(list(parent.iterdir()), [])

    def test_all_clients_require_a_valid_output(self):
        for client in CLIENTS:
            with self.subTest(client=client):
                self.reject("nightly\nforged", "control character", client)

    def test_parent_must_resolve_to_a_directory(self):
        (self.out / "file").write_bytes(b"unchanged")
        (self.out / "broken").symlink_to("missing")
        for parent in ("file", "missing", "broken", "file/nested"):
            with self.subTest(parent=parent):
                self.reject(parent + "/db.sql.gz", "existing directory")
                self.assertEqual((self.out / "file").read_bytes(), b"unchanged")

    def test_parent_needs_write_and_search_permission(self):
        parent = self.out / "private"
        parent.mkdir()
        self.addCleanup(parent.chmod, 0o700)
        for mode in (0o500, 0o600):
            with self.subTest(mode=oct(mode)):
                parent.chmod(mode)
                if os.access(str(parent), os.W_OK | os.X_OK):
                    self.skipTest("privileged user can still create files")
                self.reject("private/db.sql.gz", "write and search")

    def test_existing_directory_and_fifo_stay_untouched(self):
        directory = self.out / "folder"
        directory.mkdir()
        fifo = self.out / "pipe"
        os.mkfifo(str(fifo))
        for name in (directory, fifo):
            with self.subTest(output=name):
                self.reject(str(name), "special file")
                self.assertTrue(stat.S_ISFIFO(fifo.stat().st_mode))
                self.assertEqual(list(directory.iterdir()), [])

    def test_final_symlinks_are_rejected_even_if_dangling(self):
        target = self.out / "archive"
        target.write_bytes(b"original")
        link = self.out / "link"
        for name in ("archive", ".", "absent", "link"):
            with self.subTest(target=name):
                link.symlink_to(name)
                self.reject("link", "symlink")
                self.assertEqual(os.readlink(str(link)), name)
                self.assertEqual(target.read_bytes(), b"original")
                link.unlink()

    @unittest.skipUnless(shutil.which("getconf"), "requires a reported name limit")
    def test_name_limit_counts_bytes_before_export(self):
        limit = os.pathconf(str(self.out), "PC_NAME_MAX")
        if limit < 1:
            self.skipTest("no finite name limit")
        for name in ("a" * (limit + 1), "é" * (limit // 2 + 1)):
            with self.subTest(character=name[0]):
                self.reject(name, "name limit")

    def test_full_length_names_leave_room_for_staging(self):
        limit = os.pathconf(str(self.out), "PC_NAME_MAX")
        if limit < 16:
            self.skipTest("no usable finite name limit")
        for length in (limit - 1, limit):
            with self.subTest(length=length):
                self.publish("a" * (length - len(".sql.gz")) + ".sql.gz")
                self.assertEqual(list(self.out.iterdir()), [])

    def test_unknown_name_limit_defers_to_filesystem(self):
        for probe in ("echo undefined", "exit 1"):
            with self.subTest(probe=probe):
                self.stub("getconf", probe)
                self.publish("daily.sql.gz")

    def test_explicit_dash_paths_are_literal(self):
        (self.out / "-daily").mkdir()
        for name in ("./-", "./--help", "./-daily/-db.sql.gz", str(self.out / "-db")):
            with self.subTest(output=name):
                self.publish(name)

    def test_quoted_names_survive_byte_validation(self):
        names = ("夜间 备份.sql.gz", ".hidden", " [*]? ", "db$(touch surprise)'")
        for name, client in zip(names, CLIENTS):
            with self.subTest(output=name, client=client):
                self.publish(name, client)
                self.assertEqual(list(self.out.iterdir()), [])

    def test_parent_paths_keep_filesystem_resolution(self):
        nested = self.out / "store" / "daily"
        nested.mkdir(parents=True)
        (self.out / "current").symlink_to(nested)
        for parent in ("store//daily", "current", "current/../daily", str(nested)):
            with self.subTest(parent=parent):
                self.publish(parent + "/db.sql.gz")
                self.assertEqual(list(nested.iterdir()), [])

    def test_output_rules_do_not_rewrite_client_arguments(self):
        self.stub("pg_dump", 'printf "%s\\n" "$@"')
        for db in ("-database", "two words", "line\nbreak"):
            with self.subTest(db=db):
                result = self.dump("db.gz", "pg_dump", "--", db)
                self.assertEqual(result.returncode, 0, result.stderr)
                archive = self.out / "db.gz"
                self.assertEqual(gzip.decompress(archive.read_bytes()), ("--\n" + db + "\n").encode())
                archive.unlink()

    def test_existing_regular_files_keep_their_contents(self):
        original = self.out / "first"
        original.write_bytes(b"previous")
        os.link(str(original), str(self.out / "second"))
        for name in ("first", "second"):
            with self.subTest(output=name):
                result = self.dump(name)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual((self.out / name).read_bytes(), b"previous")
                self.assertEqual(original.stat().st_nlink, 2)
                self.assertEqual(sorted(os.listdir(str(self.out))), ["first", "second"])

    def test_competing_file_or_symlink_wins_during_dump(self):
        for create in ("echo winner > db.gz", "command -p ln -s missing db.gz"):
            with self.subTest(create=create):
                self.stub("pg_dump", "set -e\n" + create + '\necho "SELECT 1;"')
                result = self.dump("db.gz")
                self.assertNotEqual(result.returncode, 0)
                target = self.out / "db.gz"
                self.assertEqual(list(self.out.iterdir()), [target])
                self.assertEqual(target.is_symlink(), "ln -s" in create)
                if target.is_symlink():
                    self.assertEqual(os.readlink(str(target)), "missing")
                else:
                    self.assertEqual(target.read_bytes(), b"winner\n")
                target.unlink()

    def test_late_directory_cannot_receive_a_link(self):
        for create in ("mkdir db.gz", "mkdir dir && command -p ln -s dir db.gz"):
            with self.subTest(create=create):
                self.stub("pg_dump", create + '\necho "SELECT 1;"')
                result = self.dump("db.gz")
                self.assertNotEqual(result.returncode, 0)
                directory = self.out / "db.gz"
                self.assertEqual(list(directory.iterdir()), [])
                if directory.is_symlink():
                    directory.unlink()
                else:
                    directory.rmdir()

    def test_staging_cannot_pick_the_requested_hidden_name(self):
        # Force the same suffix on every call to expose a template collision.
        self.stub(
            "mktemp",
            'if [ "$1" = -d ]; then exec /usr/bin/mktemp "$@"; fi\n'
            'file=${2%XXXXXX}abcdef\n'
            '(set -C; : > "$file") || exit 1\n'
            'echo "$file"',
        )
        for name in (".sql.abcdef", ".dump.abcdef"):
            with self.subTest(output=name):
                self.publish(name)

    def test_staging_failure_retains_status_without_export(self):
        for code in (12, 28):
            with self.subTest(code=code):
                self.stub("mktemp", f'exit {code}')
                result = self.dump("daily.sql.gz")
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(self.log.read_bytes(), b"")
                self.assertEqual(list(self.out.iterdir()), [])

    def test_failed_export_cleans_only_its_own_staging_file(self):
        for parent in ("one", "another dir"):
            with self.subTest(parent=parent):
                directory = self.out / parent
                directory.mkdir()
                other = directory / ".sql.abcdef"
                other.write_bytes(b"in progress")
                self.stub("pg_dump", "echo partial\nexit 19")
                result = self.dump(parent + "/db.sql.gz")
                self.assertEqual(result.returncode, 19, result.stderr)
                self.assertEqual(list(directory.iterdir()), [other])
                self.assertEqual(other.read_bytes(), b"in progress")


if __name__ == "__main__":
    unittest.main()
