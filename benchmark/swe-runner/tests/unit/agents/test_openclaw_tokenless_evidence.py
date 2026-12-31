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

"""Tests for OpenClaw tokenless evidence collection."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from swe_runner.agents.openclaw.tokenless_evidence import _is_rtk_command, write_tokenless_evidence


def _make_active_profile(tmp_path: Path, commands: list[str]) -> dict[str, str]:
    profile_dir = tmp_path / "profile"
    workspace_root = tmp_path / "workspace"
    config_path = profile_dir / "openclaw.json"
    sessions_dir = profile_dir / "agents" / "case-1" / "sessions"
    extension_dir = profile_dir / "extensions" / "tokenless"
    tokenless_bin = workspace_root / ".runner" / "tokenless" / "bin" / "tokenless"

    sessions_dir.mkdir(parents=True)
    extension_dir.mkdir(parents=True)
    tokenless_bin.parent.mkdir(parents=True)

    config_path.write_text(
        json.dumps({"plugins": {"entries": {"tokenless": {"enabled": True}}}}),
        encoding="utf-8",
    )
    (extension_dir / "openclaw.plugin.json").write_text(json.dumps({"id": "tokenless"}), encoding="utf-8")
    tokenless_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    session_events = [
        {"message": {"role": "assistant", "content": [{"type": "toolCall", "name": "exec", "arguments": {"command": cmd}}]}}
        for cmd in commands
    ]
    (sessions_dir / "session-1.jsonl").write_text(
        "\n".join(json.dumps(event) for event in session_events) + "\n",
        encoding="utf-8",
    )
    (sessions_dir / "session-1.trajectory.jsonl").write_text(
        json.dumps(
            {
                "type": "trace.metadata",
                "data": {
                    "plugins": {
                        "importedRuntimePluginIds": ["tokenless"],
                        "entries": [
                            {
                                "id": "tokenless",
                                "status": "loaded",
                                "activated": True,
                                "explicitlyEnabled": True,
                            }
                        ],
                    }
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return {
        "agent_id": "case-1",
        "session_id": "session-1",
        "openclaw_profile_dir": str(profile_dir),
        "openclaw_config_path": str(config_path),
        "openclaw_workspace_root": str(workspace_root),
    }


def test_write_tokenless_evidence_records_weak_evidence_when_files_are_missing(tmp_path: Path) -> None:
    metadata = {
        "agent_id": "case-1",
        "session_id": "session-1",
        "openclaw_profile_dir": str(tmp_path / "missing-profile"),
        "openclaw_config_path": str(tmp_path / "missing-config.json"),
        "openclaw_workspace_root": str(tmp_path / "missing-workspace"),
    }

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run",
        instance_id="django/django#13448",
        metadata=metadata,
        raw_output="ordinary OpenClaw output",
    )

    assert updates["openclaw_tokenless_evidence_strong"] == "false"
    assert updates["openclaw_tokenless_plugin_loaded"] == "false"
    assert updates["openclaw_tokenless_hook_seen"] == "false"
    assert updates["openclaw_tokenless_exec_tool_calls"] == "0"

    evidence_path = Path(updates["openclaw_tokenless_evidence_path"])
    assert evidence_path.name == "django-django-13448.json"
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["strong"] is False
    assert evidence["reasons"] == {
        "config_enabled": False,
        "sandbox_binaries_present": False,
        "profile_extension_present": False,
        "plugin_loaded": False,
        "hook_seen": False,
        "exec_tool_calls": 0,
    }


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ('GIT_DIR="my repo/.git" rtk git status', "true"),
        ('TITLE="Install rtk locally" make docs', "false"),
    ],
)
def test_tokenless_hook_detection_respects_quoted_assignments(tmp_path: Path, command: str, expected: str) -> None:
    sessions = tmp_path / "agents" / "case-1" / "sessions"
    sessions.mkdir(parents=True)
    call = {"type": "toolCall", "name": "exec", "arguments": {"command": command}}
    event = {"message": {"role": "assistant", "content": [call]}}
    (sessions / "session-1.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run",
        instance_id="case-1",
        metadata={"agent_id": "case-1", "session_id": "session-1", "openclaw_profile_dir": str(tmp_path)},
        raw_output="",
    )

    assert updates["openclaw_tokenless_exec_tool_calls"] == "1"
    assert updates["openclaw_tokenless_hook_seen"] == expected


@pytest.mark.parametrize(
    "hook_line",
    [
        "[tokenless:rtk] rewrote exec",
        "[tokenless:post-tool] optimized exec",
        "tokenless: compression did not reduce size, outputting original",
    ],
)
def test_write_tokenless_evidence_reads_the_current_plugin_markers(tmp_path: Path, hook_line: str) -> None:
    # The markers the plugin prints with verbose on, in its current wording, and
    # the binary's report of a PostTool call that saved nothing.
    raw_output = "\n".join(
        [
            "[tokenless] OpenClaw plugin registered — active features: pre-tool, post-tool",
            hook_line,
        ]
    )

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run",
        instance_id="case-1",
        metadata={"agent_id": "case-1", "session_id": "session-1"},
        raw_output=raw_output,
    )

    assert updates["openclaw_tokenless_plugin_loaded"] == "true"
    assert updates["openclaw_tokenless_hook_seen"] == "true"


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        # Direct embedded `tokenless rtk` invocations.
        ("tokenless rtk git status", True),
        ("/workspace/.runner/tokenless/bin/tokenless rtk pytest -q", True),
        ("'/opt/tokenless bin/tokenless' rtk git diff", True),
        ("tokenless rtk -- git status", True),
        ("NO_COLOR=1 /usr/local/bin/tokenless rtk git log", True),
        ("'C:\\Program Files\\tokenless\\tokenless.exe' rtk git status", True),
        ("rtk.exe git status", True),
        # Anchored `env ... tokenless rtk` rewrites emitted by tokenless PreTool.
        (
            "env TOKENLESS_AGENT_ID=openclaw TOKENLESS_SESSION_ID=sess-1 "
            "TOKENLESS_TOOL_USE_ID=call-1 TOKENLESS_DATA_DIR=/tmp/tokenless "
            "/workspace/.runner/tokenless/bin/tokenless rtk git status",
            True,
        ),
        (
            "env TOKENLESS_AGENT_ID=openclaw TOKENLESS_RTK_RUN_ID=0123456789abcdef0123456789abcdef "
            "TOKENLESS_RTK_ORDINAL=0 '/opt/tokenless bin/tokenless' rtk -- pytest -q",
            True,
        ),
        ("RUST_BACKTRACE=1 env TOKENLESS_AGENT_ID=openclaw /usr/bin/tokenless rtk cargo test", True),
        ("/usr/bin/env -i PATH=/workspace/.runner/tokenless/bin tokenless rtk ls", True),
        ("env -u PAGER --chdir=/testbed -- /usr/bin/tokenless rtk git diff", True),
        ("env -uFOO - TOKENLESS_AGENT_ID=openclaw tokenless rtk git status", True),
        ("env -- TOKENLESS_AGENT_ID=openclaw /usr/bin/tokenless rtk git status", True),
        ("env FOO=1 env BAR=2 tokenless rtk git status", True),
        ("env NO_COLOR=1 rtk git status", True),
        # Compound shell commands and pipelines.
        (
            "cd /testbed && env TOKENLESS_AGENT_ID=openclaw "
            "/workspace/.runner/tokenless/bin/tokenless rtk git diff",
            True,
        ),
        ("cd /testbed; /workspace/.runner/tokenless/bin/tokenless rtk pytest -q", True),
        ("test -f foo || tokenless rtk git status", True),
        ("cd /testbed\nenv TOKENLESS_AGENT_ID=openclaw /usr/bin/tokenless rtk git status", True),
        ("echo hello 2>&1 && tokenless rtk git diff", True),
        ("echo foo |& tokenless rtk grep pattern", True),
        ("(cd /testbed && tokenless rtk git status)", True),
        ("echo $(env TOKENLESS_AGENT_ID=openclaw /usr/bin/tokenless rtk git status)", True),
        ("{ tokenless rtk git status; }", True),
        ("! tokenless rtk git diff --quiet", True),
        ("if true; then tokenless rtk git status; fi", True),
        ('echo "foo\\\\" && tokenless rtk git status', True),
        ("echo foo#bar && /usr/bin/tokenless rtk git status", True),
        ("cd /testbed && # comment\n/usr/bin/tokenless rtk git status", True),
        ("env TOKENLESS_AGENT_ID=openclaw \\\n  /workspace/.runner/tokenless/bin/tokenless rtk git status", True),
        ('FOO="(unclosed" tokenless rtk git status', True),
        ('FOO=("a)" rtk) tokenless rtk git status', True),
        ("FOO=(a b) tokenless rtk git status", True),
        ("FOO=($(tokenless rtk git status)) echo hi", True),
        ('FOO=("$(tokenless rtk git status)") echo hi', True),
        ('TOKENLESS_AGENT_ID=openclaw /usr/bin/tokenless rtk "unterminated', True),
        # Double-quoted and backtick command substitutions, plus nested quotes/parens.
        ('echo "$(tokenless rtk git status)"', True),
        ('echo "$(cd /testbed && tokenless rtk git status)"', True),
        (
            'echo "$(env TOKENLESS_AGENT_ID=openclaw /workspace/.runner/tokenless/bin/tokenless rtk git diff)"',
            True,
        ),
        ('echo "$(echo "a)" && tokenless rtk git status)"', True),
        ('echo "$(echo "$(tokenless rtk git status)")"', True),
        ('echo "\\\\$(tokenless rtk git status)"', True),
        ('echo "$( (tokenless rtk git status) )"', True),
        ("echo $(( $(tokenless rtk git status) + 1 ))", True),
        ("echo `tokenless rtk git status`", True),
        ('echo "`tokenless rtk git status`"', True),
        ('echo "`echo \\"hi\\" && tokenless rtk git status`"', True),
        ('echo "`echo \\`tokenless rtk git status\\``"', True),
        ("diff <(tokenless rtk git diff) /dev/null", True),
        # Heredoc boundary, unquoted heredoc expansion, multi-heredoc, and here-string cases.
        ("cat <<'EOF'\nhello\nEOF\ntokenless rtk git status", True),
        ("cat <<-'EOF'\n\thello\n\tEOF\ntokenless rtk git status", True),
        ("cat <<'EOF' && tokenless rtk git status\nignored\nEOF", True),
        ("cat <<'A' <<'B'\nfirst\nA\nsecond\nB\ntokenless rtk git status", True),
        ("cat <<'A' <<B\ntokenless rtk git status\nA\n$(tokenless rtk git diff)\nB", True),
        ("cat <<EOF\n$(tokenless rtk git status)\nEOF", True),
        ("cat <<EOF\n'$(tokenless rtk git status)'\nEOF", True),
        ("cat <<EOF\n\\\\$(tokenless rtk git status)\nEOF", True),
        ("cat <<EOF\n`tokenless rtk git status`\nEOF", True),
        ("cat <<-EOF\n\t$(tokenless rtk git status)\n\tEOF", True),
        ("cat <<''\ntokenless rtk git status\n\ntokenless rtk git diff", True),
        ('cat <<< "hello"\ntokenless rtk git status', True),
        ('cat <<< "$(tokenless rtk git status)"', True),
        ("echo $((1 << 2))\ntokenless rtk git status", True),
        ("(( 1 << 2 ))\ntokenless rtk git status", True),
        ("if (( flags << 1 )); then\ntokenless rtk git status\nfi", True),
        ("for (( i = 1; i < (1 << 4); i++ )); do echo $i; done\ntokenless rtk git status", True),
        ("for (( i = 1; i < 4; i++ )) do tokenless rtk git status; done", True),
        ("for (( i = 1; i < (1 << 4); i++ )) do tokenless rtk git status; done", True),
        ("(( $(tokenless rtk git status) ))", True),
        ("((a=1); (tokenless rtk git status))", True),
        # Compound commands: while/until/time prefixes, time options, case patterns, function bodies.
        ("while tokenless rtk git status; do sleep 1; done", True),
        ("while ! tokenless rtk git status; do sleep 1; done", True),
        ("until tokenless rtk git status; do sleep 1; done", True),
        ("until ! tokenless rtk git status; do sleep 1; done", True),
        ("while tokenless rtk git status\ndo\nsleep 1\ndone", True),
        ("while time -p tokenless rtk git status; do :; done", True),
        ("time tokenless rtk git status", True),
        ("time -p tokenless rtk git status", True),
        ("time -- tokenless rtk git status", True),
        ("time -p -- tokenless rtk git status", True),
        ("time { tokenless rtk git status; }", True),
        ("case $mode in fast) tokenless rtk git status;; esac", True),
        ("case $mode in a|b) tokenless rtk git status;; esac", True),
        ("check() { tokenless rtk git status; }", True),
        ("check () { tokenless rtk git status; }", True),
        ("function tokenless_rtk { tokenless rtk git status; }", True),
        # Non-RTK invocations and false-positive traps.
        ("while read -r rtk; do echo \"$rtk\"; done", False),
        ("while [ -f tokenless ]; do break; done", False),
        ("until [ -f rtk ]; do sleep 1; done", False),
        ("time echo tokenless rtk git status", False),
        ("time -p echo rtk", False),
        ("time -v tokenless rtk git status", False),
        ("time -p -p tokenless rtk git status", False),
        ("time -- -p tokenless rtk git status", False),
        ("case rtk in a) echo hi;; esac", False),
        ("case $mode in tokenless) echo rtk;; esac", False),
        ("check() { echo tokenless rtk git status; }", False),
        ("function show { echo tokenless rtk git status; }", False),
        ('echo "while tokenless rtk git status; do :; done"', False),
        ("cat <<'EOF'\nwhile tokenless rtk git status; do :; done\nEOF", False),
        ("tokenless", False),
        ("tokenless --version", False),
        ("tokenless stats", False),
        ("tokenless compress", False),
        ("tokenless --help rtk", False),
        ("/usr/bin/tokenless-helper rtk git status", False),
        ("/usr/bin/tokenless/ rtk git status", False),
        ("env", False),
        ("env -i", False),
        ("env TOKENLESS_AGENT_ID=openclaw", False),
        ("env -u rtk ls", False),
        ("env -u tokenless ls", False),
        ("env -iu tokenless ls", False),
        ("env -urtk ls", False),
        ("env --unset rtk ls", False),
        ("env --unset tokenless ls", False),
        ("env --unset=rtk ls", False),
        ("env -C /tmp/rtk ls", False),
        ('env -S "tokenless rtk git status" echo hi', False),
        ("env -- -u rtk", False),
        ("env -u", False),
        ("echo tokenless rtk git status", False),
        ('echo "foo && tokenless rtk git status"', False),
        ("echo 'foo; rtk git status'", False),
        ('echo "&&" tokenless rtk git status', False),
        ('echo "line1\ntokenless rtk git status"', False),
        ('echo "foo\\" && tokenless rtk git status"', False),
        ("echo foo \\\ntokenless rtk git status", False),
        ("echo foo &>/dev/null; echo rtk", False),
        ("echo hello 2>&1 rtk", False),
        ("git status | grep rtk", False),
        ('git status | grep "tokenless rtk"', False),
        ("echo foo && # /usr/bin/tokenless rtk git status", False),
        ("FOO=(tokenless rtk)", False),
        ('FOO=("a)" rtk) echo hi', False),
        ('TITLE="Run tokenless rtk locally" make docs', False),
        ("TOKENLESS_BIN=/workspace/.runner/tokenless/bin/tokenless echo rtk", False),
        ('echo "unterminated && tokenless rtk git status', False),
        ('echo "\\$(tokenless rtk git status)"', False),
        ('echo "\\\\\\$(tokenless rtk git status)"', False),
        ("echo '$(tokenless rtk git status)'", False),
        ("echo \"$(echo 'tokenless rtk git status')\"", False),
        ('echo "$(echo "a)" && echo hi)"', False),
        ('echo "$(tokenless rtk git status', False),
        ('echo "\\`tokenless rtk git status\\`"', False),
        ("echo '`tokenless rtk git status`'", False),
        ('echo "`echo \\"tokenless rtk git status\\"`"', False),
        ("echo $(echo hi) rtk", False),
        ("echo $((rtk + 1))", False),
        ("echo $((tokenless rtk git status))", False),
        ("echo $'foo\\' && tokenless rtk git status'", False),
        # Literal heredoc bodies (quoted delimiters and plain lines in unquoted heredocs).
        ("cat <<'EOF'\ntokenless rtk git status\nEOF", False),
        ("cat <<'EOF'\r\ntokenless rtk git status\r\nEOF", False),
        ('cat <<"EOF"\ntokenless rtk git status\nEOF', False),
        ("cat <<\\EOF\ntokenless rtk git status\nEOF", False),
        ("cat <<-'EOF'\n\ttokenless rtk git status\n\tEOF", False),
        ('cat <<-"EOF"\n\ttokenless rtk git status\n\tEOF', False),
        ("cat <<-\\EOF\n\ttokenless rtk git status\n\tEOF", False),
        ("cat <<E'O'F\ntokenless rtk git status\nEOF", False),
        ("cat << 'EOF'\ntokenless rtk git status\nEOF", False),
        ("cat <<'EOF'\n$(tokenless rtk git status)\nEOF", False),
        ("cat <<'EOF'\n`tokenless rtk git status`\nEOF", False),
        ("cat <<'EOF' # comment\ntokenless rtk git status\nEOF", False),
        ("cat <<'EOF'\nhello\n\tEOF\ntokenless rtk git status", False),
        ("cat <<-'EOF'\n\thello\n  EOF\ntokenless rtk git status", False),
        ("cat <<'EOF'\ntokenless rtk git status", False),
        ("cat <<'A' <<'B'\ntokenless rtk git status\nA\ntokenless rtk git diff\nB", False),
        ("cat <<EOF\ntokenless rtk git status\nEOF", False),
        ('cat <<EOF\n$(echo "tokenless rtk git status")\nEOF', False),
        ("cat <<-EOF\n\ttokenless rtk git status\n\tEOF", False),
        ("cat <<EOF\n\\$(tokenless rtk git status)\nEOF", False),
        ("cat <<EOF\n\\`tokenless rtk git status\\`\nEOF", False),
        ("echo \"$(cat <<'EOF'\ntokenless rtk git status\nEOF\n)\"", False),
        ("(cat <<'EOF')\ntokenless rtk git status\nEOF", False),
        ("cat <<EOF\n$(cat <<'INNER'\ntokenless rtk git status\nINNER\n)\nEOF", False),
        ('cat <<< "tokenless rtk git status"', False),
        ("   \n\t  ", False),
    ],
)
def test_is_rtk_command_recognizes_embedded_tokenless_rtk_and_rejects_false_positives(
    command: str, expected: bool
) -> None:
    assert _is_rtk_command(command) is expected


def test_write_tokenless_evidence_marks_strong_for_anchored_tokenless_rtk_session_without_stdout_markers(
    tmp_path: Path,
) -> None:
    commands = [
        (
            "cd /testbed && env TOKENLESS_AGENT_ID=openclaw TOKENLESS_SESSION_ID=session-1 "
            "TOKENLESS_TOOL_USE_ID=call-1 TOKENLESS_DATA_DIR=/tmp/tokenless "
            "/workspace/.runner/tokenless/bin/tokenless rtk git diff"
        ),
        "env TOKENLESS_AGENT_ID=openclaw '/opt/tokenless bin/tokenless' rtk -- pytest -q",
        "tokenless --version",
        'echo "cd /testbed && tokenless rtk git status"',
    ]
    metadata = _make_active_profile(tmp_path, commands)

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run",
        instance_id="case-1",
        metadata=metadata,
        raw_output="",
    )

    assert updates["openclaw_tokenless_plugin_loaded"] == "true"
    assert updates["openclaw_tokenless_hook_seen"] == "true"
    assert updates["openclaw_tokenless_evidence_strong"] == "true"
    assert updates["openclaw_tokenless_exec_tool_calls"] == "4"

    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["strong"] is True
    assert evidence["reasons"]["hook_seen"] is True
    assert evidence["session"]["rtk_command_count"] == 2
    assert evidence["session"]["exec_tool_call_count"] == 4


def test_write_tokenless_evidence_stays_weak_when_only_non_rtk_tokenless_commands_run(
    tmp_path: Path,
) -> None:
    commands = [
        "tokenless --version",
        "env -u tokenless git status",
        "git status | grep 'tokenless rtk'",
        "cd /testbed && # tokenless rtk git diff",
    ]
    metadata = _make_active_profile(tmp_path, commands)

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run",
        instance_id="case-1",
        metadata=metadata,
        raw_output="",
    )

    assert updates["openclaw_tokenless_plugin_loaded"] == "true"
    assert updates["openclaw_tokenless_hook_seen"] == "false"
    assert updates["openclaw_tokenless_evidence_strong"] == "false"
    assert updates["openclaw_tokenless_exec_tool_calls"] == "4"

    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["strong"] is False
    assert evidence["reasons"]["hook_seen"] is False
    assert evidence["session"]["rtk_command_count"] == 0


def test_write_tokenless_evidence_stays_weak_for_literal_heredoc_bodies(tmp_path: Path) -> None:
    commands = [
        "cat <<'EOF'\ntokenless rtk git status\nEOF",
        (
            "cat <<-'EOF'\n"
            "\tenv TOKENLESS_AGENT_ID=openclaw /workspace/.runner/tokenless/bin/tokenless rtk git diff\n"
            "\tEOF"
        ),
        "cat <<EOF\ntokenless rtk git status\nEOF",
        "cat <<'A' <<'B'\ntokenless rtk git status\nA\n$(tokenless rtk git diff)\nB",
    ]
    metadata = _make_active_profile(tmp_path, commands)

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run",
        instance_id="case-1",
        metadata=metadata,
        raw_output="",
    )

    assert updates["openclaw_tokenless_plugin_loaded"] == "true"
    assert updates["openclaw_tokenless_hook_seen"] == "false"
    assert updates["openclaw_tokenless_evidence_strong"] == "false"
    assert updates["openclaw_tokenless_exec_tool_calls"] == "4"

    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["strong"] is False
    assert evidence["reasons"]["hook_seen"] is False
    assert evidence["session"]["rtk_command_count"] == 0


def test_write_tokenless_evidence_marks_strong_for_double_quoted_command_substitution(tmp_path: Path) -> None:
    commands = [
        'echo "$(env TOKENLESS_AGENT_ID=openclaw /workspace/.runner/tokenless/bin/tokenless rtk git status)"',
        'echo "\\$(tokenless rtk git status)"',
    ]
    metadata = _make_active_profile(tmp_path, commands)

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run",
        instance_id="case-1",
        metadata=metadata,
        raw_output="",
    )

    assert updates["openclaw_tokenless_plugin_loaded"] == "true"
    assert updates["openclaw_tokenless_hook_seen"] == "true"
    assert updates["openclaw_tokenless_evidence_strong"] == "true"
    assert updates["openclaw_tokenless_exec_tool_calls"] == "2"

    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["strong"] is True
    assert evidence["reasons"]["hook_seen"] is True
    assert evidence["session"]["rtk_command_count"] == 1


def test_is_rtk_command_bounds_deeply_nested_command_substitutions() -> None:
    deeply_nested = "$(" * 200 + "tokenless rtk git status" + ")" * 200
    assert _is_rtk_command(deeply_nested) is False
