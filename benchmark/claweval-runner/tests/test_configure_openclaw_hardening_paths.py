# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Exercise intervening edits at deterministic points in OpenClaw setup."""

from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

from scripts import configure_openclaw as configure


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
    monkeypatch.delenv("CE_RESERVE_TOKENS", raising=False)
    monkeypatch.setattr(
        configure, "OPENCLAW_CONFIG", configure._DEFAULT_OPENCLAW_CONFIG
    )


def _conflict(
    args: list[str], edit: Callable[[], object], *, after: str = "load"
) -> None:
    """Let a competing save finish just after parsing or serialization."""
    original = getattr(json, after)

    def interleave(*pos: object, **kwargs: object) -> object:
        result = original(*pos, **kwargs)
        edit()
        return result

    out, err = StringIO(), StringIO()
    with (
        patch.object(json, after, interleave),
        redirect_stdout(out),
        redirect_stderr(err),
    ):
        with pytest.raises(SystemExit) as stopped:
            configure.main(args)
    assert stopped.value.code == 1
    assert out.getvalue() == ""
    message = err.getvalue()
    assert "failed to write" in message
    assert "changed" in message and "retry" in message
    assert "Traceback" not in message
    assert "private fixture" not in message


def _link(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


def _retarget(link: Path, target: Path, *, directory: bool = False) -> None:
    link.unlink()
    link.symlink_to(target, target_is_directory=directory)


def test_cli_preserves_same_length_edits_with_restored_mtime(tmp_path: Path) -> None:
    target = tmp_path / "openclaw.json"
    original = b'{"gateway":{"port":19000},"note":"private fixture"}'
    newer = original.replace(b"19000", b"19001")

    def save() -> None:
        info = target.stat()
        target.write_bytes(newer)
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))

    for stage in ("load", "dump"):
        target.write_bytes(original)
        _conflict(["--config", str(target)], save, after=stage)
        assert target.read_bytes() == newer
        assert list(tmp_path.iterdir()) == [target]


def test_cli_preserves_format_only_edits(tmp_path: Path) -> None:
    target = tmp_path / "openclaw.json"
    for newer in (b"{}\n", b"{}\r\n", b"\xef\xbb\xbf{}", b"{ }"):
        target.write_bytes(b"{}")
        _conflict(["-c", str(target)], partial(target.write_bytes, newer))
        assert target.read_bytes() == newer
        assert list(tmp_path.iterdir()) == [target]


def test_cli_preserves_replacement_at_each_config_entry_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default = tmp_path / ".openclaw" / "openclaw.json"
    default.parent.mkdir()
    incoming = tmp_path / "incoming.json"
    for source in ("default", "environment", "global", "tilde"):
        target = default if source == "default" else tmp_path / f"{source}.json"
        target.write_bytes(b"{}")
        incoming.write_bytes(b'{"note":"private fixture"}')
        info = incoming.stat()
        args = []
        with monkeypatch.context() as env:
            if source == "environment":
                env.setenv("OPENCLAW_CONFIG", str(target))
            elif source == "global":
                env.setattr(configure, "OPENCLAW_CONFIG", target)
            elif source == "tilde":
                args = ["--config", "~/tilde.json"]
            _conflict(args, partial(incoming.replace, target))
        assert os.path.samestat(info, target.stat())
        assert target.read_bytes() == b'{"note":"private fixture"}'
        assert not list(target.parent.glob(".*.tmp"))


def test_cli_leaves_deleted_config_absent(tmp_path: Path) -> None:
    target = tmp_path / "openclaw.json"
    for stage in ("load", "dump"):
        target.write_bytes(b"{}")
        _conflict(["--config", str(target)], target.unlink, after=stage)
        assert list(tmp_path.iterdir()) == []


def test_cli_preserves_both_profiles_when_link_switches(tmp_path: Path) -> None:
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    first.write_bytes(b'{"profile":"a"}')
    second.write_bytes(b'{"profile":"b"}')
    link = tmp_path / "current.json"
    for stage in ("load", "dump"):
        _link(link, Path(first.name))
        _conflict(["-c", str(link)], lambda: _retarget(link, second), after=stage)
        assert link.resolve() == second.resolve()
        assert first.read_bytes() == b'{"profile":"a"}'
        assert second.read_bytes() == b'{"profile":"b"}'
        assert set(tmp_path.iterdir()) == {first, second, link}
        link.unlink()


