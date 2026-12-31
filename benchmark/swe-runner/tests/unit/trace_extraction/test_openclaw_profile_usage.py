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

"""Exercise token reports across upgrades and profile collisions."""

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from swe_runner.agents.openclaw.profile import OpenClawCaseProfileManager
from swe_runner.cli import app
from swe_runner.trace_extraction.openclaw_jsonl import iter_openclaw_jsonl_traces
from swe_runner.trace_extraction.openclaw_sqlite import SqliteUsageError, read_profiles_usage


def _manager(run: Path) -> OpenClawCaseProfileManager:
    config = run / "base.json"
    config.write_bytes(b"{}")
    return OpenClawCaseProfileManager(output_dir=run, base_config_path=config, profile_link_root=run / "links")


def _store(directory: Path, tokens: int) -> Path:
    store = directory / "agents/main/agent/openclaw-agent.sqlite"
    store.parent.mkdir(parents=True)
    usage = {"input": tokens, "output": 2, "cacheRead": 3}
    event = {"message": {"role": "assistant", "usage": usage}}
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("CREATE TABLE transcript_events (session_id TEXT, seq INTEGER, event_json TEXT)")
        db.execute("INSERT INTO transcript_events VALUES ('s1', 1, ?)", (json.dumps(event),))
        db.execute("CREATE TABLE trajectory_runtime_events (event_json TEXT)")
    return store


@pytest.mark.parametrize(
    ("instance", "slug"),
    [
        ("case", "case"),
        ("org/repo", "org-repo"),
        ("org#repo", "org-repo"),
        (".例.v1.", "例.v1"),
        ("org:repo", "org-repo"),
        ("é/case", "é-case"),
    ],
)
def test_token_report_after_legacy_redo(tmp_path: Path, instance: str, slug: str) -> None:
    root = tmp_path / "openclaw-profiles"
    old = _store(root / slug, 900)
    original = old.read_bytes()
    manager = _manager(tmp_path)
    report = tmp_path / "report.json"
    runner = CliRunner()
    args = ["token-report", "--profiles-dir", str(root), "--arm", "local", "-o"]
    for tokens in (10, 20):
        current = manager.prepare(instance)
        active = _store(current.directory, tokens)
        result = runner.invoke(app, [*args, str(report)])
        assert result.exit_code == 0, result.output
        data = json.loads(report.read_bytes())
        assert list(data["instances"]) == [instance]
        assert active.samefile(data["instances"][instance]["store_path"])
        assert data["totals"]["instances"] == 1
        assert data["totals"]["requests"] == 1
        assert data["totals"]["prompt_tokens"] == tokens + 3
        assert data["totals"]["instances_without_aggregate"] == [instance]
        assert old.read_bytes() == original

    result = runner.invoke(app, [*args, str(old)])
    assert result.exit_code == 1
    assert "input SQLite store" in result.output
    assert old.read_bytes() == original


