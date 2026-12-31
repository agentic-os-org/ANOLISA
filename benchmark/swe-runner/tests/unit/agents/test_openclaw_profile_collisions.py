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

"""Protect run-local OpenClaw transcripts across preparation and redo."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from swe_runner.agents import AgentEnvironmentError
from swe_runner.agents.openclaw import adapter, client, sandbox
from swe_runner.agents.openclaw.profile import OpenClawCaseProfile, OpenClawCaseProfileManager
from swe_runner.common.commands import CommandResult
from swe_runner.common.models import AgentConfig, InstanceResult, OutputConfig, Settings, SWEInstance
from swe_runner.run.io.output_store import RunOutputStore
from swe_runner.run.io.report import RunReport
from swe_runner.run.io.run_metadata import RunMetadataSnapshot
from swe_runner.trace_extraction.plan import TraceCollectionPlan


def _manager(tmp_path: Path) -> OpenClawCaseProfileManager:
    base = tmp_path / "base.json"
    base.write_bytes(b'{"provider":"local"}')
    return OpenClawCaseProfileManager(
        output_dir=tmp_path / "run", base_config_path=base, profile_link_root=tmp_path / "links"
    )


def _session(profile_dir: Path, session_id: str = "history") -> Path:
    directory = profile_dir / "agents/main/sessions"
    directory.mkdir(parents=True)
    path = directory / f"{session_id}.jsonl"
    records = [
        {"type": "session", "id": session_id},
        {"role": "user", "content": "Fix the test."},
        {"role": "assistant", "usage": {"input": 12, "output": 3}},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "ids",
    [
        ("org/repo__1", "org-repo__1", "org:repo__1", ".org-repo__1_"),
        ("build.a", "build_a"),
        ("a/b/c", r"a\b\c", "a-b-c"),
        (".v1-test", "v1-test"),
        ("v1.0.", "v1.0"),
        ("a/..b", "a-..b"),
        ("例", ".例"),
        ("٣", "٣."),
        ("Repo__1", "repo__1"),
        ("x//y", "x--y", "x::y"),
        ("中文/例", "中文-例"),
        ("a" * 255 + "/b", "a" * 255 + "-b"),
    ],
)
def test_distinct_owners_keep_profiles_links_and_sessions(tmp_path: Path, ids: tuple[str, ...]) -> None:
    manager = _manager(tmp_path)
    sessions: dict[Path, bytes] = {}
    profiles = []
    for raw in ids:
        profile = manager.prepare(raw)
        profiles.append(profile)
        path = _session(profile.directory, str(len(profiles)))
        sessions[path] = path.read_bytes()
    assert len({p.directory.name.casefold() for p in profiles}) == len(ids)
    assert len({p.name.casefold() for p in profiles}) == len(ids)
    for p in profiles:
        assert p.link_path.name == f".openclaw-{p.name}"
        assert p.link_path.resolve() == p.directory
        assert p.config_path == p.directory / "openclaw.json"
        assert p.config_path.read_bytes() == (tmp_path / "base.json").read_bytes()
    for path, contents in sessions.items():
        assert path.read_bytes() == contents


@pytest.mark.parametrize("kind", ["directory", "file", "link", "dangling", "legacy"])
@pytest.mark.parametrize("candidate", [False, True], ids=["primary", "fallback"])
def test_foreign_paths_are_left_in_place(tmp_path: Path, kind: str, candidate: bool) -> None:
    manager = _manager(tmp_path)
    owner = manager.prepare("a/b")
    assert owner.directory.name == "a-b"
    if candidate:
        owner = manager.prepare("a-b")
    manager.cleanup_link(owner)
    occupied = owner.directory
    outside = tmp_path / "outside"
    occupied.rename(outside)
    if kind == "directory":
        occupied.mkdir()
    elif kind == "file":
        occupied.write_bytes(b"foreign")
    elif kind == "legacy":
        occupied.mkdir()
        (occupied / "openclaw.json").write_bytes(b"{}")
        _session(owner.directory)
    else:
        occupied.symlink_to(outside if kind == "link" else tmp_path / "missing", target_is_directory=True)
    # Windows can expose the substitution path (including a device prefix).
    # Compare the stored target before and after, including for dangling links.
    previous_target = occupied.readlink() if occupied.is_symlink() else None
    before = occupied.lstat()
    result = manager.prepare("a-b" if candidate else "a/b")
    assert result.directory != occupied
    assert result.link_path.resolve() == result.directory
    assert occupied.lstat().st_ino == before.st_ino
    assert (outside / "openclaw.json").read_bytes() == (tmp_path / "base.json").read_bytes()
    if kind == "file":
        assert occupied.read_bytes() == b"foreign"
    elif kind == "legacy":
        assert (occupied / "agents/main/sessions/history.jsonl").is_file()
    elif kind in ("link", "dangling"):
        assert occupied.readlink() == previous_target
        expected = outside if kind == "link" else tmp_path / "missing"
        assert occupied.resolve(strict=False) == expected.resolve(strict=False)
        assert not (tmp_path / "missing").exists()
    else:
        assert not list(occupied.iterdir())


@pytest.mark.parametrize("symlink", [False, True])
def test_unclaimed_cli_path_is_not_reused(tmp_path: Path, symlink: bool) -> None:
    manager = _manager(tmp_path)
    first = manager.prepare("case")
    manager.cleanup_link(first)
    first.directory.rename(tmp_path / "archive")
    if symlink:
        first.link_path.symlink_to(first.directory, target_is_directory=True)
    else:
        first.link_path.write_bytes(b"occupied")
    previous_target = first.link_path.readlink() if symlink else None
    second = manager.prepare("case")
    assert second.link_path != first.link_path
    assert second.link_path.resolve() == second.directory
    manager.cleanup_link(second)
    if symlink:
        assert first.link_path.readlink() == previous_target
        assert first.link_path.resolve(strict=False) == first.directory.resolve(strict=False)
        assert not first.directory.exists()
    else:
        assert first.link_path.read_bytes() == b"occupied"


@pytest.mark.parametrize("kind", ["missing", "corrupt", "link", "directory"])
def test_ambiguous_owner_is_never_replaced(tmp_path: Path, kind: str) -> None:
    manager = _manager(tmp_path)
    profile = manager.prepare("case")
    session = _session(profile.directory)
    marker = profile.directory / ".swe-runner-instance-id"
    marker.rename(tmp_path / "owner")
    if kind == "link":
        marker.symlink_to(tmp_path / "owner")
    elif kind == "directory":
        marker.mkdir()
    elif kind == "corrupt":
        marker.write_bytes(b"case\xff")
    assert manager.prepare("case").directory != profile.directory
    assert session.is_file()


def test_redo_recovers_disambiguated_owner_after_interruption(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _manager(tmp_path)
    first = manager.prepare("a/b")
    other = _session(first.directory)
    second = manager.prepare("a-b")
    transcript = _session(second.directory)
    manager.cleanup_link(second)
    manager = _manager(tmp_path)
    rename = Path.rename

    def interrupt(path: Path, target: Path) -> Path:
        if path.name == "new" and target == second.directory:
            raise KeyboardInterrupt
        return rename(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", interrupt)
        with pytest.raises(KeyboardInterrupt):
            manager.prepare("a-b")
    assert transcript.is_file() and other.is_file()
    assert not second.link_path.is_symlink()
    assert not list((tmp_path / "run").glob(".profile-*"))
    (tmp_path / "base.json").write_bytes(b'{"updated":true}')
    assert manager.prepare("a-b") == second
    assert second.config_path.read_bytes() == b'{"updated":true}'
    assert not transcript.exists()
    assert other.is_file() and first.link_path.resolve() == first.directory


def test_changed_directory_is_not_discarded_during_redo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _manager(tmp_path)
    profile = manager.prepare("case")
    session = _session(profile.directory)
    archived = tmp_path / "archived"
    rename = Path.rename

    def swap_before_backup(path: Path, target: Path) -> Path:
        if path == profile.directory and target.name == "previous":
            rename(path, archived)
            path.mkdir()
            (path / "foreign").write_bytes(b"occupied")
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", swap_before_backup)
    with pytest.raises(AgentEnvironmentError, match="changed"):
        manager.prepare("case")
    assert (archived / session.relative_to(profile.directory)).is_file()
    assert (profile.directory / "foreign").read_bytes() == b"occupied"


def test_blocked_restore_keeps_the_previous_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _manager(tmp_path)
    first = manager.prepare("a/b")
    original = _session(first.directory)
    second = manager.prepare("a-b")
    transcript = _session(second.directory)
    contents = transcript.read_bytes()
    rename = Path.rename

    def block_restore(path: Path, target: Path) -> Path:
        if path.name == "new" and target == second.directory:
            target.mkdir()
            (target / "foreign").write_bytes(b"occupied")
            raise OSError("install failed")
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", block_restore)
    with pytest.raises(OSError, match="install failed"):
        manager.prepare("a-b")
    assert (second.directory / "foreign").read_bytes() == b"occupied"
    assert original.is_file()
    (previous,) = (tmp_path / "run").glob(".profile-*/previous")
    assert (previous / transcript.relative_to(second.directory)).read_bytes() == contents


def test_redo_keeps_its_path_when_an_earlier_slot_reopens(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    first = manager.prepare("a/b")
    second = manager.prepare("a-b")
    manager.cleanup_link(first)
    first.directory.rename(tmp_path / "archived")
    assert _manager(tmp_path).prepare("a-b") == second


def test_parallel_preparations_claim_different_directories(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    barrier = Barrier(3, timeout=5)

    def ready(_: Path) -> None:
        barrier.wait()

    def prepare(raw: str) -> OpenClawCaseProfile:
        return manager.prepare(raw, prepare_staged=ready)

    with ThreadPoolExecutor(max_workers=3) as pool:
        profiles = list(pool.map(prepare, ["a/b", "a-b", "a:b"]))
    assert len({p.directory for p in profiles}) == 3
    for profile in profiles:
        assert profile.link_path.resolve() == profile.directory
        assert profile.config_path.is_file()


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "  ",
        "\t",
        "a\x00b",
        "c\nd",
        "x\ry",
        "a\x7f",
        "b\x85",
        "a\u202eb",
        ".",
        "..",
        "... ",
        "---",
        "___",
        "@#$",
        "。！",
        "../..",
        "./foo",
        "a/./b",
        "foo/.",
        "../bar",
        "a/../b",
        "foo/..",
        r"..\bar",
        r"foo\.\bar",
        r"foo\..",
        r"a/..\b",
    ],
)
def test_invalid_id_has_no_disk_effects(tmp_path: Path, raw: str) -> None:
    manager = _manager(tmp_path)
    with pytest.raises(ValueError, match="instance_id"):
        manager.prepare(raw)
    assert list(tmp_path.iterdir()) == [tmp_path / "base.json"]


@pytest.mark.parametrize("raw", ["bad\nid", "@#$", "./foo", r"a\..\b"])
def test_adapter_checks_id_before_workspace_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sample_instance: SWEInstance, raw: str
) -> None:
    def unexpected_setup(*args: object, **kwargs: object) -> None:
        pytest.fail("workspace preparation reached for invalid ID")

    monkeypatch.setattr(adapter, "prepare_workspace_from_image", unexpected_setup)
    agent = adapter.OpenClawAdapter(base_config_path=tmp_path / "base.json", profile_link_root=tmp_path / "links")
    settings = Settings(agent=AgentConfig(name="openclaw"), output=OutputConfig(output_dir=tmp_path / "run"))
    with pytest.raises(ValueError, match="instance_id"):
        agent.prepare(sample_instance.model_copy(update={"instance_id": raw}), settings)
    assert not list(tmp_path.iterdir())


def test_profile_root_cannot_redirect_installs(tmp_path: Path) -> None:
    root = tmp_path / "run/openclaw-profiles"
    root.parent.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    root.symlink_to(outside, target_is_directory=True)
    with pytest.raises(AgentEnvironmentError, match="profile"):
        _manager(tmp_path).prepare("case")
    assert not list(outside.iterdir())
    assert not (tmp_path / "links").exists()


def test_adapter_and_trace_collection_follow_the_selected_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sample_instance: SWEInstance
) -> None:
    base = tmp_path / "base.json"
    base.write_bytes(b"{}")
    links = tmp_path / "links"
    output = tmp_path / "run"
    workspace = tmp_path / "workspace"
    settings = Settings(agent=AgentConfig(name="openclaw"), output=OutputConfig(output_dir=output))
    agent = adapter.OpenClawAdapter(base_config_path=base, profile_link_root=links)
    commands: list[list[str]] = []

    def prepare_repo(*args: object, **kwargs: object) -> Path:
        repo = workspace / "repo"
        repo.mkdir(parents=True)
        return repo

    def run(cmd: list[str], **kwargs: object) -> CommandResult:
        stdout = ""
        if cmd[0] == "openclaw":
            commands.append(cmd)
            assert cmd[1] == "--profile"
            directory = (links / f".openclaw-{cmd[2]}").resolve(strict=True)
            if cmd[3] == "agent":
                _session(directory, cmd[cmd.index("--session-id") + 1])
            else:
                stdout = json.dumps({"sandbox": {"workspaceRoot": str(workspace / "openclaw-workspace")}})
        return CommandResult(args=tuple(cmd), returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(adapter, "default_workspace_root", lambda _: workspace)
    monkeypatch.setattr(adapter, "prepare_workspace_from_image", prepare_repo)
    monkeypatch.setattr(adapter, "get_git_revision", lambda _: "base")
    monkeypatch.setattr(sandbox, "run_command", run)
    monkeypatch.setattr(client, "run_command", run)
    results = []
    for raw in ["org/repo__1", "org-repo__1"]:
        commands.clear()
        instance = sample_instance.model_copy(update={"instance_id": raw, "image_name": "local:test"})
        prepared = agent.prepare(instance, settings)
        try:
            result = agent.run(prepared)
            result.metadata = {**prepared.metadata, **result.metadata}
            directory = Path(result.metadata["openclaw_profile_dir"])
            assert Path(result.metadata["openclaw_config_path"]) == directory / "openclaw.json"
            assert (links / f".openclaw-{result.metadata['openclaw_profile']}").resolve() == directory
            results.append(
                InstanceResult(instance=instance, agent_result=result, prediction=None, success=result.success)
            )
        finally:
            prepared.cleanup()
        assert {cmd[2] for cmd in commands} == {prepared.metadata["openclaw_profile"]}
        assert {cmd[3] for cmd in commands} == {"agent", "sandbox"}

    report = RunReport.from_results(results, started_at_ns=1, ended_at_ns=2)
    assert len(set(report.metadata_mappings["openclaw_profile_dirs"].values())) == 2
    metadata_path = RunOutputStore(output).write_run_metadata(
        RunMetadataSnapshot(
            started_at_ns=1,
            ended_at_ns=2,
            agent_name="openclaw",
            workers=1,
            instance_ids=report.instance_ids,
            succeeded=report.succeeded,
            metadata_mappings=report.metadata_mappings,
        )
    )
    for root in (None, output / "openclaw-profiles"):
        plan = TraceCollectionPlan.resolve(run_metadata_path=metadata_path, openclaw_profiles_dir=root)
        files = plan.collect(tmp_path / "traces")
        assert files is not None and len(files) == 2
        traces = [json.loads(path.read_bytes()) for path in files]
        assert {row["issue_id"]: row["session_id"] for row in traces} == report.metadata_mappings["session_ids"]
