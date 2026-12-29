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
    "aliyun ecs ResizeDisk"*) touch "$STUB_DIR/resized"; echo '{"RequestId": "request"}' ;;
    "findmnt -nro SOURCE"*) printf '%b\n' "$ROOT_SOURCE" ;;
    "findmnt -nro FSTYPE"*) echo xfs ;;
    "findmnt --list"*) echo /data ;;
    "findmnt --source $MOUNTED "*) ;;
    findmnt*) exit 1 ;;
    lsblk*FSTYPE*) echo xfs ;;
    "lsblk -lnpo NAME,TYPE,MOUNTPOINT"*) echo /dev/vdb1 part /data ;;
    lsblk*SIZE*) echo 90G ;;
    lsblk*) printf 'vda 253:0 0 90G 0 disk\nnvme0n1 259:0 0 500G 0 disk\n' ;;
    df*) printf 'Filesystem\n%s 1 1 1 1%% /\n' "${ROOT_SOURCE%%\[*}" ;;
    growpart*) printf '%b\n' "$GROW_OUTPUT"; exit "$GROW_RC" ;;
esac
"""
COMMANDS = "aliyun blockdev btrfs curl df findmnt growpart lsblk resize2fs sleep xfs_growfs"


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
            script = re.sub(r"/sys/block/(\S+)/device/", rf"{tmp}/\1-", script)
            env: Dict[str, str] = {
                "PATH": f"{root / 'bin'}:{Path(sys.executable).parent}:/usr/bin:/bin",
                "STUB_DIR": tmp,
                "GOAL": "200",
                "ROOT_SOURCE": "/dev/vda1",
                "MOUNTED": "/dev/vda1",
                "GROW_OUTPUT": "CHANGED: partition=1",
                "GROW_RC": "0",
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
        # Script, arguments, environment and expected filesystem command.
        return [
            ("auto", AUTO, ("vdb", "1", "200"), {"MOUNTED": "/dev/vdb1"}, "xfs_growfs /data"),
            ("nvme", NVME, (), {"GOAL": "90", "MOUNTED": "/dev/nvme0n1p3"}, "xfs_growfs /"),
            ("data", DATA, (), {"MOUNTED": "/dev/vdb1"}, "xfs_growfs /data"),
            ("system", SYSTEM, (), {"GOAL": "90"}, "xfs_growfs /"),
        ]

    def run_case(self, script: str, args: tuple, env: dict, **extra: str) -> subprocess.CompletedProcess:
        if env.get("GOAL") == "90":
            # The system-disk recipes target 90 GB, so start below that size.
            script = script.replace("NEW_SIZE=90", "NEW_SIZE=200")
            env = dict(env, GOAL="200")
        return self.run_script(script, *args, **env, **extra)

    def test_full_partition_still_grows_the_filesystem(self) -> None:
        for name, script, args, env, grow_fs in self.cases():
            for output, rc in (("NOCHANGE: partition 1 is size 2095071.", "1"), ("CHANGED: ok", "0")):
                with self.subTest(script=name, output=output):
                    result = self.run_case(script, args, env, GROW_OUTPUT=output, GROW_RC=rc)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.called("xfs_growfs"), [grow_fs])
                    self.assertIn(output, result.stdout)
                    self.assertEqual("分区大小未变" in result.stdout, rc == "1")

    def test_other_growpart_failures_stop_before_the_filesystem(self) -> None:
        for name, script, args, env, _ in self.cases():
            for output, rc in (("FAILED: failed to resize", "2"), ("", "1"), ("", "127")):
                with self.subTest(script=name, output=output, rc=rc):
                    result = self.run_case(script, args, env, GROW_OUTPUT=output, GROW_RC=rc)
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


if __name__ == "__main__":
    unittest.main()