def test_colliding_owners_and_unrelated_legacy_store(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    root = tmp_path / "openclaw-profiles"
    _store(root / "legacy", 5)
    cases = {"org/例.v1": 10, "org#例.v1": 20, "org-例.v1": 30, "org_例.v1": 40}
    for instance, tokens in cases.items():
        _store(manager.prepare(instance).directory, tokens)
    usages = read_profiles_usage(root)
    assert {key: u.input_tokens for key, u in usages.items()} == {"legacy": 5, **cases}


@pytest.mark.parametrize("reverse", [False, True])
def test_retained_legacy_profile_needs_one_owner(tmp_path: Path, reverse: bool) -> None:
    root = tmp_path / "openclaw-profiles"
    legacy, current = root / "a-b", root / "a-b--current"
    _store(legacy, 900)
    _store(current, 10)
    (current / ".swe-runner-instance-id").write_bytes(b"a-b")
    owners = ["a/b", "a#b"]
    if reverse:
        owners.reverse()
    paths = {owner: str(legacy) for owner in owners}
    paths["a-b"] = str(current)
    metadata = tmp_path / "run_metadata.json"
    metadata.write_text(json.dumps({"openclaw_profile_dirs": paths}), encoding="utf-8")
    report = tmp_path / "report.json"
    report.write_bytes(b"previous")
    args = ["token-report", "--profiles-dir", str(root), "--arm", "local", "-o", str(report)]
    runner = CliRunner()

    result = runner.invoke(app, args)
    assert result.exit_code == 1, result.output
    assert "ambiguous" in result.output and "a-b" in result.output
    assert report.read_bytes() == b"previous"

    del paths[owners[1]]
    metadata.write_text(json.dumps({"openclaw_profile_dirs": paths}), encoding="utf-8")
    retry = runner.invoke(app, args)
    assert retry.exit_code == 0, retry.output
    instances = json.loads(report.read_bytes())["instances"]
    assert {k: v["input_tokens"] for k, v in instances.items()} == {owners[0]: 900, "a-b": 10}


@pytest.mark.parametrize("reverse", [False, True])
def test_repeated_recorded_owner_cannot_choose_between_installed_profiles(tmp_path: Path, reverse: bool) -> None:
    root = tmp_path / "openclaw-profiles"
    paths = [root / "a-b", root / "a-b--current"]
    for directory, tokens in zip(paths, (10, 900), strict=True):
        _store(directory, tokens)
        (directory / ".swe-runner-instance-id").write_bytes(b"a/b")
    if reverse:
        paths.reverse()
    fields = ",".join(f'"a/b":{json.dumps(str(path))}' for path in paths)
    metadata = tmp_path / "run_metadata.json"
    metadata.write_text('{"openclaw_profile_dirs":{' + fields + "}}", encoding="utf-8-sig")
    with pytest.raises(SqliteUsageError, match="ambiguous.*a/b"):
        read_profiles_usage(root)

    # A stale path and repeated references to one surviving installation agree.
    choices = (paths[0], paths[0], root / "archived")
    fields = ",".join(f'"a/b":{json.dumps(str(path))}' for path in choices)
    metadata.write_text('{"openclaw_profile_dirs":{' + fields + "}}", encoding="utf-8")
    assert read_profiles_usage(root)["a/b"].input_tokens == (900 if reverse else 10)


@pytest.mark.parametrize(("old_id", "new_id"), [("a-b", "a/b"), ("a#b", "a-b")])
def test_recorded_distinct_legacy_owner_survives_slug_collision(tmp_path: Path, old_id: str, new_id: str) -> None:
    root = tmp_path / "openclaw-profiles"
    _store(root / "a-b", 10)
    current = _manager(tmp_path).prepare(new_id).directory
    _store(current, 20)
    paths = {old_id: str(root / "a-b"), new_id: str(current)}
    (tmp_path / "run_metadata.json").write_text(json.dumps({"openclaw_profile_dirs": paths}), encoding="utf-8")
    assert {k: u.input_tokens for k, u in read_profiles_usage(root).items()} == {old_id: 10, new_id: 20}


@pytest.mark.parametrize(
    ("target", "alias"),
    [
        ("metadata", "direct"),
        ("metadata", "hardlink"),
        ("owner", "direct"),
        ("owner", "symlink"),
        ("legacy", "direct"),
        ("legacy", "symlink"),
    ],
)
def test_token_report_preserves_profile_selection(tmp_path: Path, target: str, alias: str) -> None:
    root = tmp_path / "openclaw-profiles"
    legacy = root / "a-b"
    _store(legacy, 10)
    current = _manager(tmp_path).prepare("a/b").directory
    _store(current, 20)
    metadata = tmp_path / "run_metadata.json"
    paths = {"a-b": str(legacy), "a/b": str(current)}
    metadata.write_text(json.dumps({"openclaw_profile_dirs": paths}), encoding="utf-8")
    marker = ".swe-runner-instance-id"
    source = {"metadata": metadata, "owner": current / marker, "legacy": legacy / marker}[target]
    previous = source.read_bytes() if source.exists() else None
    output = tmp_path / "report.json"
    if alias == "direct":
        output = source
    elif alias == "hardlink":
        output.hardlink_to(source)
    else:
        try:
            output.symlink_to(source)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")

    args = ["token-report", "--profiles-dir", str(root), "--arm", "local", "-o"]
    runner = CliRunner()
    result = runner.invoke(app, [*args, str(output)])
    assert result.exit_code == 1, result.output
    assert "profile metadata" in result.output
    assert (source.read_bytes() if source.exists() else None) == previous
    if alias == "hardlink":
        assert output.samefile(source)
    report = tmp_path / "separate.json"
    retry = runner.invoke(app, [*args, str(report)])
    assert retry.exit_code == 0, retry.output
    instances = json.loads(report.read_bytes())["instances"]
    assert {k: v["input_tokens"] for k, v in instances.items()} == {"a-b": 10, "a/b": 20}


@pytest.mark.parametrize("relative", ["reports/tokens.json", "case/.swe-runner-instance-id/report.json"])
def test_token_report_does_not_create_profile_inputs(tmp_path: Path, relative: str) -> None:
    root = tmp_path / "profiles"
    _store(root / "case", 10)
    args = ["token-report", "--profiles-dir", str(root), "--arm", "local", "-o"]
    runner = CliRunner()
    output = root / relative
    result = runner.invoke(app, [*args, str(output)])
    assert result.exit_code == 1, result.output
    assert not output.parent.exists()
    # Ordinary files do not participate in profile discovery.
    retry = runner.invoke(app, [*args, str(root / "tokens.json")])
    assert retry.exit_code == 0, retry.output
    assert list(read_profiles_usage(root)) == ["case"]


@pytest.mark.parametrize("recorded", ["primary", "fallback", "stale", "malformed"])
def test_duplicate_owner_prefers_recorded_path_then_redo_order(tmp_path: Path, recorded: str) -> None:
    root = tmp_path / "openclaw-profiles"
    primary = root / "a-b"
    primary.mkdir(parents=True)
    manager = _manager(tmp_path)
    fallback = manager.prepare("a/b").directory
    _store(fallback, 20)
    marker = ".swe-runner-instance-id"
    shutil.copyfile(fallback / marker, primary / marker)
    _store(primary, 10)
    path = {"primary": primary, "fallback": fallback}.get(recorded, tmp_path / "other" / primary.name)
    metadata = json.dumps({"openclaw_profile_dirs": {"a/b": str(path)}})
    (tmp_path / "run_metadata.json").write_text("{" if recorded == "malformed" else metadata, encoding="utf-8")
    usages = read_profiles_usage(root)
    assert list(usages) == ["a/b"]
    assert usages["a/b"].input_tokens == (10 if recorded == "primary" else 20)


@pytest.mark.parametrize("owner", ["case\\", "case/"])
def test_report_retains_historical_owner_without_allowing_a_new_profile(tmp_path: Path, owner: str) -> None:
    root = tmp_path / "openclaw-profiles"
    for name, marker, tokens in (("older", owner, 29), ("current", "case", 11)):
        _store(root / name, tokens)
        (root / name / ".swe-runner-instance-id").write_text(marker, encoding="utf-8")
    with pytest.raises(ValueError, match="instance_id"):
        _manager(tmp_path).prepare(owner)
    usages = read_profiles_usage(root)
    assert {key: usage.input_tokens for key, usage in usages.items()} == {owner: 29, "case": 11}

    # A recorded replacement still belongs to the original, untrimmed ID.
    replacement = root / "replacement"
    _store(replacement, 37)
    (replacement / ".swe-runner-instance-id").write_text(owner, encoding="utf-8")
    metadata = {"openclaw_profile_dirs": {owner: str(replacement)}}
    (tmp_path / "run_metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    assert read_profiles_usage(root)[owner].input_tokens == 37


def test_hidden_directories_and_invalid_markers_are_not_legacy_profiles(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    _store(root / "legacy", 1)
    for name in (".staged-case", ".backup-case", ".other"):
        _store(root / name, 100)
    for index, value in enumerate([b"", b"\xff", b"../a", b"bad\n", b"---", b"/case/", b"\\case\\", b"case/../"]):
        path = root / f"corrupt-{index}"
        _store(path, 200)
        (path / ".swe-runner-instance-id").write_bytes(value)
    (root / "linked").mkdir()
    (root / "linked/.swe-runner-instance-id").symlink_to(tmp_path / "missing")
    assert list(read_profiles_usage(root)) == ["legacy"]


def test_legacy_directories_keep_their_names_without_a_replacement(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    for name in ("a-b", "a_b", "a-b--0123456789ab"):
        _store(root / name, 4)
    assert sorted(read_profiles_usage(root)) == ["a-b", "a-b--0123456789ab", "a_b"]


def test_profile_alias_cannot_bypass_store_identity_check(tmp_path: Path) -> None:
    current = _manager(tmp_path).prepare("a/b").directory
    _store(current, 10)
    (current.parent / "alias").symlink_to(current, target_is_directory=True)
    with pytest.raises(SqliteUsageError, match="same SQLite store"):
        read_profiles_usage(current.parent)


def test_unrecognized_duplicate_installations_are_ambiguous(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    for name in ("one", "two"):
        _store(root / name, 1)
        (root / name / ".swe-runner-instance-id").write_bytes(b"org/repo")
    with pytest.raises(SqliteUsageError, match="ambiguous OpenClaw profiles"):
        read_profiles_usage(root)


def test_unreadable_superseded_store_is_not_opened(tmp_path: Path) -> None:
    root = tmp_path / "openclaw-profiles"
    _store(root / "a-b", 10).write_bytes(b"not sqlite")
    current = _manager(tmp_path).prepare("a/b").directory
    with pytest.raises(SqliteUsageError, match="no agent SQLite store"):
        read_profiles_usage(root)
    _store(current, 20)
    assert read_profiles_usage(root)["a/b"].input_tokens == 20


def test_multiple_jsonl_sessions_remain_separate_from_sqlite_usage(tmp_path: Path) -> None:
    profile = _manager(tmp_path).prepare("org/case").directory
    _store(profile, 10)
    sessions = profile / "agents/org-case/sessions"
    sessions.mkdir(parents=True)
    for sid in ("first", "second"):
        records = [
            {"type": "session", "id": sid},
            {"role": "user", "content": "task"},
            {"role": "assistant", "usage": {"input": 50, "output": 2}},
        ]
        (sessions / f"{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    traces = iter_openclaw_jsonl_traces(profiles_root=profile.parent, start_ns=0, end_ns=10**20)
    assert {trace["session_id"] for trace in traces} == {"first", "second"}
    assert sum(trace["total_input_tokens"] for trace in traces) == 100
    assert read_profiles_usage(profile.parent)["org/case"].input_tokens == 10


def test_token_report_requires_a_complete_agent_scan(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    profile = root / "case"
    store = _store(profile, 10)
    original = store.read_bytes()
    agents = profile / "agents"
    other = agents / "other" / "agent"
    other.parent.mkdir()
    try:
        other.symlink_to("agent", target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    runner = CliRunner()
    args = ["token-report", "--profiles-dir", str(root), "--arm", "local", "-o"]
    report = tmp_path / "report.json"
    report.write_bytes(b"previous")
    fresh = tmp_path / "new" / "report.json"
    for output in (report, fresh):
        result = runner.invoke(app, [*args, str(output)])
        assert result.exit_code == 1, result.output
        assert "cannot scan profile" in result.output
    assert report.read_bytes() == b"previous"
    assert not fresh.parent.exists()
    assert store.read_bytes() == original

    other.unlink()
    other.mkdir()
    (agents / "notes").write_text("not an agent", encoding="utf-8")
    retry = runner.invoke(app, [*args, str(report)])
    assert retry.exit_code == 0, retry.output
    assert json.loads(report.read_bytes())["totals"]["prompt_tokens"] == 13
