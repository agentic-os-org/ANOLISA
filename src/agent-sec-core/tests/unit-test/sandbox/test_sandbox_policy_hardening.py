"""Exercise the classifier-to-sandbox boundary without executing commands."""

import json
import shlex
from typing import Any

import pytest

# isort: split
from agent_sec_cli.sandbox.sandbox_policy import (
    SandboxPolicyBuilder,
    generate_sandbox_policy,
    main,
)

CWD = "/home/user/my project"


def policy(
    decision: Any = "default",
    permissions: Any = None,
    command: Any = "git status",
    cwd: Any = CWD,
) -> dict[str, Any]:
    return SandboxPolicyBuilder.build(
        {
            "decision": decision,
            "command": command,
            "reason": "fixture",
            "additional_permissions": permissions,
        },
        cwd,
    )


def option(result: dict[str, Any], name: str) -> Any:
    argv = result["sandbox_argv"]
    return json.loads(argv[argv.index(f"--{name}-sandbox-policy") + 1])


@pytest.mark.parametrize(
    "decision",
    [
        "deny",
        "blocked",
        "error",
        "",
        "SAFE",
        "DESTRUCTIVE",
        " safe",
        "default ",
        None,
        False,
        0,
        [],
        {},
    ],
)
def test_unknown_decisions_never_grant_workspace_write(decision: Any) -> None:
    with pytest.raises(ValueError):
        policy(decision)


def test_missing_decision_is_invalid() -> None:
    with pytest.raises(ValueError):
        SandboxPolicyBuilder.build({"command": "id", "reason": "fixture"}, CWD)


@pytest.mark.parametrize(
    ("decision", "mode", "count"),
    [
        ("safe", "read-only", 1),
        ("default", "workspace-write", 3),
        ("dangerous", "workspace-write", 3),
    ],
)
def test_base_policy_and_preview(decision: str, mode: str, count: int) -> None:
    result = policy(decision)
    assert result["decision"] == "sandbox"
    assert result["sandbox_mode"] == mode
    assert option(result, "network") == "restricted"
    assert len(option(result, "file-system")["entries"]) == count
    assert result["sandbox_argv"][-3:] == ["--", "git", "status"]
    assert result["sandbox_command"].endswith(" -- git status")
    assert shlex.split(result["sandbox_command"])[2] == CWD


def test_grants_only_apply_to_default_decisions() -> None:
    grants = {
        "network": {"enabled": True},
        "file_system": {"write": ["/data/out"], "read": ["/", "/data/in file"]},
    }
    assert policy("destructive", grants) == {
        "decision": "deny",
        "classification": "destructive",
        "reason": "fixture",
    }
    for decision in ("safe", "dangerous"):
        assert policy(decision, grants) == policy(decision)
    result = policy(permissions=grants)
    assert option(result, "network") == "enabled"
    assert option(result, "file-system")["entries"][3:] == [
        {"path": {"type": "path", "path": "/data/out"}, "access": "write"},
        {"path": {"type": "path", "path": "/"}, "access": "read"},
        {"path": {"type": "path", "path": "/data/in file"}, "access": "read"},
    ]
    assert "/data/out" in result["sandbox_summary"]


@pytest.mark.parametrize(
    "permissions",
    [
        None,
        {},
        {"file_system": None},
        {"file_system": {"read": None, "write": None}},
        {"network": None},
        {"network": {"enabled": None}},
        {"network": {"enabled": False}},
    ],
)
def test_missing_grants_do_not_change_the_policy(permissions: Any) -> None:
    assert policy(permissions=permissions) == policy()


@pytest.mark.parametrize("section", ["file_system", "network", None])
@pytest.mark.parametrize("bad", [False, 0, [], "yes", ["path"]])
def test_permission_objects_are_required(section: str | None, bad: Any) -> None:
    with pytest.raises(ValueError):
        policy(permissions={section: bad} if section else bad)


@pytest.mark.parametrize("kind", ["read", "write"])
@pytest.mark.parametrize(
    "bad", ["/etc/passwd", b"/var", ("/etc",), {"/var"}, {}, 1, ""]
)
def test_paths_are_lists_only(kind: str, bad: Any) -> None:
    with pytest.raises(ValueError):
        policy(permissions={"file_system": {kind: bad}})


