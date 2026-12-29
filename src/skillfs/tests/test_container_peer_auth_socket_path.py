"""Socket path safety tests for the SkillFS container peer-auth probe."""

from __future__ import annotations

import argparse
import importlib.util
import os
import stat
from pathlib import Path
from unittest import mock

import pytest

_SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "scripts"
    / "container-peer-auth-probe.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "container_peer_auth_socket_probe", _SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = _load_module()


def _notify_args(socket_path: Path, output: Path) -> argparse.Namespace:
    return argparse.Namespace(
        socket=str(socket_path),
        secret="unused",
        output=str(output),
        wrong_server_proof=False,
        timeout=1.0,
    )


def test_notify_server_rejects_non_socket_without_mutating_parent(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "existing"
    parent.mkdir()
    socket_path = parent / "notify.sock"
    socket_path.write_text("keep", encoding="utf-8")
    listener = mock.MagicMock()
    with (
        mock.patch.object(MOD, "load_secret", return_value=b"x" * 32),
        mock.patch.object(MOD.os, "chmod") as chmod,
        mock.patch.object(MOD.socket, "AF_UNIX", 1, create=True),
        mock.patch.object(MOD.socket, "socket", return_value=listener),
    ):
        with pytest.raises(MOD.ProbeError, match="not a Unix socket"):
            MOD.command_notify_server(_notify_args(socket_path, tmp_path / "out.json"))
    assert socket_path.read_text(encoding="utf-8") == "keep"
    chmod.assert_not_called()
    listener.bind.assert_not_called()


def test_notify_server_does_not_chmod_existing_parent(tmp_path: Path) -> None:
    parent = tmp_path / "existing"
    parent.mkdir()
    socket_path = parent / "notify.sock"
    listener = mock.MagicMock()
    listener.bind.side_effect = OSError("stop after path preparation")
    with (
        mock.patch.object(MOD, "load_secret", return_value=b"x" * 32),
        mock.patch.object(MOD.os, "chmod") as chmod,
        mock.patch.object(MOD.socket, "AF_UNIX", 1, create=True),
        mock.patch.object(MOD.socket, "socket", return_value=listener),
    ):
        with pytest.raises(OSError, match="stop after path preparation"):
            MOD.command_notify_server(_notify_args(socket_path, tmp_path / "out.json"))
    assert all(call.args[0] != parent for call in chmod.call_args_list)


def test_notify_server_bind_failure_preserves_new_path(tmp_path: Path) -> None:
    parent = tmp_path / "existing"
    parent.mkdir()
    socket_path = parent / "notify.sock"

    def fail_bind(path: str) -> None:
        Path(path).write_text("keep", encoding="utf-8")
        raise OSError("bind failed")

    listener = mock.MagicMock()
    listener.bind.side_effect = fail_bind
    with (
        mock.patch.object(MOD, "load_secret", return_value=b"x" * 32),
        mock.patch.object(MOD.socket, "AF_UNIX", 1, create=True),
        mock.patch.object(MOD.socket, "socket", return_value=listener),
    ):
        with pytest.raises(OSError, match="bind failed"):
            MOD.command_notify_server(_notify_args(socket_path, tmp_path / "out.json"))
    assert socket_path.read_text(encoding="utf-8") == "keep"


def test_prepare_socket_parent_creates_new_parent_private(tmp_path: Path) -> None:
    parent = tmp_path / "new" / "private"
    if os.name == "nt":
        with mock.patch.object(MOD.os, "chmod") as chmod:
            MOD._prepare_socket_parent(parent / "notify.sock")
        chmod.assert_called_once_with(parent, 0o700)
    else:
        MOD._prepare_socket_parent(parent / "notify.sock")
        assert stat.S_IMODE(parent.stat().st_mode) == 0o700
    assert parent.is_dir()


def test_prepare_socket_parent_rejects_file_parent(tmp_path: Path) -> None:
    parent = tmp_path / "not-a-directory"
    parent.write_text("file", encoding="utf-8")
    with pytest.raises(MOD.ProbeError, match="not a directory"):
        MOD._prepare_socket_parent(parent / "notify.sock")


def test_prepare_socket_parent_rejects_symlink_parent(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    parent = tmp_path / "linked"
    try:
        parent.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable")
    with pytest.raises(MOD.ProbeError, match="must not be a symlink"):
        MOD._prepare_socket_parent(parent / "notify.sock")


def test_prepare_socket_parent_rejects_root_parent() -> None:
    root = Path("C:/") if os.name == "nt" else Path("/")
    with pytest.raises(MOD.ProbeError, match="filesystem root"):
        MOD._prepare_socket_parent(root / "notify.sock")


def test_remove_stale_socket_rejects_regular_file(tmp_path: Path) -> None:
    socket_path = tmp_path / "notify.sock"
    socket_path.write_text("keep", encoding="utf-8")
    with pytest.raises(MOD.ProbeError, match="not a Unix socket"):
        MOD._remove_stale_socket(socket_path)
    assert socket_path.is_file()


def test_remove_stale_socket_rejects_directory(tmp_path: Path) -> None:
    socket_path = tmp_path / "notify.sock"
    socket_path.mkdir()
    with pytest.raises(MOD.ProbeError, match="not a Unix socket"):
        MOD._remove_stale_socket(socket_path)
    assert socket_path.is_dir()


def test_remove_stale_socket_rejects_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_text("keep", encoding="utf-8")
    socket_path = tmp_path / "notify.sock"
    try:
        socket_path.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable")
    with pytest.raises(MOD.ProbeError, match="not a Unix socket"):
        MOD._remove_stale_socket(socket_path)
    assert socket_path.is_symlink()


def test_remove_stale_socket_unlinks_existing_socket(tmp_path: Path) -> None:
    socket_path = tmp_path / "notify.sock"
    socket_path.write_text("stale socket placeholder", encoding="utf-8")
    fake_stat = mock.Mock(st_mode=stat.S_IFSOCK)
    with mock.patch.object(Path, "lstat", return_value=fake_stat):
        MOD._remove_stale_socket(socket_path)
    assert not socket_path.exists()


def test_remove_stale_socket_ignores_disappearing_socket(tmp_path: Path) -> None:
    socket_path = tmp_path / "notify.sock"
    fake_stat = mock.Mock(st_mode=stat.S_IFSOCK)
    with (
        mock.patch.object(Path, "lstat", return_value=fake_stat),
        mock.patch.object(Path, "unlink", side_effect=FileNotFoundError),
    ):
        MOD._remove_stale_socket(socket_path)
