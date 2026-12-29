# SPDX-License-Identifier: Apache-2.0
"""Check storage-resize disk selection and recovery after an interrupted run."""

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parents[1] / "system-admin" / "storage-resize"


def block(page: str, heading: str) -> str:
    text = (ROOT / page).read_text(encoding="utf-8")
    section = text.split(heading + "\n", 1)[1]
    return section.split("```bash\n", 1)[1].split("```", 1)[0]


HELPERS = block("reference.md", "### 云盘查询函数")
SYSTEM = block("reference.md", "### 系统盘扩容脚本（增强版）")
NVME = block("examples.md", "## 示例一：系统盘在线扩容（NVMe 设备）")
DATA = block("examples.md", "## 示例二：数据盘在线扩容")
AUTO = block("SKILL.md", "### 3. 自动化脚本")
MANUAL = block("SKILL.md", "### 步骤 2: 操作系统内扩容")

# Every command that could reach ECS or a disk is replaced and logged.
# lsblk always lists a VirtIO disk and an NVMe disk.
STUB = r"""#!/bin/bash
name=${0##*/}
printf '%s\n' "$name $*" >> "$STUB_DIR/calls"
case "$name $*" in
    curl*region-id) echo cn-test ;;
    curl*) echo i-test ;;
    "aliyun ecs DescribeDisks"*)
        size=100
        [ ! -e "$STUB_DIR/resized" ] || size=$GOAL
        printf '{"Disks":{"Disk":[{"DiskId":"disk-bp1234567890abcdef","Size":%s,' "$size"
        printf '"Category":"cloud_essd","Device":"/dev/vdb"}]}}\n' ;;
    "aliyun ecs CreateSnapshot"*) echo '{"SnapshotId": "s-test"}' ;;
    "aliyun ecs DescribeSnapshots"*)
        echo '{"Snapshots":{"Snapshot":[{"SnapshotId":"s-test","Status":"accomplished"}]}}' ;;
    "aliyun ecs ResizeDisk"*) touch "$STUB_DIR/resized"; echo '{"RequestId": "request"}' ;;
    "findmnt -nro SOURCE"*) printf '%b\n' "$ROOT_SOURCE" ;;
    "findmnt -nro FSTYPE"*) echo "$FS" ;;
    "findmnt --list"*) echo /data ;;
    "findmnt --source $MOUNTED "*) ;;
    findmnt*) exit 1 ;;
    lsblk*FSTYPE*) echo "$FS" ;;
    lsblk*PKNAME*) echo "$DISK" ;;
    "lsblk -lnpo NAME,TYPE,MOUNTPOINT"*) echo /dev/vdb1 part /data ;;
    lsblk*SIZE*) echo 90G ;;
    lsblk*) printf 'vda 253:0 0 90G 0 disk\nnvme0n1 259:0 0 500G 0 disk\n' ;;
    "df --output=size"*)
        printf '1K-blocks\n'
        if [ -e "$STUB_DIR/grown" ]; then echo 209000000; else echo 104000000; fi ;;
    xfs_growfs*|resize2fs*|btrfs*) [ -z "$FS_GROWS" ] || touch "$STUB_DIR/grown" ;;
    df*) printf 'Filesystem\n%s 1 1 1 1%% /\n' "${ROOT_SOURCE%%\[*}" ;;
    "blockdev --getsz /dev/$DISK") echo "$DISK_SECTORS" ;;
    "partx -gro END --nr "*" /dev/$DISK") echo "$PART_END" ;;
    growpart*) printf '%b\n' "$GROW_OUTPUT"; exit "$GROW_RC" ;;
esac
"""
COMMANDS = "aliyun blockdev btrfs curl df findmnt growpart lsblk partx resize2fs sleep xfs_growfs"


