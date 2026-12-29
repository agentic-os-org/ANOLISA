# SPDX-License-Identifier: Apache-2.0
"""Exercise storage-resize examples without contacting ECS or touching disks."""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "system-admin" / "storage-resize"
DATA_ID = "disk-bp1234567890abcdef"
DISK = {"DiskId": "d-demo", "Size": 40, "Category": "cloud_essd"}
DATA = {"DiskId": DATA_ID, "Size": 100, "Device": "/dev/vdb"}
COMPACT = {"separators": (",", ":")}


def reply(*rows: object, **options: object) -> str:
    return json.dumps({"Disks": {"Disk": rows}}, **options)


def block(page: str, heading: str) -> str:
    text = (ROOT / page).read_text(encoding="utf-8")
    if heading + "\n" not in text:
        return ""
    section = text.split(heading + "\n", 1)[1]
    return section.split("```bash\n", 1)[1].split("```", 1)[0]


def cloud_steps(page: str, heading: str) -> str:
    script = block(page, heading)
    cloud, _ = re.split(r"(?m)^# =+ 步骤 \d+: OS 内重新扫描", script, maxsplit=1)
    return cloud + "echo OS_STAGE\n"


REFERENCE = cloud_steps("reference.md", "### 系统盘扩容脚本（增强版）")
SYSTEM = cloud_steps("examples.md", "## 示例一：系统盘在线扩容（NVMe 设备）")
DATA_DISK = cloud_steps("examples.md", "## 示例二：数据盘在线扩容")
SNAPSHOT = block("examples.md", "## 示例四：创建快照后备份再扩容")
SKILL = block("SKILL.md", "### 步骤 1: 云平台扩容（使用 aliyun-ecs skill）")
HELPERS = block("reference.md", "### 云盘查询函数")

# FD 3 preserves argument boundaries through command substitutions. Each query
# consumes one response name from the same input stream, even in a subshell.
STUBS = r"""
exec 3>&1
curl() { case "$2" in */instance-id) echo i-test ;; *) echo cn-test ;; esac; }
date() { echo FIXED; }
cat() { echo test-uuid; }
sleep() { :; }
aliyun() {
    local IFS=$'\t'
    printf 'CALL\t%s\n' "$*" >&3
    case "$2" in
        DescribeDisks)
            if [[ -n "${ALL_PAGES:-}" ]]; then
                if [[ " $* " == *$'\t--pager\tpath=Disks.Disk\t'* ]]; then
                    printf '%s\n' "$ALL_PAGES"
                else
                    printf '%s\n' "$FIRST_PAGE"
                fi
                return "$STATUS"
            fi
            read -r response || return 99
            printf '%s\n' "${!response}"
            return "$STATUS" ;;
        ResizeDisk) printf '%s\n' "$RESIZE_REPLY" ;;
        CreateSnapshot) : ;;
        *) return 98 ;;
    esac
}
"""