@pytest.mark.parametrize("kind", ["read", "write"])
@pytest.mark.parametrize(
    "path",
    [
        None,
        3,
        False,
        "",
        "   ",
        "relative",
        "/a/../b",
        "/a/..",
        "/a/./b",
        "/a//b",
        "//",
        "/a\x00b",
        "/a\nb",
        "/a\rb",
        "/a\tb",
    ],
)
def test_all_paths_must_be_canonical(kind: str, path: Any) -> None:
    with pytest.raises(ValueError):
        policy(permissions={"file_system": {kind: ["/data", path]}})


@pytest.mark.parametrize("path", ["/", "///", "/.", "/safe/.."])
def test_root_write_is_forbidden(path: str) -> None:
    with pytest.raises(ValueError):
        policy(permissions={"file_system": {"write": [path]}})


@pytest.mark.parametrize(
    "enabled", ["false", "0", "no", "disabled", "true", 0, 1, 0.0, [], {}]
)
def test_network_requires_an_actual_boolean(enabled: Any) -> None:
    with pytest.raises(ValueError):
        policy(permissions={"network": {"enabled": enabled}})


@pytest.mark.parametrize(
    "command", [None, 1, False, [], b"id", "", "   ", "\t\n", "id\x00tail", "''"]
)
def test_command_is_validated_at_both_entry_points(command: Any) -> None:
    with pytest.raises(ValueError):
        policy(command=command)
    with pytest.raises(ValueError):
        generate_sandbox_policy(command, CWD)


@pytest.mark.parametrize(
    "cwd", [None, 1, "", "  ", "dir", "/dir/..", "/a/../b", "/a\x00b", "/a\rb", "/a\nb"]
)
def test_invalid_working_directory(cwd: Any) -> None:
    with pytest.raises(ValueError):
        policy(cwd=cwd)


@pytest.mark.parametrize("separator", ["\n", "\r", "\r\n"])
def test_preview_is_one_line_even_inside_quotes(separator: str) -> None:
    command = f"echo 'first{separator}second'"
    result = policy(command=command)
    assert result["sandbox_argv"][-2:] == ["echo", f"first{separator}second"]
    preview = result["sandbox_command"]
    assert len(preview.splitlines()) == 1
    assert "first" in preview and "second" in preview
    assert separator.replace("\n", r"\n").replace("\r", r"\r") in preview


@pytest.mark.parametrize(
    "argument", ["a;b", "$(id)", "a|b", "a&&b", ">out", "a'b", "\x60id\x60"]
)
def test_preview_quotes_metacharacters(argument: str) -> None:
    result = policy(command=shlex.join(["echo", argument]))
    assert result["sandbox_argv"][-2:] == ["echo", argument]
    assert result["sandbox_command"].endswith(" -- " + shlex.join(["echo", argument]))
    if "'" not in argument:
        unquoted = policy(command=f"echo {argument}")
        assert unquoted["sandbox_command"] == result["sandbox_command"]


def test_classifier_generated_grants_still_work() -> None:
    result = generate_sandbox_policy("docker run image", CWD)
    assert option(result, "network") == "enabled"
    assert (
        option(result, "file-system")["entries"][-1]["path"]["path"]
        == "/var/lib/docker"
    )


def test_preview_follows_the_classifiers_unmatched_quote_fallback() -> None:
    result = generate_sandbox_policy("echo 'open", CWD)
    assert result["sandbox_argv"][-2:] == ["echo", "'open"]
    assert shlex.split(result["sandbox_command"])[-2:] == ["echo", "'open"]


def test_cli_prints_a_single_line_preview(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    command = "echo one\nsecond ; echo two"
    monkeypatch.setattr("sys.argv", ["sandbox_policy.py", "--cwd", CWD, command])
    main()
    result = json.loads(capsys.readouterr().out)
    preview = result["sandbox_command"]
    assert len(preview.splitlines()) == 1
    assert preview.endswith(" -- echo one second ';' echo two")