class StorageResizeResumeTests(unittest.TestCase):
    def run_script(self, script: str, *args: str, **extra: str) -> subprocess.CompletedProcess:
        script = script.replace("set -e\n", "set -e\n" + HELPERS, 1)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            stub = root / "bin" / "stub"
            stub.write_text(STUB, encoding="utf-8")
            stub.chmod(0o755)
            for name in COMMANDS.split():
                (root / "bin" / name).symlink_to(stub)
            script = re.sub(r'/sys/block/([^\s"]+)/device/', rf"{tmp}/\1-", script)
            env: Dict[str, str] = {
                "PATH": f"{root / 'bin'}:{Path(sys.executable).parent}:/usr/bin:/bin",
                "STUB_DIR": tmp,
                "GOAL": "200",
                "ROOT_SOURCE": "/dev/vda1",
                "MOUNTED": "/dev/vda1",
                "GROW_OUTPUT": "CHANGED: partition=1",
                "GROW_RC": "0",
                "FS": "xfs",
                "FS_GROWS": "1",
            }
            env.update(extra)
            result = subprocess.run(
                [shutil.which("bash") or "bash", "-c", script, "test", *args],
                env=env, text=True, capture_output=True, timeout=10,
            )
            calls = root / "calls"
            self.calls: List[str] = (
                calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
            )
            self.rescanned = sorted(
                p.name.split("-")[0] for p in root.glob("*-rescan_controller")
            )
        return result

    def called(self, prefix: str) -> List[str]:
        return [call for call in self.calls if call.startswith(prefix)]

    def cases(self) -> list:
        # Script, arguments, disk, partition and mount point.
        return [
            ("auto", AUTO, ("vdb", "1"), "vdb", "vdb1", "/data"),
            ("nvme", NVME, (), "nvme0n1", "nvme0n1p3", "/"),
            ("data", DATA, (), "vdb", "vdb1", "/data"),
            ("system", SYSTEM, (), "vda", "vda1", "/"),
        ]

    def run_case(self, case: tuple, disk_gib: int = 200, tail: int = 2081, **extra: str) -> subprocess.CompletedProcess:
        _, script, args, disk, part, _ = case
        # The system-disk recipes target 90 GB. Use one target for all scripts.
        script = script.replace("NEW_SIZE=90", "NEW_SIZE=200")
        sectors = disk_gib * 2097152
        return self.run_script(
            script, *args, MOUNTED=f"/dev/{part}", DISK=disk,
            DISK_SECTORS=str(sectors), PART_END=str(sectors - tail), **extra,
        )

    def test_full_partition_still_grows_the_filesystem(self) -> None:
        for case in self.cases():
            name, _, _, _, part, mount = case
            for fs, grow in (("xfs", f"xfs_growfs {mount}"), ("ext4", f"resize2fs /dev/{part}")):
                for output, rc in (("NOCHANGE: partition 1 is size 2095071.", "1"), ("CHANGED: ok", "0")):
                    with self.subTest(script=name, fs=fs, output=output):
                        result = self.run_case(case, FS=fs, GROW_OUTPUT=output, GROW_RC=rc)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(self.called(grow.split()[0]), [grow])
                        self.assertIn(output, result.stdout)
                        self.assertIn("扩容完成！", result.stdout)

    def test_nothing_grew_is_reported_as_a_failure(self) -> None:
        for case in self.cases():
            for fs in ("xfs", "ext4"):
                with self.subTest(script=case[0], fs=fs):
                    result = self.run_case(
                        case, FS=fs, FS_GROWS="", GROW_OUTPUT="NOCHANGE: full", GROW_RC="1"
                    )
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn("分区和文件系统都没有变大", result.stderr)
                    self.assertNotIn("扩容完成！", result.stdout)

    def test_partition_that_cannot_reach_the_target_stops(self) -> None:
        # Another partition follows, or the guest still has the old disk size.
        for problem in ({"tail": 2097152}, {"disk_gib": 100}):
            for case in self.cases():
                if case[0] == "auto" and "disk_gib" in problem:
                    continue  # It has no target size to compare with.
                with self.subTest(script=case[0], problem=problem):
                    result = self.run_case(
                        case, GROW_OUTPUT="NOCHANGE: stuck", GROW_RC="1", **problem
                    )
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn("NOCHANGE: stuck", result.stderr)
                    self.assertEqual(self.called("xfs_growfs"), [])
                    self.assertNotIn("扩容完成！", result.stdout)

    def test_other_growpart_failures_stop_before_the_filesystem(self) -> None:
        for case in self.cases():
            for output, rc in (("FAILED: failed to resize", "2"), ("", "1"), ("", "127")):
                with self.subTest(script=case[0], output=output, rc=rc):
                    result = self.run_case(case, GROW_OUTPUT=output, GROW_RC=rc)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(len(self.called("growpart")), 1)
                    self.assertEqual(self.called("xfs_growfs"), [])

    def test_system_disk_comes_from_the_root_mount(self) -> None:
        script = SYSTEM.replace("NEW_SIZE=90", "NEW_SIZE=200")
        for source, disk, number in (
            ("/dev/vda1", "vda", "1"),
            ("/dev/sda12", "sda", "12"),
            ("/dev/xvda2", "xvda", "2"),
            ("/dev/nvme0n1p3", "nvme0n1", "3"),
            ("/dev/nvme1n1p3", "nvme1n1", "3"),
            ("/dev/vda3[/root]", "vda", "3"),
        ):
            with self.subTest(source=source):
                result = self.run_script(
                    script, ROOT_SOURCE=source, MOUNTED=source.split("[")[0]
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.called("growpart"), [f"growpart /dev/{disk} {number}"])
                nvme = disk.startswith("nvme")
                self.assertEqual(self.rescanned, [disk] if nvme else [])
                self.assertEqual(
                    self.called("blockdev"), [] if nvme else [f"blockdev --rereadpt /dev/{disk}"]
                )

    def test_unknown_root_layout_stops_before_cloud_changes(self) -> None:
        for source in ("", "/dev/mapper/vg-root", "overlay", "/dev/vda", "/dev/vda1\\n/dev/vdb1"):
            with self.subTest(source=source):
                result = self.run_script(SYSTEM, ROOT_SOURCE=source)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("无法从根挂载点确定", result.stderr)
                self.assertEqual(self.called("aliyun"), [])
                self.assertEqual(self.called("growpart"), [])

    def test_reached_cloud_target_points_to_the_local_steps(self) -> None:
        for name, script, *_ in self.cases()[1:]:
            with self.subTest(script=name):
                script = script.replace("NEW_SIZE=200", "NEW_SIZE=90")
                result = self.run_script(script, ROOT_SOURCE="/dev/nvme1n1p2")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("不会接着做系统内扩容", result.stdout)
                self.assertEqual(self.called("growpart"), [])
                if name == "data":
                    self.assertIn("./auto-expand-disk.sh nvme1n1 2\n", result.stdout)
                else:
                    self.assertIn("步骤 2: 操作系统内扩容", result.stdout)

    def test_manual_steps_use_the_root_disk(self) -> None:
        for source, disk, number, fs, grow in (
            ("/dev/vda1", "vda", "1", "ext4", "resize2fs /dev/vda1"),
            ("/dev/nvme1n1p3", "nvme1n1", "3", "xfs", "xfs_growfs /"),
            ("/dev/vda12[/root]", "vda", "12", "btrfs", "btrfs filesystem resize max /"),
        ):
            with self.subTest(source=source):
                self.run_script(MANUAL, ROOT_SOURCE=source, DISK=disk, FS=fs)
                self.assertEqual(self.called("growpart"), [f"growpart /dev/{disk} {number}"])
                self.assertEqual(self.called(grow.split()[0]), [grow])
                self.assertEqual(self.rescanned, [disk] if disk.startswith("nvme") else [])


if __name__ == "__main__":
    unittest.main()