def test_cli_detects_switch_between_hard_link_names(tmp_path: Path) -> None:
    first, second = tmp_path / "one", tmp_path / "two"
    first.write_bytes(b"{}")
    try:
        second.hardlink_to(first)
    except OSError as exc:
        pytest.skip(f"hard links unavailable: {exc}")
    link = tmp_path / "current"
    for stage in ("load", "dump"):
        _link(link, first)
        _conflict(["-c", str(link)], lambda: _retarget(link, second), after=stage)
        assert first.samefile(second)
        assert first.read_bytes() == b"{}"
        assert link.readlink() == second
        link.unlink()


def test_cli_checks_the_directory_selected_by_a_parent_link(tmp_path: Path) -> None:
    active = tmp_path / "active"
    first, second = tmp_path / "first", tmp_path / "second"
    for profile in (first, second):
        profile.mkdir()
        (profile / "config").write_bytes(b"{}")

    def switch() -> None:
        _retarget(active, second, directory=True)

    for stage in ("load", "dump"):
        _link(active, first, directory=True)
        _conflict(["--config", str(active / "config")], switch, after=stage)
        assert active.resolve() == second.resolve()
        for profile in (first, second):
            assert (profile / "config").read_bytes() == b"{}"
            assert list(profile.iterdir()) == [profile / "config"]
        active.unlink()


def test_cli_does_not_replace_a_new_directory(tmp_path: Path) -> None:
    target = tmp_path / "config"

    def switch() -> None:
        target.unlink()
        target.mkdir()

    for stage in ("load", "dump"):
        target.write_bytes(b"{}")
        _conflict(["-c", str(target)], switch, after=stage)
        assert target.is_dir()
        assert list(tmp_path.iterdir()) == [target]
        target.rmdir()


def test_cli_does_not_repair_a_removed_link(tmp_path: Path) -> None:
    original = tmp_path / "config"
    original.write_bytes(b"{}")
    link = tmp_path / "active"
    for stage in ("load", "dump"):
        _link(link, original)
        _conflict(["-c", str(link)], link.unlink, after=stage)
        assert original.read_bytes() == b"{}"
        assert list(tmp_path.iterdir()) == [original]


def test_retry_reads_the_winning_edit(tmp_path: Path) -> None:
    target = tmp_path / "profile.json"
    args = ["--config", str(target)]
    newer = b'\xef\xbb\xbf{"gateway":{"port":19200},"custom":true}\r\n'
    for stage in ("load", "dump"):
        target.write_bytes(b'{"gateway":{"port":19100}}')
        _conflict(args, lambda: target.write_bytes(newer), after=stage)
        configure.main(args)

        saved = json.loads(target.read_bytes())
        assert saved["gateway"]["port"] == 19200
        assert saved["custom"] is True
        assert saved["agents"]["defaults"]["skipBootstrap"] is True
        assert list(tmp_path.iterdir()) == [target]


def test_second_cli_finishes_while_first_stages(tmp_path: Path) -> None:
    target = tmp_path / "openclaw.json"
    args = ["--config", str(target)]

    def configure_in_another_process() -> None:
        subprocess.run(
            [sys.executable, "-B", configure.__file__, *args],
            env={"HOME": str(tmp_path), "CE_RESERVE_TOKENS": "45000"},
            check=True,
            capture_output=True,
            timeout=15,
        )

    for stage in ("load", "dump"):
        target.write_bytes(b"{}")
        _conflict(args, configure_in_another_process, after=stage)
        saved = json.loads(target.read_bytes())
        assert saved["agents"]["defaults"]["compaction"]["reserveTokensFloor"] == 45000
        assert list(tmp_path.iterdir()) == [target]


def test_stable_relative_link_is_repeatable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    real = tmp_path / "profile.json"
    real.write_bytes(b'\xef\xbb\xbf{"note":"keep"}\r\n')
    link = tmp_path / "active profile"
    _link(link, Path(real.name))
    for option in ("-c", "--config"):
        configure.main([option, link.name])
        saved = json.loads(real.read_bytes())
        assert saved["note"] == "keep"
        assert saved["gateway"]["port"] == 18789
        assert link.is_symlink()
        assert set(tmp_path.iterdir()) == {real, link}
