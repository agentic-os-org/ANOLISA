"""Exercise the read-only Sentinel checks shipped with redis-admin."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Optional

SKILL = Path(__file__).resolve().parents[1] / "devops" / "redis-admin"

CLI = r"""
redis-cli() {
    printf '%s\n' "$@" >&2
    case " $* " in
        *" --raw "*) printf '%s\n' "$RAW" ;;
        *) printf '%s\n' "$REPLY" ;;
    esac
    return "$STATUS"
}
python3() { "$PYTHON" "$@"; }
"""


def record(name: str, flags: str = "master", **details: str) -> list:
    row = dict(name=name, ip="192.0.2.1", port="6379", flags=flags, **details)
    return [value for pair in row.items() for value in pair]


def summarize(reply: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "scripts/redis_sentinel.py", *args],
        cwd=SKILL,
        input=reply,
        capture_output=True,
        text=True,
        timeout=5,
    )


def listing(
    doc: str, verb: str, records: Optional[list], status: int
) -> subprocess.CompletedProcess:
    text = (SKILL / doc).read_text(encoding="utf-8")
    (line,) = (
        s
        for s in text.splitlines()
        if "redis-cli -p " in s and f" SENTINEL {verb}" in s
    )
    if line.startswith("|"):
        line = line.split("`")[1].replace(r"\|", "|")
    line = line.replace("<name>", '"$master"').replace("<master-name>", '"$master"')
    rows = records or []
    if verb == "get-master-addr-by-name":
        rows = [rows]
    return subprocess.run(
        ["bash", "-c", CLI + line],
        env={
            "PYTHON": sys.executable,
            "RAW": "\n".join(value for row in rows for value in row),
            "REPLY": json.dumps(records),
            "STATUS": str(status),
            "master": "main db",
        },
        cwd=SKILL,
        capture_output=True,
        text=True,
        timeout=5,
    )


class SentinelTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("bash"), "requires Bash")
    def test_both_guides_keep_the_second_instance_and_cli_errors(self) -> None:
        # Each of the first instance's 20 pairs takes two lines in raw RESP2.
        padding = {f"detail-{n}": str(n) for n in range(16)}
        for verb, role in (("masters", "master"), ("replicas", "slave")):
            records = [
                record("first", role, **padding),
                record("second", "s_down," + role),
            ]
            args = ["-p", "26379", "-2", "-e", "--json", "SENTINEL", verb]
            if verb == "replicas":
                args.append("main db")
            for doc in ("SKILL.md", "references/diagnostics-quickref.md"):
                with self.subTest(verb=verb, doc=doc):
                    result = listing(doc, verb, records, 0)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("s_down", result.stdout)
                    self.assertEqual(result.stderr.splitlines(), args)
                    summary, second, first = result.stdout.splitlines()
                    self.assertEqual(summary, "total=2 flagged=1 omitted=0")
                    self.assertEqual(json.loads(second)["flags"], "s_down," + role)
                    self.assertEqual(json.loads(first)["name"], "first")

                    # A failed client can still have written valid JSON.
                    failed = listing(doc, verb, records, 7)
                    self.assertEqual(failed.returncode, 7)
                    self.assertEqual(failed.stdout, "")

    @unittest.skipUnless(shutil.which("bash"), "requires Bash")
    def test_master_address_in_both_guides(self) -> None:
        verb = "get-master-addr-by-name"
        address = ["2001:db8::7", "6380"]
        for doc in ("SKILL.md", "references/diagnostics-quickref.md"):
            with self.subTest(doc=doc):
                missing = listing(doc, verb, None, 0)
                self.assertEqual(missing.returncode, 1)
                self.assertEqual(missing.stdout, "")
                self.assertIn("unknown master", missing.stderr)

                found = listing(doc, verb, address, 0)
                self.assertEqual(found.returncode, 0, found.stderr)
                self.assertEqual(found.stdout, "2001:db8::7\n6380\n")
                self.assertEqual(
                    found.stderr.splitlines(),
                    ["-p", "26379", "-2", "-e", "--json", "SENTINEL", verb, "main db"],
                )

                failed = listing(doc, verb, address, 7)
                self.assertEqual(failed.returncode, 7)
                self.assertEqual(failed.stdout, "")

    def test_master_address_requires_a_complete_pair(self) -> None:
        found = summarize('["db.example.test", "6379"]', "--master-addr")
        self.assertEqual(found.returncode, 0, found.stderr)
        self.assertEqual(found.stdout, "db.example.test\n6379\n")

        for reply in (
            [],
            ["db"],
            ["db", "6379", "extra"],
            ["", "6379"],
            ["db\nextra", "6379"],
            ["db", 6379],
            ["db", ""],
            ["db", "６３７９"],
            ["db", "0"],
            ["db", "65536"],
            ["db", "err"],
        ):
            with self.subTest(reply=reply):
                result = summarize(json.dumps(reply), "--master-addr")
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertIn("master address", result.stderr)

    def test_instance_limit_prioritizes_link_errors_and_failover(self) -> None:
        rows = [record(str(i)) for i in range(21)]
        rows.append(record("lost", "slave", **{"master-link-status": "err"}))
        rows.append(
            record("new", "master,failover_in_progress", **{"config-epoch": "8"})
        )
        result = summarize(json.dumps(rows))
        self.assertEqual(result.returncode, 0, result.stderr)
        summary, *shown = result.stdout.splitlines()
        self.assertEqual(summary, "total=23 flagged=2 omitted=3")
        self.assertEqual(len(shown), 20)
        self.assertEqual(json.loads(shown[0])["master-link-status"], "err")
        self.assertEqual(json.loads(shown[1])["config-epoch"], "8")

    def test_empty_list_is_valid(self) -> None:
        result = summarize("[]")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "total=0 flagged=0 omitted=0\n")

    def test_no_partial_summary_on_bad_reply(self) -> None:
        prefix = [record(str(i)) for i in range(20)]
        for reply in (
            "ERR No such master",
            "{}",
            json.dumps(prefix + [["name", "missing fields"]]),
            json.dumps(prefix + [record("odd") + ["key"]]),
            json.dumps(prefix + [record("duplicate") + ["flags", "slave"]]),
        ):
            with self.subTest(reply=reply[-50:]):
                result = summarize(reply)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn("Sentinel", result.stderr)


SENTINEL = SKILL / "scripts" / "redis_sentinel.py"


def run_closed_stdout(args: list, reply: bytes) -> subprocess.CompletedProcess:
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        proc = subprocess.Popen(
            [sys.executable, "-B", str(SENTINEL), *args],
            stdin=subprocess.PIPE,
            stdout=write_fd,
            stderr=subprocess.PIPE,
            cwd=SKILL,
        )
    finally:
        os.close(write_fd)
    _, err = proc.communicate(reply)
    return subprocess.CompletedProcess(proc.args, proc.returncode, b"", err)


def run_after_closing_fd1(args: list, reply: bytes) -> subprocess.CompletedProcess:
    wrapper = (
        "import os, runpy, sys; os.close(1); sys.argv = sys.argv[1:]; "
        "runpy.run_path(sys.argv[0], run_name='__main__')"
    )
    return subprocess.run(
        [sys.executable, "-B", "-c", wrapper, str(SENTINEL), *args],
        cwd=SKILL,
        input=reply,
        capture_output=True,
        timeout=5,
    )


def run_with_fd1_closed_at_start(args: list, reply: bytes) -> subprocess.CompletedProcess:
    command = "exec 1>&-; exec %s -B %s%s" % (
        shlex.quote(sys.executable),
        shlex.quote(str(SENTINEL)),
        "".join(" " + shlex.quote(arg) for arg in args),
    )
    return subprocess.run(
        ["bash", "-c", command],
        cwd=SKILL,
        input=reply,
        capture_output=True,
        timeout=5,
    )


class SentinelStdoutFailureTests(unittest.TestCase):
    REPLY = json.dumps([record("m1")]).encode("utf-8")
    ADDRESS = json.dumps(["192.0.2.1", "6379"]).encode("utf-8")

    def assert_reported(self, result: subprocess.CompletedProcess) -> None:
        errors = result.stderr.decode("utf-8", "replace")
        self.assertEqual(result.returncode, 1, errors)
        self.assertEqual(errors.count("error: cannot write Sentinel summary:"), 1, errors)
        self.assertNotIn("Traceback", errors)
        self.assertNotIn("Exception ignored", errors)

    @unittest.skipUnless(os.name == "posix", "closing stdout needs POSIX descriptors")
    def test_closed_stdout_pipe_reports_failure_in_both_modes(self) -> None:
        for args, reply in (([], self.REPLY), (["--master-addr"], self.ADDRESS)):
            with self.subTest(args=args):
                self.assert_reported(run_closed_stdout(args, reply))

    @unittest.skipUnless(os.name == "posix", "closing stdout needs POSIX descriptors")
    def test_fd1_closed_after_startup_reports_failure_in_both_modes(self) -> None:
        for args, reply in (([], self.REPLY), (["--master-addr"], self.ADDRESS)):
            with self.subTest(args=args):
                self.assert_reported(run_after_closing_fd1(args, reply))

    @unittest.skipUnless(shutil.which("bash"), "requires Bash")
    def test_fd1_closed_at_start_reports_failure_in_both_modes(self) -> None:
        for args, reply in (([], self.REPLY), (["--master-addr"], self.ADDRESS)):
            with self.subTest(args=args):
                self.assert_reported(run_with_fd1_closed_at_start(args, reply))