class DescribeDisksTests(unittest.TestCase):
    def run_steps(
        self,
        steps: str,
        initial: str,
        after: str = "",
        status: int = 0,
        *,
        resize_reply: str = '{"RequestId": "request"}',
    ) -> subprocess.CompletedProcess:
        script = steps.replace("set -e\n", "set -e\n" + HELPERS, 1)
        result = subprocess.run(
            ["bash", "-c", STUBS + script],
            env={
                "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
                "INITIAL": initial,
                "RESIZE_REPLY": resize_reply,
                "AFTER": after,
                "STATUS": str(status),
            },
            input="INITIAL\nAFTER\n",
            text=True,
            capture_output=True,
            timeout=5,
        )
        calls = re.findall(r"^CALL\tecs\t(.*)$", result.stdout, re.M)
        self.calls = [call.split("\t") for call in calls]
        self.actions = [call[0] for call in self.calls]
        self.assertNotIn("integer expression", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def test_encodings_keep_the_same_disk_and_arguments(self) -> None:
        other = dict(DISK, DiskId="d-wrong", Size=90, Category="wrong")
        doc = {"other": other, "Disks": {"Disk": [DISK]}}
        after = reply(DATA, dict(DISK, Size=90), **COMPACT)
        expected = [
            "DescribeDisks --RegionId cn-test --MaxResults 50 --pager path=Disks.Disk --InstanceId i-test --DiskType system",
            "CreateSnapshot --DiskId d-demo --SnapshotName pre-resize-FIXED",
            "ResizeDisk --DiskId d-demo --NewSize 90 --RegionId cn-test "
            "--ClientToken test-uuid",
            'DescribeDisks --RegionId cn-test --MaxResults 50 --pager path=Disks.Disk --DiskIds ["d-demo"]',
        ]
        for options in ({}, COMPACT, {"indent": 2, "sort_keys": True}):
            with self.subTest(options=options):
                result = self.run_steps(REFERENCE, json.dumps(doc, **options), after)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("OS_STAGE", result.stdout)
                self.assertIn("cloud_essd", result.stdout)
                self.assertEqual(self.calls, [line.split() for line in expected])

    def test_resize_reports_only_the_top_level_request_id(self) -> None:
        for raw in (
            '{"RequestId":"req-123"}',
            '{"other":{"RequestId": "old"},"RequestId":"req-123"}',
            json.dumps({"RequestId": "req-123"}, indent=2),
        ):
            with self.subTest(raw=raw):
                result = self.run_steps(
                    REFERENCE, reply(DISK), reply(dict(DISK, Size=90)), resize_reply=raw
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("RequestID: req-123\n", result.stdout)
                self.assertNotIn("old", result.stdout)
                self.assertIn("OS_STAGE", result.stdout)

    def test_ambiguous_resize_reply_stops_before_os_changes(self) -> None:
        for raw in (
            "{}",
            "not JSON",
            '{"RequestId":null}',
            '{"RequestId":""}',
            '{"RequestId":42}',
            '{"RequestId":" "}',
            '{"RequestId":"one","RequestId":"two"}',
        ):
            with self.subTest(raw=raw):
                result = self.run_steps(
                    REFERENCE, reply(DISK), reply(dict(DISK, Size=90)), resize_reply=raw
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("d-demo", result.stderr)
                self.assertNotIn("OS_STAGE", result.stdout)
                self.assertEqual(
                    self.actions, ["DescribeDisks", "CreateSnapshot", "ResizeDisk"]
                )

    def test_at_or_above_target_stops_before_changes(self) -> None:
        cases = [
            (REFERENCE, DISK, 90),
            (SYSTEM, DISK, 90),
            (SKILL, DISK, 90),
            (SNAPSHOT, {"DiskId": "d-bp1234567890abcdef"}, 90),
            (DATA_DISK, DATA, 200),
        ]
        for steps, disk, goal in cases:
            for size, options in ((goal, {}), (goal, COMPACT), (goal + 10, COMPACT)):
                with self.subTest(disk=disk, size=size, options=options):
                    raw = reply(dict(disk, Size=size), **options)
                    result = self.run_steps(steps, raw)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertNotIn("OS_STAGE", result.stdout)
                    self.assertEqual(self.actions, ["DescribeDisks"])

    def test_data_disk_matches_by_id_and_keeps_its_device(self) -> None:
        other = dict(DATA, DiskId="d-other", Size=500, Device="/dev/vdc")
        after = reply({"DiskId": DATA_ID, "Size": 200})
        result = self.run_steps(DATA_DISK, reply(other, DATA, **COMPACT), after)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("/dev/vdb", result.stdout)
        self.assertNotIn("/dev/vdc", result.stdout)
        self.assertIn("OS_STAGE", result.stdout)
        query = f'DescribeDisks --RegionId cn-hangzhou --MaxResults 50 --pager path=Disks.Disk --DiskIds ["{DATA_ID}"]'
        resize = f"ResizeDisk --DiskId {DATA_ID} --NewSize 200 --RegionId cn-hangzhou"
        self.assertEqual(self.calls, [query.split(), resize.split(), query.split()])

    def test_invalid_replies_stop_before_changes(self) -> None:
        invalid = ["", "{", "[]", "{}", '{"Disks":{"Disk":{}}}', reply(), reply(None)]
        invalid += [reply(DISK, DISK), reply(dict(DISK, extra=float("nan")))]
        invalid += [reply(DISK).replace('"Size": 40', '"Size": 90, "Size": 40')]
        for key in DISK:
            invalid.append(reply({k: v for k, v in DISK.items() if k != key}))
        sizes = (None, True, 0, -1, 1.5, "40", 2**63)
        invalid += [reply(dict(DISK, Size=s)) for s in sizes]
        invalid += [reply(dict(DISK, DiskId=i)) for i in ("", " ", "d-a\nb", 1)]
        for raw in invalid:
            with self.subTest(raw=raw):
                result = self.run_steps(REFERENCE, raw)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("DescribeDisks", result.stderr)
                self.assertNotIn("云盘 ID", result.stdout)
                self.assertEqual(self.actions, ["DescribeDisks"])

    def test_required_fields_belong_to_the_selected_record(self) -> None:
        other = dict(DATA, DiskId="d-other")
        for raw in (
            reply(other),
            reply(DATA, DATA),
            reply(other, {"DiskId": DATA_ID, "Size": 100}),
            reply(other, {"DiskId": DATA_ID, "Device": "/dev/vdc"}),
            reply(dict(DATA, Device="/dev/vdb\t/dev/vdc")),
            reply(dict(DATA, Device="/dev/vdb /dev/vdc")),
            reply(dict(DATA, Device="/dev/vdb ")),
        ):
            with self.subTest(raw=raw):
                result = self.run_steps(DATA_DISK, raw)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("DescribeDisks", result.stderr)
                self.assertEqual(self.actions, ["DescribeDisks"])

    def test_recheck_requires_original_disk_at_target(self) -> None:
        target = dict(DISK, Size=90)
        wrong = reply(dict(target, DiskId="d-other"))
        expected = ["DescribeDisks", "ResizeDisk", "DescribeDisks"]
        for after in ("{", reply(), wrong, reply(target, target), reply(DISK)):
            with self.subTest(after=after):
                result = self.run_steps(SYSTEM, reply(DISK), after)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("OS_STAGE", result.stdout)
                self.assertEqual(self.actions, expected)

    def test_verify_resize_rejects_non_numeric_target(self) -> None:
        for target in ("", "abc"):
            with self.subTest(target=target):
                script = "set -e\n" + HELPERS + f"verify_resize d-demo '{target}'\n"
                result = subprocess.run(
                    ["bash", "-c", STUBS + script],
                    env={
                        "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
                        "INITIAL": reply(DISK),
                        "AFTER": reply(DISK),
                        "STATUS": "0",
                    },
                    input="INITIAL\nAFTER\n",
                    text=True,
                    capture_output=True,
                    timeout=5,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("numeric", result.stderr)

    def test_failed_query_cannot_supply_valid_looking_output(self) -> None:
        result = self.run_steps(REFERENCE, reply(DISK), status=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.actions, ["DescribeDisks"])

    def test_paged_disk_lookup_finds_disk_beyond_first_page(self) -> None:
        first = reply(DISK)
        all_pages = reply(DISK, DATA)
        script = "set -e\n" + HELPERS + f"read_disk id {DATA_ID}\n"
        result = subprocess.run(
            ["bash", "-c", STUBS + script],
            env={
                "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
                "REGION_ID": "cn-test",
                "FIRST_PAGE": first,
                "ALL_PAGES": all_pages,
                "STATUS": "0",
            },
            input="",
            text=True,
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"{DATA_ID}\t100", result.stdout)


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("findmnt"), "needs findmnt")
class ResizeMountTests(unittest.TestCase):
    auto = block("SKILL.md", "### 3. 自动化脚本")

    def run_local(self, script: str, mounts: str, fs: str = "xfs") -> subprocess.CompletedProcess:
        self.assertNotIn("aliyun ecs", script)
        self.assertNotIn("/sys/", script)
        stubs = r"""
set -e
table=$1
fs=$2
set -- vdb 1 200
DEVICE=nvme0n1 BASE_DEVICE=vdb PART_DEV=/dev/vdb1 MOUNTPOINT=/data
findmnt() { command findmnt --kernel --tab-file "$table" "$@"; }
lsblk() { echo "$fs"; }
df() {
    if [[ "$1" == / ]]; then echo '/dev/nvme0n1p3 100 20 80 20% /'
    else echo '/dev/vdb1 100 20 80 20% /srv/team data'; fi
}
growpart() { echo "GROW $*"; }
xfs_growfs() { printf 'XFS <%s>\n' "$@"; }
resize2fs() { echo "EXT $*"; }
"""
        with tempfile.TemporaryDirectory() as tmp:
            table = Path(tmp) / "mountinfo"
            table.write_text(mounts, encoding="utf-8")
            return subprocess.run(
                ["bash", "-c", stubs + script, "test", str(table), fs],
                text=True,
                capture_output=True,
                timeout=5,
            )

    def test_xfs_path_with_spaces_is_one_argument(self) -> None:
        result = self.run_local(self.auto, "25 1 252:17 / /srv/team\\040data rw - xfs /dev/vdb1 rw\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("GROW /dev/vdb 1", result.stdout.splitlines())
        self.assertIn("XFS </srv/team data>", result.stdout.splitlines())

    def test_missing_readonly_or_ambiguous_xfs_stops_before_growpart(self) -> None:
        mount = "25 1 252:17 / /data rw - xfs /dev/vdb1 rw\n"
        for rows in (
            "",
            mount.replace("rw", "ro"),
            mount + "26 1 252:17 / /copy rw - xfs /dev/vdb1 rw\n",
            mount + "26 25 0:28 / /data rw - tmpfs none rw\n",
            mount + "26 25 252:33 / /data rw - xfs /dev/vdc1 rw\n",
        ):
            with self.subTest(rows=rows):
                result = self.run_local(self.auto, rows)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("GROW", result.stdout)
                self.assertNotIn("XFS <", result.stdout)

    def test_online_ext4_requires_a_writable_mount_but_grows_the_device(self) -> None:
        mount = "25 1 252:17 / /data rw - ext4 /dev/vdb1 rw\n"
        for invalid in ("", mount.replace(" rw -", " ro -")):
            with self.subTest(mount=invalid):
                result = self.run_local(self.auto, invalid, "ext4")
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("GROW", result.stdout)
        result = self.run_local(self.auto, mount, "ext4")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("GROW /dev/vdb 1", result.stdout)
        self.assertIn("EXT /dev/vdb1", result.stdout)

    def test_online_scripts_check_the_expected_mount_before_growpart(self) -> None:
        for page, heading, dev, target in (
            ("examples.md", "## 示例一：系统盘在线扩容（NVMe 设备）", "nvme0n1p3", "/"),
            ("examples.md", "## 示例二：数据盘在线扩容", "vdb1", "/data"),
            ("reference.md", "### 系统盘扩容脚本（增强版）", "nvme0n1p3", "/"),
        ):
            with self.subTest(heading=heading):
                script = re.split(r"(?m)^# =+ 步骤 \d+: 扩容分区 =+$", block(page, heading))[1]
                mount = f"25 1 252:17 / {target} rw - xfs /dev/{dev} rw\n"
                for wrong in (
                    mount.replace(dev, "vdc1"),
                    mount.replace(f" {target} rw", " /elsewhere rw"),
                    mount + f"26 25 252:33 / {target} rw - xfs /dev/vdc1 rw\n",
                ):
                    result = self.run_local(script, wrong)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn("GROW", result.stdout)
                result = self.run_local(script, mount)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"XFS <{target}>", result.stdout)


if __name__ == "__main__":
    unittest.main()
