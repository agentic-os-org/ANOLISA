"""Regression tests for the agent-sec-core container startup wrapper."""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
WRAPPER = ROOT / "container" / "agent-sec-core.sh"
POLICY_FILES = (
    "policy-state.db",
    "policy-state.lock",
    "policy-state.db-wal",
    "policy-state.db-shm",
    "policy-state.db-journal",
)


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class ContainerWrapperTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory(prefix="asc-wrapper-")
        self.tmp = Path(self._temporary.name).resolve()
        self.marker = self.tmp / "daemon-invoked"
        self.fake_daemon = self.tmp / "fake-daemon"
        self.fake_daemon.write_text(
            "#!/bin/sh\n"
            "{\n"
            '  printf "arg=%s\\n" "$@"\n'
            '  printf "socket=%s\\n" "$AGENT_SEC_DAEMON_SOCKET"\n'
            '  printf "data=%s\\n" "$AGENT_SEC_DATA_DIR"\n'
            '} > "$FAKE_DAEMON_MARKER"\n',
            encoding="utf-8",
        )
        self.fake_daemon.chmod(0o755)

    def tearDown(self):
        self._temporary.cleanup()

    def run_wrapper(
        self,
        socket_path: str,
        data_dir: str,
        args: tuple[str, ...] = (),
    ) -> subprocess.CompletedProcess:
        environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("AGENT_SEC_")
        }
        environment.update(
            {
                "AGENT_SEC_DAEMON_BIN": str(self.fake_daemon),
                "AGENT_SEC_DAEMON_SOCKET": socket_path,
                "AGENT_SEC_DATA_DIR": data_dir,
                "FAKE_DAEMON_MARKER": str(self.marker),
            }
        )
        return subprocess.run(
            ["bash", str(WRAPPER), *args],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def make_dir(self, path: Path, mode: int) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(mode)
        return path

    def test_f3a_custom_socket_preserves_shared_parent_mode(self):
        shared_parent = self.make_dir(self.tmp / "shared-parent", 0o1777)
        data_dir = self.make_dir(self.tmp / "data", 0o755)
        result = self.run_wrapper(str(shared_parent / "daemon.sock"), str(data_dir))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unsafe permissions", result.stderr)
        self.assertEqual(mode_of(shared_parent), 0o1777)
        self.assertEqual(mode_of(data_dir), 0o755)
        self.assertFalse(self.marker.exists())

    def test_f3b_symlink_data_dir_rejected_without_target_mutation(self):
        target = self.make_dir(self.tmp / "data-target", 0o755)
        data_link = self.tmp / "data-link"
        data_link.symlink_to(target, target_is_directory=True)
        runtime_parent = self.tmp / "runtime"
        result = self.run_wrapper(str(runtime_parent / "daemon.sock"), str(data_link))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("symbolic link", result.stderr)
        self.assertEqual(mode_of(target), 0o755)
        self.assertTrue(data_link.is_symlink())
        self.assertFalse(runtime_parent.exists())
        self.assertFalse(self.marker.exists())

    def test_f3b_symlink_data_ancestor_rejected_without_target_mutation(self):
        target_root = self.make_dir(self.tmp / "ancestor-target", 0o755)
        ancestor_link = self.tmp / "ancestor-link"
        ancestor_link.symlink_to(target_root, target_is_directory=True)
        runtime_parent = self.tmp / "runtime"
        result = self.run_wrapper(
            str(runtime_parent / "daemon.sock"),
            str(ancestor_link / "nested" / "data"),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("symbolic link", result.stderr)
        self.assertEqual(mode_of(target_root), 0o755)
        self.assertFalse((target_root / "nested").exists())
        self.assertFalse(runtime_parent.exists())
        self.assertFalse(self.marker.exists())

    def test_f3c_hardlink_policy_files_rejected_without_target_mutation(self):
        for name in POLICY_FILES:
            with self.subTest(name=name):
                case_dir = self.make_dir(self.tmp / name, 0o755)
                data_dir = self.make_dir(case_dir / "data", 0o700)
                external = case_dir / "external-policy-file"
                external.write_text("policy state\n", encoding="utf-8")
                external.chmod(0o644)
                hardlink = data_dir / name
                os.link(external, hardlink)
                runtime_parent = case_dir / "runtime"
                result = self.run_wrapper(
                    str(runtime_parent / "daemon.sock"), str(data_dir)
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("hard-linked", result.stderr)
                self.assertEqual(mode_of(external), 0o644)
                self.assertEqual(mode_of(hardlink), 0o644)
                self.assertEqual(mode_of(data_dir), 0o700)
                self.assertFalse(runtime_parent.exists())
                self.assertFalse(self.marker.exists())

    def test_private_paths_are_prepared_and_daemon_is_executed(self):
        runtime_parent = self.tmp / "runtime"
        data_dir = self.tmp / "data"
        socket_path = runtime_parent / "daemon.sock"
        result = self.run_wrapper(str(socket_path), str(data_dir))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(mode_of(runtime_parent), 0o700)
        self.assertEqual(mode_of(data_dir), 0o700)
        self.assertTrue(self.marker.exists())
        contents = self.marker.read_text(encoding="utf-8").splitlines()
        self.assertIn("arg=serve", contents)
        self.assertIn(f"socket={socket_path}", contents)
        self.assertIn(f"data={data_dir}", contents)

    def test_existing_private_paths_and_policy_files_are_tightened(self):
        runtime_parent = self.make_dir(self.tmp / "runtime", 0o700)
        data_dir = self.make_dir(self.tmp / "data", 0o700)
        for name in POLICY_FILES:
            policy_file = data_dir / name
            policy_file.write_text("policy state\n", encoding="utf-8")
            policy_file.chmod(0o644)
        result = self.run_wrapper(str(runtime_parent / "daemon.sock"), str(data_dir))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(mode_of(runtime_parent), 0o700)
        self.assertEqual(mode_of(data_dir), 0o700)
        for name in POLICY_FILES:
            self.assertEqual(mode_of(data_dir / name), 0o600)
        self.assertTrue(self.marker.exists())

    def test_existing_open_directories_are_rejected_without_mutation(self):
        cases = (
            ("runtime", "runtime", 0o755, "data", "unsafe permissions"),
            ("data", "runtime-private", 0o700, "data-open", "unsafe permissions"),
        )
        for (
            name,
            runtime_name,
            runtime_mode,
            data_name,
            message,
        ) in cases:
            with self.subTest(name=name):
                runtime_parent = self.make_dir(self.tmp / runtime_name, runtime_mode)
                data_dir = self.make_dir(self.tmp / data_name, 0o755)
                result = self.run_wrapper(
                    str(runtime_parent / "daemon.sock"), str(data_dir)
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertEqual(mode_of(runtime_parent), runtime_mode)
                self.assertEqual(mode_of(data_dir), 0o755)
                self.assertFalse(self.marker.exists())

    def test_symlink_policy_file_is_rejected_without_target_mutation(self):
        data_dir = self.make_dir(self.tmp / "data", 0o700)
        external = self.tmp / "external-policy-file"
        external.write_text("policy state\n", encoding="utf-8")
        external.chmod(0o644)
        (data_dir / "policy-state.db").symlink_to(external)
        runtime_parent = self.tmp / "runtime"
        result = self.run_wrapper(str(runtime_parent / "daemon.sock"), str(data_dir))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("symbolic link", result.stderr)
        self.assertEqual(mode_of(external), 0o644)
        self.assertFalse(runtime_parent.exists())
        self.assertFalse(self.marker.exists())

    def test_non_regular_policy_file_is_rejected(self):
        data_dir = self.make_dir(self.tmp / "data", 0o700)
        self.make_dir(data_dir / "policy-state.db", 0o700)
        result = self.run_wrapper(
            str(self.tmp / "runtime" / "daemon.sock"), str(data_dir)
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a regular file", result.stderr)
        self.assertFalse(self.marker.exists())

    def test_symlink_runtime_parent_is_rejected_without_target_mutation(self):
        target = self.make_dir(self.tmp / "runtime-target", 0o700)
        runtime_link = self.tmp / "runtime-link"
        runtime_link.symlink_to(target, target_is_directory=True)
        data_dir = self.make_dir(self.tmp / "data", 0o700)
        result = self.run_wrapper(str(runtime_link / "daemon.sock"), str(data_dir))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("symbolic link", result.stderr)
        self.assertEqual(mode_of(target), 0o700)
        self.assertFalse(self.marker.exists())

    def test_shared_data_dir_and_writable_ancestor_are_rejected(self):
        shared_data = self.make_dir(self.tmp / "shared-data", 0o1777)
        result = self.run_wrapper(
            str(self.tmp / "runtime" / "daemon.sock"), str(shared_data)
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("group/world writable", result.stderr)
        self.assertEqual(mode_of(shared_data), 0o1777)
        self.assertFalse(self.marker.exists())

        writable_ancestor = self.make_dir(self.tmp / "writable-ancestor", 0o777)
        result = self.run_wrapper(
            str(self.tmp / "runtime2" / "daemon.sock"),
            str(writable_ancestor / "nested" / "data"),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("group/world writable", result.stderr)
        self.assertEqual(mode_of(writable_ancestor), 0o777)
        self.assertFalse((writable_ancestor / "nested").exists())
        self.assertFalse(self.marker.exists())

    def test_invalid_socket_and_data_paths_are_rejected(self):
        private = self.make_dir(self.tmp / "private", 0o700)
        for socket_path, data_dir, expected in (
            ("relative/daemon.sock", str(private / "data"), "must be absolute"),
            (str(private / "daemon.sock"), "relative/data", "must be absolute"),
            (
                str(private / "daemon.sock"),
                str(private / ".." / "data"),
                "must not contain '..'",
            ),
            (
                str(private / "daemon.lock"),
                str(private / "data"),
                "must not be daemon.lock",
            ),
            (str(private / "daemon.sock"), "/", "filesystem root"),
        ):
            with self.subTest(socket_path=socket_path, data_dir=data_dir):
                result = self.run_wrapper(socket_path, data_dir)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)
                self.assertFalse(self.marker.exists())

    def test_explicit_arguments_are_forwarded_to_daemon(self):
        runtime_parent = self.make_dir(self.tmp / "runtime", 0o700)
        data_dir = self.make_dir(self.tmp / "data", 0o700)
        result = self.run_wrapper(
            str(runtime_parent / "daemon.sock"),
            str(data_dir),
            args=("--enable-gateway",),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        contents = self.marker.read_text(encoding="utf-8").splitlines()
        self.assertIn("arg=--enable-gateway", contents)
        self.assertNotIn("arg=serve", contents)


if __name__ == "__main__":
    unittest.main()
