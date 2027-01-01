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

"""Tests for scripts/check_openclaw_env.py."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "check_openclaw_env.py"


@pytest.fixture(scope="module")
def script_mod():
    spec = importlib.util.spec_from_file_location("test_check_openclaw_env", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["test_check_openclaw_env"] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def test_fix_keeps_workspace_named_config_and_backups(script_mod, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = Path("workspace-claweval-profile.json")
    config.write_text('{"agents":{"list":[{"id":"claweval-old"}]}}', encoding="utf-8")
    backups = [Path(str(config) + suffix) for suffix in (".bak", ".last-good")]
    for backup in backups:
        backup.write_text("{}\n", encoding="utf-8")
    stale = tmp_path / "workspace-claweval-stale"
    stale.mkdir()
    assert script_mod.check_filesystem(config) == [f"workspace dir exists: {stale.name}"]

    with (
        patch.object(script_mod, "_fix_processes", return_value=[]),
        patch.object(script_mod, "_fix_docker_containers", return_value=[]),
        patch.object(script_mod, "check_processes", return_value=[]),
        patch.object(script_mod, "check_docker_containers", return_value=[]),
        pytest.raises(SystemExit) as result,
    ):
        script_mod.main(["--config", str(config), "--fix"])

    assert result.value.code == 0
    assert not stale.exists()
    assert b"claweval-old" not in config.read_bytes()
    assert all(path.read_bytes() == config.read_bytes() for path in backups)
    assert script_mod.check_filesystem(config) == []


@pytest.mark.parametrize(
    "relative",
    ["agents/claweval-live/nested/config.json", "mcporter/claw-eval-live.json"],
)
def test_fix_keeps_config_link_and_target(script_mod, tmp_path, relative):
    config = tmp_path / "openclaw.json"
    target = tmp_path / relative
    target.parent.mkdir(parents=True)
    target.write_bytes(b"{}\n")
    link = tmp_path / "workspace-claweval-link"
    try:
        link.symlink_to(relative)
        config.symlink_to(link.name)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    stale = tmp_path / "agents" / "claweval-stale"
    stale.mkdir(parents=True)
    old = tmp_path / "mcporter" / "claw-eval-stale.json"
    old.parent.mkdir(exist_ok=True)
    old.write_bytes(b"{}\n")

    removed = script_mod._fix_filesystem(config)
    assert config.read_bytes() == b"{}\n"
    assert target.exists() and link.is_symlink()
    assert not stale.exists() and not old.exists()
    assert len(removed) == 2
    assert script_mod.check_filesystem(config) == []


def test_filesystem_cleanup_only_removes_unrelated_files(script_mod, tmp_path):
    config = tmp_path / "workspace-claweval-current.json"
    files = [config, Path(str(config) + ".bak"), Path(str(config) + ".last-good")]
    for i, path in enumerate(files):
        path.write_bytes(str(i).encode())
    stale = tmp_path / "workspace-claweval-current.json.old"
    stale.write_bytes(b"stale")

    assert script_mod._fix_filesystem(config) == [f"removed {stale}"]
    assert [p.read_bytes() for p in files] == [b"0", b"1", b"2"]
    assert not stale.exists()
    assert script_mod.check_filesystem(config) == []


def test_missing_config_is_not_an_issue(script_mod, tmp_path):
    """A machine that never ran openclaw is clean, not artifact-polluted."""
    missing = tmp_path / "openclaw.json"
    with patch.object(script_mod, "OPENCLAW_CONFIG", missing):
        assert script_mod.check_config() == []


def test_config_with_claweval_agent_is_an_issue(script_mod, tmp_path):
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(
        '{"agents": {"list": [{"id": "claweval-t1"}]},'
        ' "mcp": {"servers": {}}, "tools": {}}'
    )
    with patch.object(script_mod, "OPENCLAW_CONFIG", cfg):
        issues = script_mod.check_config()
    assert any("claweval agents in config" in i for i in issues)


def test_fix_env_succeeds_when_config_absent(script_mod, tmp_path, capsys):
    """--fix must not report failure merely because openclaw.json is absent.

    Every destructive cleanup helper is patched: _fix_processes kills
    real processes and _fix_docker_containers removes real containers,
    so this test must never execute either for real. The call
    assertions pin that fix_env()'s path does reach them — which is
    exactly why an unpatched list is dangerous, not theoretical.
    """
    missing = tmp_path / "openclaw.json"
    with patch.object(script_mod, "OPENCLAW_CONFIG", missing), \
         patch.object(script_mod, "_fix_filesystem",
                      return_value=["removed workspace dir"]) as fix_fs, \
         patch.object(script_mod, "_fix_processes",
                      return_value=[]) as fix_procs, \
         patch.object(script_mod, "_fix_docker_containers",
                      return_value=[]) as fix_docker, \
         patch.object(script_mod, "check_filesystem", return_value=[]), \
         patch.object(script_mod, "check_processes", return_value=[]), \
         patch.object(script_mod, "check_docker_containers", return_value=[]):
        assert script_mod.fix_env() is True
        fix_fs.assert_called_once()
        fix_procs.assert_called_once()
        fix_docker.assert_called_once()
    out = capsys.readouterr().out
    assert "issue(s) remain" not in out


def test_fix_env_reports_process_tree_actions_and_clears_issue(
    script_mod, tmp_path, capsys
):
    actions = [
        "terminated pid=2101: python mock_services/gmail/server.py --port 9101",
        "terminated pid=2102: python -c 'import time; time.sleep(120)'",
    ]
    with patch.object(script_mod, "OPENCLAW_CONFIG", tmp_path / "openclaw.json"), \
         patch.object(script_mod, "_fix_filesystem", return_value=[]), \
         patch.object(script_mod, "_fix_processes", return_value=actions), \
         patch.object(script_mod, "_fix_docker_containers", return_value=[]), \
         patch.object(script_mod, "check_filesystem", return_value=[]), \
         patch.object(script_mod, "check_processes", return_value=[]), \
         patch.object(script_mod, "check_docker_containers", return_value=[]):
        assert script_mod.fix_env() is True
    out = capsys.readouterr().out
    assert "Cleanup actions (2):" in out
    assert "✓ terminated pid=2101:" in out and "✓ terminated pid=2102:" in out


@pytest.mark.parametrize(
    ("remaining_issues", "exit_code", "message"),
    [
        (["leftover workspace"], 2, "Cleanup incomplete"),
        ([], 0, "Environment is now clean"),
    ],
    ids=["artifact-remains", "artifact-cleared"],
)
def test_main_fix_rechecks_when_no_cleanup_actions(
    script_mod, tmp_path, capsys, remaining_issues, exit_code, message
):
    with (
        patch.object(sys, "argv", [str(SCRIPT_PATH), "--fix"]),
        patch.object(script_mod, "OPENCLAW_CONFIG", tmp_path / "openclaw.json"),
        patch.object(script_mod, "_fix_filesystem", return_value=[]),
        patch.object(script_mod, "_fix_processes", return_value=[]),
        patch.object(script_mod, "_fix_docker_containers", return_value=[]),
        patch.object(
            script_mod,
            "check_filesystem",
            side_effect=[["leftover workspace"], remaining_issues],
        ) as check_fs,
        patch.object(script_mod, "check_processes", return_value=[]),
        patch.object(script_mod, "check_docker_containers", return_value=[]),
        pytest.raises(SystemExit) as exc,
    ):
        script_mod.main()

    assert exc.value.code == exit_code
    assert check_fs.call_count == 2
    assert message in capsys.readouterr().out


@pytest.mark.parametrize(
    "blank_args",
    [
        ["--config", ""],
        ["--config", "   "],
        ["--config="],
        ["-c", ""],
        ["-c", "\t "],
        ["--config", "", "--fix"],
        ["--config", "   ", "--fix"],
        ["--config=", "--fix"],
        ["-c", "", "--fix"],
    ],
)
def test_cli_rejects_blank_config_without_touching_default_or_env_profile(
    tmp_path: Path, blank_args: list[str]
):
    home = tmp_path / "home"
    default_dir = home / ".openclaw"
    default_cfg = default_dir / "openclaw.json"
    default_ws = default_dir / "workspace-claweval-t1"
    default_ws.mkdir(parents=True)
    polluted = (
        '{"agents": {"list": [{"id": "claweval-t1"}]},'
        ' "mcp": {"servers": {"ce-mock-t1": {}}}, "tools": {"profile": "minimal"}}\n'
    )
    default_cfg.write_text(polluted, encoding="utf-8")

    env_dir = tmp_path / "env-profile"
    env_cfg = env_dir / "openclaw.json"
    env_ws = env_dir / "workspace-claweval-t2"
    env_ws.mkdir(parents=True)
    env_cfg.write_text(polluted, encoding="utf-8")

    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "OPENCLAW_CONFIG": str(env_cfg),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
        }
    )
    res = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *blank_args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert res.returncode == 2
    assert "--config must not be empty" in res.stderr
    assert "Checking" not in res.stdout
    assert default_cfg.read_text(encoding="utf-8") == polluted
    assert default_ws.is_dir()
    assert env_cfg.read_text(encoding="utf-8") == polluted
    assert env_ws.is_dir()


def test_main_rejects_nul_config_and_omitted_config_keeps_default_fallback(
    script_mod, tmp_path: Path, capsys
):
    with (
        patch.object(script_mod, "check_config") as check_cfg,
        patch.object(script_mod, "fix_env") as fix_fn,
        pytest.raises(SystemExit) as nul_exc,
    ):
        script_mod.main(["--config", "bad\x00openclaw.json", "--fix"])

    assert nul_exc.value.code == 2
    assert "NUL" in capsys.readouterr().err
    check_cfg.assert_not_called()
    fix_fn.assert_not_called()

    seen: list[object] = []
    with (
        patch.object(script_mod, "OPENCLAW_CONFIG", tmp_path / "openclaw.json"),
        patch.object(
            script_mod,
            "check_config",
            side_effect=lambda c=None: seen.append(c) or [],
        ),
        patch.object(script_mod, "check_filesystem", return_value=[]),
        patch.object(script_mod, "check_processes", return_value=[]),
        patch.object(script_mod, "check_docker_containers", return_value=[]),
        pytest.raises(SystemExit) as ok_exc,
    ):
        script_mod.main([])

    assert ok_exc.value.code == 0
    assert seen == [None]


def _run_script(args: list[str], *, cwd: Path | None = None, home_val: str | None = None):
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    if os.environ.get("SYSTEMROOT"):
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    if home_val is not None:
        env.update({"HOME": home_val, "USERPROFILE": home_val})
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        cwd=cwd, env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=30, check=False,
    )


@pytest.mark.parametrize("home_val", ["", "   ", "bad\x85home"])
@pytest.mark.parametrize("cli_args", [[], ["--fix"], ["--config", "~/openclaw.json"]])
def test_cli_rejects_unavailable_or_blank_home_without_touching_cwd(
    tmp_path: Path, home_val: str | None, cli_args: list[str]
):
    cwd_cfg = tmp_path / ".openclaw" / "openclaw.json"
    cwd_cfg.parent.mkdir(parents=True)
    polluted = '{"agents": {"list": [{"id": "claweval-t1"}]}}\n'
    cwd_cfg.write_text(polluted, encoding="utf-8")
    res = _run_script(cli_args, cwd=tmp_path, home_val=home_val)
    assert res.returncode == 2
    assert "home directory is unavailable or blank" in res.stderr
    assert "Checking" not in res.stdout
    assert cwd_cfg.read_text(encoding="utf-8") == polluted


def test_explicit_config_without_home_dot_tilde_anchoring_and_nul_guard(
    script_mod, tmp_path: Path, monkeypatch
):
    explicit_cfg = tmp_path / "explicit.json"
    explicit_cfg.write_text('{"agents": {"list": []}}\n', encoding="utf-8")
    res = _run_script(["--config", str(explicit_cfg)])
    assert res.returncode in (0, 1) and "Traceback" not in res.stderr

    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    home_cfg, local_tilde = home / "openclaw.json", work / "~" / "openclaw.json"
    local_tilde.parent.mkdir(parents=True)
    home_cfg.write_text('{"owner": "home"}\n', encoding="utf-8")
    local_tilde.write_text('{"owner": "local"}\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(work)
    resolved = script_mod.resolve_openclaw_config_path("./~/openclaw.json")
    assert resolved.resolve() == local_tilde.resolve()
    script_mod.atomic_write_config(resolved, {"owner": "updated"})
    assert '"updated"' in local_tilde.read_text(encoding="utf-8")
    assert '"home"' in home_cfg.read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="NUL"):
        script_mod.resolve_openclaw_config_path("bad\x00cfg.json")
    with patch.object(script_mod, "OPENCLAW_CONFIG", "bad\x00cfg.json"), pytest.raises(SystemExit) as exc:
        script_mod.main([])
    assert exc.value.code == 2


@pytest.fixture
def linked_profile(script_mod, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Only the directory links leading to the profile cross a cleanup candidate."""
    for name in (
        "check_processes",
        "check_docker_containers",
        "_fix_processes",
        "_fix_docker_containers",
    ):
        monkeypatch.setattr(script_mod, name, lambda: [])

    workspace = tmp_path / "workspace-claweval-live"
    workspace.mkdir()
    (workspace / "notes.txt").write_bytes(b"keep")
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "default.json").write_bytes(b"{}\n")
    config = tmp_path / "openclaw.json"
    try:
        (workspace / "active").symlink_to("../profiles", target_is_directory=True)
        (tmp_path / "current").symlink_to(
            "workspace-claweval-live/active", target_is_directory=True
        )
        config.symlink_to("current/default.json")
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    assert config.read_bytes() == b"{}\n"
    return config


