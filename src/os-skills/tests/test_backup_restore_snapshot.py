#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Exercise the documented ECS snapshot commands without calling cloud services."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

DOC = (
    Path(__file__).resolve().parents[1]
    / "system-admin/backup-restore/references/aliyun-snapshot.md"
)


class EcsResourceIdTests(unittest.TestCase):
    def test_shell_receives_exact_id_regardless_of_stdout_encoding(self) -> None:
        scripts = DOC.parents[1] / "scripts"
        cases = (
            (["ecs_snapshot_id.py"], "SnapshotId", "s-created"),
            (["ecs_backup_id.py", "CreateImage"], "ImageId", "m-image"),
            (["ecs_backup_id.py", "CopySnapshot"], "SnapshotId", "s-copy"),
        )
        for args, field, value in cases:
            for encoding in ("utf-8-sig", "utf-16"):
                with self.subTest(args=args, encoding=encoding):
                    result = subprocess.run(
                        [sys.executable, "-B", *args],
                        cwd=scripts,
                        input=json.dumps({field: value}).encode("utf-8"),
                        capture_output=True,
                        env={**os.environ, "PYTHONIOENCODING": encoding},
                        check=False,
                        timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, (value + "\n").encode("ascii"))


# The CLI returns one page by default. Its pager merges the nested array
# before the shell can display a plan or request any snapshots.
STUBS = r"""
curl() {
    case "$*" in
        *region-id) echo cn-hangzhou ;;
        *instance-id) echo i-local ;;
        *) return 1 ;;
    esac
}
aliyun() {
    case "$2" in
        DescribeDisks)
            [[ " $* " == *" --InstanceId i-local "* ]] || return 6
            if [[ " $* " == *" --MaxResults "* && " $* " == *" --pager path=Disks.Disk "* ]]; then
                printf '%s\n' "$PAGES"
                return "$STATUS"
            fi
            printf '%s\n' "$FIRST"
            ;;
        CreateSnapshot)
            while [[ "$1" != --DiskId ]]; do shift; done
            echo "$2" >> calls
            if [[ -z "$TEST_DISK" || "$2" == "$TEST_DISK" ]]; then
                printf '%s\n' "$TEST_REPLY"
                return "$TEST_STATUS"
            fi
            echo '{"SnapshotId":"s-test"}'
            ;;
        CreateDisk)
            echo CreateDisk >> calls
            printf '%s\n' "$TEST_REPLY"
            return "$TEST_STATUS"
            ;;
        AttachDisk)
            echo "$*" >> calls
            return "$ATTACH_STATUS"
            ;;
        *) return 8 ;;
    esac
}
"""


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires Bash")
class SnapshotInventoryTests(unittest.TestCase):
    def run_example(
        self,
        ids: list[str] | None = None,
        answer: str = "y",
        status: int = 0,
        *,
        reply: str = '{"SnapshotId":"s-valid"}',
        create_status: int = 0,
        with_reader: bool = True,
        io_encoding: str = "utf-8",
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        def response(values: list[str]) -> str:
            disks = [{"DiskId": key} for key in values]
            return json.dumps({"Disks": {"Disk": disks or None}})

        single = ids is None
        heading = "对单块云盘创建快照" if single else "批量备份实例所有云盘"
        section = DOC.read_text(encoding="utf-8").split(f"### {heading}\n", 1)[1]
        ids = ids or []
        script = section.split("```bash\n", 1)[1].split("```", 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            if with_reader:
                Path(tmp, "scripts").symlink_to(DOC.parents[1] / "scripts")
            calls = Path(tmp) / "calls"
            calls.touch()
            result = subprocess.run(
                ["bash", "-c", STUBS + script],
                cwd=tmp,
                input=answer + "\n",
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
                env={
                    "HOME": tmp,
                    "PATH": os.environ["PATH"],
                    "REGION": "cn-hangzhou",
                    "INSTANCE_ID": "i-local",
                    "FIRST": response(ids[:10]),
                    "PAGES": response(ids),
                    "STATUS": str(status),
                    "TEST_DISK": "" if single else "d-2",
                    "TEST_REPLY": reply,
                    "TEST_STATUS": str(create_status),
                    "PYTHONIOENCODING": io_encoding,
                },
            )
            return result, calls.read_text().splitlines()

    def test_missing_reader_never_starts_a_snapshot(self) -> None:
        for ids in (None, ["d-1"]):
            with self.subTest(ids=ids):
                result, calls = self.run_example(ids, with_reader=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("backup-restore", result.stderr)
                self.assertEqual(calls, [])

    def test_single_confirmation_and_valid_response(self) -> None:
        cancelled, calls = self.run_example(answer="n")
        self.assertEqual(cancelled.returncode, 0, cancelled.stderr)
        self.assertEqual(calls, [])
        result, calls = self.run_example()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 1)
        self.assertIn("s-valid", result.stdout)

    def test_bom_prefixed_create_snapshot_reply_is_accepted(self) -> None:
        result, calls = self.run_example(reply='\ufeff{"SnapshotId":"s-valid"}')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 1)
        self.assertIn("s-valid", result.stdout)

    def test_single_snapshot_id_ignores_stdio_encoding(self) -> None:
        for encoding in ("utf-8-sig", "utf-16"):
            with self.subTest(encoding=encoding):
                result, calls = self.run_example(io_encoding=encoding)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(calls), 1)
                self.assertIn("快照 ID：s-valid", result.stdout)

    def test_batch_passes_exact_disk_ids_to_create_snapshot(self) -> None:
        ids = ["d-1", "d-2"]
        for encoding in ("utf-8-sig", "utf-16"):
            with self.subTest(encoding=encoding):
                result, calls = self.run_example(ids, io_encoding=encoding)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls, ids)

    def test_single_requires_success_and_an_unambiguous_id(self) -> None:
        for status, reply in (
            (9, '{"SnapshotId":"s-stale"}'),
            (0, "invalid"),
            (0, "{}"),
            (0, '{"SnapshotId":null}'),
            (0, '{"SnapshotId":123}'),
            (0, '{"SnapshotId":" "}'),
            (0, '{"SnapshotId":"d-wrong"}'),
            (0, '{"SnapshotId":"s-one","other":NaN}'),
            (0, r'{"SnapshotId":"s-one","\u0053napshotId":"s-two"}'),
        ):
            with self.subTest(status=status, reply=reply):
                result, calls = self.run_example(reply=reply, create_status=status)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(len(calls), 1)
                self.assertNotIn("[OK]", result.stdout)
                self.assertNotIn("s-stale", result.stdout)
                self.assertIn(calls[0], result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_batch_stops_at_first_unconfirmed_disk(self) -> None:
        for status, reply in (
            (9, '{"SnapshotId":"s-stale"}'),
            (0, '{"SnapshotId":null}'),
        ):
            with self.subTest(status=status):
                result, calls = self.run_example(
                    ["d-1", "d-2", "d-3"], reply=reply, create_status=status
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, ["d-1", "d-2"])
                self.assertIn("s-test", result.stdout)
                self.assertEqual(result.stdout.count("[已提交]"), 1)
                self.assertIn("d-2", result.stderr)

    def test_full_inventory_is_shown_before_confirmation(self):
        ids = [f"d-{n}" for n in range(51)]
        cancelled, calls = self.run_example(ids, answer="n")
        self.assertEqual(cancelled.returncode, 0, cancelled.stderr)
        self.assertIn("d-50", cancelled.stdout.splitlines())
        self.assertEqual(calls, [])
        confirmed, calls = self.run_example(ids)
        self.assertEqual(confirmed.returncode, 0, confirmed.stderr)
        self.assertEqual(calls, ids)

    def test_failed_page_or_invalid_inventory_never_starts_a_snapshot(self):
        cases = [(["d-1"], 1), (["d-1", "d-1"], 0), (["d-1", ""], 0), (["d-1 d-2"], 0)]
        for ids, status in cases:
            with self.subTest(ids=ids, status=status):
                result, calls = self.run_example(ids, status=status)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, [])

    def test_empty_inventory_has_no_targets(self):
        result, calls = self.run_example([])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [])


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires Bash")
class SnapshotRestoreTests(unittest.TestCase):
    def restore(
        self,
        reply: str = '{"DiskId":"d-restored","RequestId":"test"}',
        *,
        create_status: int = 0,
        attach_status: int = 0,
        answers: str = "y\ny\n",
        io_encoding: str = "utf-8",
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        section = DOC.read_text(encoding="utf-8").split("### 从快照新建云盘", 1)[1]
        script = section.split("```bash\n", 1)[1].split("```", 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            calls.touch()
            result = subprocess.run(
                ["bash", "-c", STUBS + script],
                cwd=tmp,
                input=answers,
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
                env={
                    "HOME": tmp,
                    "PATH": os.environ["PATH"],
                    "REGION": "cn-hangzhou",
                    "ZONE": "cn-hangzhou-b",
                    "INSTANCE_ID": "i-local",
                    "TEST_REPLY": reply,
                    "TEST_STATUS": str(create_status),
                    "ATTACH_STATUS": str(attach_status),
                    "PYTHONIOENCODING": io_encoding,
                },
            )
            return result, calls.read_text().splitlines()

    def test_unconfirmed_creation_never_attaches(self) -> None:
        for status, reply in (
            (9, '{"DiskId":"d-stale"}'),
            (0, "invalid"),
            (0, "{}"),
            (0, '{"DiskId":null}'),
            (0, '{"DiskId":123}'),
            (0, '{"DiskId":"s-wrong"}'),
            (0, '{"DiskId":"d-one","other":NaN}'),
            (0, r'{"DiskId":"d-one\n"}'),
            (0, r'{"DiskId":"d-one","Disk\u0049d":"d-two"}'),
        ):
            with self.subTest(status=status, reply=reply):
                result, calls = self.restore(reply, create_status=status)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(calls, ["CreateDisk"])
                self.assertNotIn("[OK]", result.stdout)
                self.assertIn("restored-", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_cancel_before_each_request(self) -> None:
        for answers, expected in (("n\n", []), ("y\nn\n", ["CreateDisk"])):
            with self.subTest(answers=answers):
                result, calls = self.restore(answers=answers)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls, expected)

    def test_failed_attachment_reports_disk_for_recovery(self) -> None:
        result, calls = self.restore(attach_status=7)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(calls), 2)
        self.assertIn("d-restored", result.stderr)
        self.assertNotIn("挂载请求已提交", result.stdout)
        self.assertNotIn("云盘已挂载", result.stdout)

    def test_attach_receives_exact_disk_id_regardless_of_stdio_encoding(self) -> None:
        for encoding in ("utf-8-sig", "utf-16"):
            with self.subTest(encoding=encoding):
                result, calls = self.restore(io_encoding=encoding)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(calls), 2)
                flags = _parse_flags(calls[1].split()[2:])
                self.assertEqual(flags.get("--DiskId"), ["d-restored"])

    def test_attach_only_the_returned_disk(self) -> None:
        result, calls = self.restore()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls[0], "CreateDisk")
        self.assertEqual(len(calls), 2)
        self.assertIn("ecs AttachDisk ", calls[1])
        self.assertIn("--InstanceId i-local", calls[1])
        self.assertIn("--DiskId d-restored", calls[1])
        self.assertIn("挂载请求已提交", result.stdout)
        self.assertNotIn("云盘已挂载", result.stdout)


