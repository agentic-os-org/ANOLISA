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

"""A rejected redo must leave the last analyzable OpenClaw profile intact."""

from pathlib import Path

import pytest

from swe_runner.agents import AgentEnvironmentError
from swe_runner.agents.openclaw.profile import OpenClawCaseProfileManager


@pytest.fixture
def case(tmp_path: Path):
    base = tmp_path / "provider.json"
    base.write_bytes(b'{"provider":"original"}')
    links = tmp_path / "links"
    links.mkdir()
    manager = OpenClawCaseProfileManager(output_dir=tmp_path / "runs", base_config_path=base, profile_link_root=links)
    original = manager.prepare("case-1")
    session = original.directory / "agents/main/sessions/history.jsonl"
    session.parent.mkdir(parents=True)
    session.write_bytes(b'{"role":"assistant","content":"original result"}\n')
    manager.cleanup_link(original)
    return manager, base, original, session


def test_missing_requested_config_preserves_profile_and_allows_retry(case) -> None:
    manager, base, original, session = case
    contents = session.read_bytes()
    base.unlink()

    with pytest.raises(AgentEnvironmentError, match="base config"):
        manager.prepare("case-1")

    assert session.read_bytes() == contents
    assert original.config_path.read_bytes() == b'{"provider":"original"}'
    assert not original.link_path.is_symlink()
    base.write_bytes(b'{"provider":"replacement"}')
    replacement = manager.prepare("case-1")
    assert replacement == original
    assert replacement.link_path.resolve() == replacement.directory
    assert replacement.config_path.read_bytes() == base.read_bytes()
    assert not session.exists()


def test_missing_env_config_preserves_profile_and_allows_retry(
    case, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, original, session = case
    contents = session.read_bytes()
    env_config = tmp_path / "env-provider.json"
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", str(env_config))
    env_manager = OpenClawCaseProfileManager(output_dir=tmp_path / "runs", profile_link_root=tmp_path / "links")

    with pytest.raises(AgentEnvironmentError, match="base config not found"):
        env_manager.prepare("case-1")
    assert session.read_bytes() == contents
    assert original.config_path.read_bytes() == b'{"provider":"original"}'
    assert not original.link_path.is_symlink()

    env_config.write_bytes(b'{"provider":"env-replacement"}')
    replacement = env_manager.prepare("case-1")
    assert replacement == original
    assert replacement.config_path.read_bytes() == b'{"provider":"env-replacement"}'
    assert not session.exists()


@pytest.mark.parametrize("foreign_link", [True, False], ids=["foreign-link", "occupied-file"])
def test_occupied_link_preserves_both_owners(case, tmp_path: Path, foreign_link: bool) -> None:
    manager, base, original, session = case
    contents = session.read_bytes()
    base.write_bytes(b'{"provider":"new"}')
    foreign = tmp_path / "other-profile"
    if foreign_link:
        foreign.mkdir()
        original.link_path.symlink_to(foreign, target_is_directory=True)
    else:
        original.link_path.write_bytes(b"unrelated file")

    with pytest.raises(AgentEnvironmentError):
        manager.prepare("case-1")
    assert original.config_path.read_bytes() == b'{"provider":"original"}'
    assert session.read_bytes() == contents
    if foreign_link:
        assert original.link_path.resolve() == foreign
    else:
        assert original.link_path.read_bytes() == b"unrelated file"


def test_unreadable_config_copy_does_not_expose_partial_new_state(case, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, _, original, session = case
    original.link_path.symlink_to(original.directory, target_is_directory=True)
    before = session.read_bytes()

    def interrupted_copy(_source, destination):
        Path(destination).write_bytes(b'{"provider":')
        raise OSError("copy interrupted")

    monkeypatch.setattr("swe_runner.agents.openclaw.profile.shutil.copy2", interrupted_copy)
    with pytest.raises(OSError, match="copy interrupted"):
        manager.prepare("case-1")

    assert original.link_path.resolve() == original.directory
    assert (original.link_path / "openclaw.json").read_bytes() == b'{"provider":"original"}'
    assert session.read_bytes() == before


def test_failed_install_restores_previous_directory_and_releases_new_link(case, monkeypatch) -> None:
    manager, base, original, session = case
    base.write_bytes(b'{"provider":"next"}')
    before = session.read_bytes()
    rename = Path.rename

    def fail_install(path, destination):
        if destination == original.directory and (path / "openclaw.json").read_bytes() == base.read_bytes():
            raise OSError("cannot install prepared profile")
        return rename(path, destination)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", fail_install)
        with pytest.raises(OSError, match="cannot install"):
            manager.prepare("case-1")
    assert session.read_bytes() == before
    assert original.config_path.read_bytes() == b'{"provider":"original"}'
    assert not original.link_path.is_symlink()
    assert manager.prepare("case-1").config_path.read_bytes() == base.read_bytes()