def test_linked_profile_clean_cli(script_mod, linked_profile: Path, capsys) -> None:
    for flags in ([], ["--fix"]):
        with (
            patch.object(script_mod, "fix_env") as cleanup,
            pytest.raises(SystemExit) as result,
        ):
            script_mod.main(["--config", str(linked_profile), *flags])

        assert result.value.code == 0
        cleanup.assert_not_called()
        output = capsys.readouterr().out
        assert "Environment is clean" in output
        assert "workspace-claweval-live" not in output


def test_linked_profile_check_lists_only_stale_entries(
    script_mod, linked_profile: Path, capsys
) -> None:
    stale = linked_profile.parent / "workspace-claweval-old"
    stale.mkdir()
    with pytest.raises(SystemExit) as result:
        script_mod.main(["-c", str(linked_profile)])

    assert result.value.code == 1
    output = capsys.readouterr().out
    assert "Found 1 issue(s)" in output
    assert f"workspace dir exists: {stale}" in output
    assert "workspace-claweval-live" not in output
    assert "--fix" in output
    for pattern in ("workspace-claweval-*", "agents/claweval-*", "mcporter/claw-eval-*"):
        assert pattern not in output
    assert stale.is_dir()
    assert linked_profile.read_bytes() == b"{}\n"


def test_linked_profile_fix_from_environment(
    script_mod, linked_profile: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.chdir(linked_profile.parent)
    monkeypatch.setenv("OPENCLAW_CONFIG", linked_profile.name)
    stale = Path("agents/claweval-old")
    stale.mkdir(parents=True)
    with pytest.raises(SystemExit) as result:
        script_mod.main(["--fix"])

    assert result.value.code == 0
    assert "Environment is now clean" in capsys.readouterr().out
    assert not stale.exists()
    assert Path("workspace-claweval-live/notes.txt").read_bytes() == b"keep"
    assert linked_profile.read_bytes() == b"{}\n"
    assert script_mod.check_filesystem() == []


def test_linked_profile_fix_updates_target_and_backups(
    script_mod, linked_profile: Path
) -> None:
    target = linked_profile.resolve()
    linked_profile.write_bytes(b'{"tools":{"profile":"minimal"}}')
    with pytest.raises(SystemExit) as result:
        script_mod.main(["--config", str(linked_profile), "--fix"])

    assert result.value.code == 0
    assert linked_profile.is_symlink()
    assert linked_profile.resolve(strict=True) == target
    assert b'"coding"' in linked_profile.read_bytes()
    for suffix in (".bak", ".last-good"):
        assert Path(str(target) + suffix).read_bytes() == linked_profile.read_bytes()
    assert script_mod.check_filesystem(linked_profile) == []


def test_linked_profile_failed_rewrite_preserves_route(
    script_mod, linked_profile: Path, capsys
) -> None:
    original = b'{"version":1,"version":2,"tools":{"profile":"minimal"}}'
    linked_profile.write_bytes(original)
    stale = linked_profile.parent / "mcporter" / "claw-eval-old.json"
    stale.parent.mkdir()
    stale.write_bytes(b"{}")
    with pytest.raises(SystemExit) as result:
        script_mod.main(["-c", str(linked_profile), "--fix"])

    assert result.value.code == 2
    output = capsys.readouterr().out
    assert "repeated key" in output and "Cleanup incomplete" in output
    assert "config symlink is broken" not in output
    assert not stale.exists()
    assert linked_profile.read_bytes() == original


def test_linked_profile_inspection_error_keeps_files(
    script_mod, linked_profile: Path, capsys
) -> None:
    stale = linked_profile.parent / "workspace-claweval-old"
    stale.mkdir()
    for flags, status in (([], 1), (["--fix"], 2)):
        with (
            patch.object(Path, "readlink", side_effect=PermissionError("link denied")),
            pytest.raises(SystemExit) as result,
        ):
            script_mod.main(["-c", str(linked_profile), *flags])

        assert result.value.code == status
        output = capsys.readouterr().out
        assert "cannot inspect config paths" in output
        assert "link denied" in output
        assert stale.is_dir()
        assert linked_profile.read_bytes() == b"{}\n"