RECORD_ALIYUN_STUB = r"""
hostname() { echo test-host; }
aliyun() {
    "$TEST_PYTHON" -c '
import json, sys
with open(sys.argv[1], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[2:]) + "\n")
' "$CALLS_FILE" "$@"
    case "$2" in
        CreateAutoSnapshotPolicy)
            echo '{"AutoSnapshotPolicyId":"sp-test"}'
            ;;
        ApplyAutoSnapshotPolicy)
            echo '{"RequestId":"req-apply"}'
            ;;
        DescribeAutoSnapshotPolicyEx)
            echo 'AutoSnapshotPolicyId | Status'
            ;;
        CreateImage|CopySnapshot)
            printf '%s\n' "$TEST_REPLY"
            return "$TEST_STATUS"
            ;;
        DescribeImages) return 0 ;;
        *)
            echo "unexpected api: $2" >&2
            return 2
            ;;
    esac
}
"""


def _extract_bash_block(heading: str) -> str:
    text = DOC.read_text(encoding="utf-8")
    parts = re.split(rf"(?m)^##+ {re.escape(heading)}$\n", text, maxsplit=1)
    if len(parts) != 2:
        raise AssertionError(f"heading not found: {heading}")
    match = re.search(r"```bash\n(.*?)```", parts[1], re.S)
    if match is None:
        raise AssertionError(f"bash block not found under: {heading}")
    return match.group(1)


def _parse_flags(tokens: list[str]) -> dict[str, list[str]]:
    flags: dict[str, list[str]] = {}
    current: str | None = None
    for token in tokens:
        if token.startswith("--"):
            current = token
            flags.setdefault(current, [])
        elif current is not None:
            flags[current].append(token)
    return flags


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires Bash")
class SnapshotPolicyAndCopyCliTests(unittest.TestCase):
    def _run_section(
        self,
        heading: str,
        *,
        answer: str = "",
        extra_env: dict[str, str] | None = None,
        standalone: bool = False,
        with_reader: bool = True,
    ) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
        script = _extract_bash_block(heading)
        # Standalone examples must detect pipeline failures on their own.
        options = "" if standalone else "set -euo pipefail\n"
        with tempfile.TemporaryDirectory() as tmp:
            if with_reader:
                Path(tmp, "scripts").symlink_to(DOC.parents[1] / "scripts")
            calls_file = Path(tmp) / "calls.jsonl"
            calls_file.touch()
            env = {
                "HOME": tmp,
                "PATH": os.environ["PATH"],
                "TEST_PYTHON": sys.executable,
                "CALLS_FILE": str(calls_file),
                "INSTANCE_ID": "i-local",
                "TEST_REPLY": '{"SnapshotId":"s-copied"}',
                "TEST_STATUS": "0",
                "REGION": "cn-hangzhou",
            }
            if extra_env:
                env.update(extra_env)
            result = subprocess.run(
                ["bash", "-c", options + RECORD_ALIYUN_STUB + script],
                cwd=tmp,
                input=answer,
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
                env=env,
            )
            calls = [
                json.loads(line)
                for line in calls_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            return result, calls

    SUBMISSIONS = (
        ("镜像备份（整机备份）", "CreateImage", "ImageId", "m-valid"),
        ("快照跨地域复制", "CopySnapshot", "SnapshotId", "s-valid"),
    )

    def test_cancel_or_missing_reader_never_submits_a_request(self) -> None:
        for heading, action, _, _ in self.SUBMISSIONS:
            with self.subTest(action=action):
                result, calls = self._run_section(
                    heading, answer="n\n", standalone=True
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(calls, [])
                result, calls = self._run_section(
                    heading, answer="y\n", standalone=True, with_reader=False
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("backup-restore", result.stderr)
                self.assertEqual(calls, [])

    def test_unconfirmed_submissions_stop_before_status_queries(self) -> None:
        for heading, action, field, value in self.SUBMISSIONS:
            for status, reply in (
                (9, json.dumps({field: value})),
                (0, "not JSON"),
                (0, "{}"),
                (0, "[]"),
                (0, json.dumps({field: None})),
                (0, json.dumps({field: "d-wrong"})),
                (0, json.dumps({field: value + "\n"})),
                (0, f'{{"{field}":"{value}","{field}":"{value}"}}'),
                (0, f'{{"{field}":"{value}","other":NaN}}'),
            ):
                with self.subTest(action=action, status=status, reply=reply):
                    result, calls = self._run_section(
                        heading,
                        answer="y\n",
                        standalone=True,
                        extra_env={"TEST_REPLY": reply, "TEST_STATUS": str(status)},
                    )
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertEqual([call[1] for call in calls], [action])
                    self.assertNotIn("[OK]", result.stdout)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertIn("核对", result.stderr)

    def test_confirmed_submissions_report_the_returned_resource(self) -> None:
        for heading, action, field, value in self.SUBMISSIONS:
            with self.subTest(action=action):
                result, calls = self._run_section(
                    heading,
                    answer="y\n",
                    standalone=True,
                    extra_env={
                        "TEST_REPLY": "\ufeff" + json.dumps({field: value}),
                        "PYTHONIOENCODING": "utf-8-sig",
                    },
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(value, result.stdout)
                self.assertNotIn("\ufeff", result.stdout)
                self.assertIn("[OK]", result.stdout)
                self.assertEqual(calls[0][:2], ["ecs", action])
                if action == "CreateImage":
                    self.assertEqual(len(calls), 2)
                    self.assertEqual(calls[1][:2], ["ecs", "DescribeImages"])
                    flags = _parse_flags(calls[1][2:])
                    self.assertEqual(flags.get("--ImageId"), [value])
                else:
                    self.assertEqual(len(calls), 1)

    def test_create_auto_snapshot_policy_passes_required_region_id(self) -> None:
        result, calls = self._run_section("创建自动快照策略")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("sp-test", result.stdout)
        self.assertEqual(len(calls), 1)
        argv = calls[0]
        self.assertEqual(argv[:2], ["ecs", "CreateAutoSnapshotPolicy"])
        flags = _parse_flags(argv[2:])
        self.assertEqual(flags.get("--region"), ["cn-hangzhou"])
        self.assertEqual(flags.get("--regionId"), ["cn-hangzhou"])
        self.assertEqual(json.loads(flags["--timePoints"][0]), ["2"])
        self.assertEqual(
            json.loads(flags["--repeatWeekdays"][0]),
            ["1", "2", "3", "4", "5", "6", "7"],
        )
        self.assertEqual(flags.get("--retentionDays"), ["7"])

    def test_apply_auto_snapshot_policy_passes_required_region_id(self) -> None:
        result, calls = self._run_section(
            "将策略应用到云盘",
            extra_env={"POLICY_ID": "sp-test", "DISK_ID": "d-test"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("d-test", result.stdout)
        self.assertEqual(len(calls), 1)
        argv = calls[0]
        self.assertEqual(argv[:2], ["ecs", "ApplyAutoSnapshotPolicy"])
        flags = _parse_flags(argv[2:])
        self.assertEqual(flags.get("--region"), ["cn-hangzhou"])
        self.assertEqual(flags.get("--regionId"), ["cn-hangzhou"])
        self.assertEqual(flags.get("--autoSnapshotPolicyId"), ["sp-test"])
        self.assertEqual(json.loads(flags["--diskIds"][0]), ["d-test"])

    def test_describe_auto_snapshot_policy_uses_valid_api_casing(self) -> None:
        result, calls = self._run_section("查看现有策略")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 1)
        argv = calls[0]
        self.assertEqual(argv[:2], ["ecs", "DescribeAutoSnapshotPolicyEx"])
        flags = _parse_flags(argv[2:])
        self.assertEqual(flags.get("--region"), ["cn-hangzhou"])
        output_fields = flags.get("--output", [])
        self.assertTrue(any(f.startswith("cols=") for f in output_fields), output_fields)
        self.assertIn("rows=AutoSnapshotPolicies.AutoSnapshotPolicy", output_fields)

    def test_copy_snapshot_passes_required_destination_description(self) -> None:
        cancelled, calls = self._run_section("快照跨地域复制", answer="n\n")
        self.assertEqual(cancelled.returncode, 0, cancelled.stderr)
        self.assertEqual(calls, [])

        result, calls = self._run_section("快照跨地域复制", answer="y\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("s-copied", result.stdout)
        self.assertEqual(len(calls), 1)
        argv = calls[0]
        self.assertEqual(argv[:2], ["ecs", "CopySnapshot"])
        flags = _parse_flags(argv[2:])
        self.assertEqual(flags.get("--region"), ["cn-hangzhou"])
        self.assertEqual(len(flags.get("--SnapshotId", [])), 1)
        self.assertEqual(len(flags.get("--DestinationRegionId", [])), 1)
        self.assertEqual(len(flags.get("--DestinationSnapshotName", [])), 1)
        desc_vals = flags.get("--DestinationSnapshotDescription", [])
        self.assertEqual(len(desc_vals), 1, f"missing --DestinationSnapshotDescription in {argv}")
        desc = desc_vals[0]
        self.assertGreaterEqual(len(desc), 2)
        self.assertLessEqual(len(desc), 256)
        self.assertFalse(desc.startswith(("http://", "https://")))


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires Bash")
class SnapshotPolicyTests(unittest.TestCase):
    def run_policy(
        self, reply: str, create: int = 0, apply: int = 0, *, io_encoding: str = "utf-8"
    ) -> subprocess.CompletedProcess[str]:
        steps = [
            _extract_bash_block("创建自动快照策略"),
            _extract_bash_block("将策略应用到云盘"),
        ]
        stub = """
aliyun() {
    case "$2" in
        CreateAutoSnapshotPolicy) echo "$REPLY"; return "$CREATE_RC" ;;
        ApplyAutoSnapshotPolicy) echo "apply $*"; return "$APPLY_RC" ;;
        *) return 9 ;;
    esac
}
"""
        return subprocess.run(
            ["bash", "-c", stub + "\n".join(steps)],
            capture_output=True,
            text=True,
            input="y\ny\n",
            timeout=10,
            env={
                "PATH": os.environ["PATH"],
                "REGION": "cn-test",
                "DISK_ID": "d-test",
                "REPLY": reply,
                "CREATE_RC": str(create),
                "APPLY_RC": str(apply),
                "PYTHONIOENCODING": io_encoding,
            },
        )

    def test_unconfirmed_policy_never_reaches_apply(self) -> None:
        for status, reply in (
            (9, '{"AutoSnapshotPolicyId":"sp-stale"}'),
            (0, "not JSON"),
            (0, "{}"),
            (0, '{"AutoSnapshotPolicyId":null}'),
            (0, '{"AutoSnapshotPolicyId":"d-wrong"}'),
            (0, '{"AutoSnapshotPolicyId":"sp-a","other":NaN}'),
            (0, '{"AutoSnapshotPolicyId":"sp-a","AutoSnapshotPolicyId":"sp-b"}'),
        ):
            with self.subTest(status=status, reply=reply):
                result = self.run_policy(reply, create=status)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("apply ", result.stdout)
                self.assertNotIn("[OK]", result.stdout)
                self.assertNotIn("Traceback", result.stderr)

    def test_apply_receives_exact_policy_id_regardless_of_stdio_encoding(self) -> None:
        for encoding in ("utf-8-sig", "utf-16"):
            with self.subTest(encoding=encoding):
                result = self.run_policy(
                    '{"AutoSnapshotPolicyId":"sp-new"}', io_encoding=encoding
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                applied = [
                    line
                    for line in result.stdout.splitlines()
                    if line.startswith("apply ")
                ]
                self.assertEqual(len(applied), 1)
                flags = _parse_flags(applied[0].split()[3:])
                self.assertEqual(flags.get("--autoSnapshotPolicyId"), ["sp-new"])

    def test_application_reports_cli_result(self) -> None:
        for status in (7, 0):
            with self.subTest(status=status):
                result = self.run_policy(
                    '{"AutoSnapshotPolicyId":"sp-new"}', apply=status
                )
                self.assertIn("--autoSnapshotPolicyId sp-new", result.stdout)
                self.assertIn('--diskIds ["d-test"]', result.stdout)
                if status:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn("[OK] 自动快照策略已应用", result.stdout)
                    self.assertIn("d-test", result.stderr)
                    self.assertIn("sp-new", result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("[OK] 自动快照策略已应用", result.stdout)


if __name__ == "__main__":
    unittest.main()
