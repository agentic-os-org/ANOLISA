"""_auto_skill_from_solve must recognize every legal heredoc form.

Only ``cmd <<'MARK' > file`` was recognized before. The append form
(``>>``) captured the target file as literally ``>``; the redirect-before
form and the bare/tee form were not recognized at all, so every heredoc
BODY line leaked into the Approach steps as a standalone command —
teaching the benchmark agent broken commands. The operator is only a
heredoc when it sits outside quotes, and only known writers (tee) infer a
file target: an interpreter reading stdin (``python3 -``) is a run step,
not a write.
"""

import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import patch


def _load_agent():
    source = Path(__file__).parents[1] / "external_agent" / "openclaw_external_agent.py"
    modules = {}
    for name in (
        "harbor",
        "harbor.agents",
        "harbor.agents.base",
        "harbor.environments",
        "harbor.environments.base",
        "harbor.models",
        "harbor.models.agent",
        "harbor.models.agent.context",
    ):
        modules[name] = types.ModuleType(name)
    modules["harbor.agents.base"].BaseAgent = object
    modules["harbor.environments.base"].BaseEnvironment = object
    modules["harbor.models.agent.context"].AgentContext = object
    spec = importlib.util.spec_from_file_location(
        "terminal_runner_openclaw_agent_heredoc", source
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    return module.OpenClawExternalAgent


def _skill(solve: str, tmp_path: Path) -> str:
    solve_path = tmp_path / "solve.sh"
    solve_path.write_text(solve, encoding="utf-8")
    return _load_agent()._auto_skill_from_solve(str(solve_path))


class TestHeredocForms:
    def test_append_redirect_keeps_operator_and_target(self, tmp_path: Path) -> None:
        skill = _skill(
            "#!/bin/bash\n"
            "cat <<'EOF' >> /var/log/app.log\n"
            "line1\n"
            "line2\n"
            "EOF\n"
            "systemctl restart app\n",
            tmp_path,
        )
        assert "Provide heredoc input to `cat >> /var/log/app.log`:" in skill
        assert "Write /var/log/app.log" not in skill
        assert "Write >" not in skill

    def test_append_body_not_leaked_as_commands(self, tmp_path):
        skill = _skill(
            "#!/bin/bash\n"
            "cat <<'EOF' >> /var/log/app.log\n"
            "line1\n"
            "line2\n"
            "EOF\n",
            tmp_path,
        )
        assert "`line1`" not in skill and "`line2`" not in skill

    def test_redirect_before_heredoc(self, tmp_path):
        skill = _skill(
            "#!/bin/bash\n"
            "sudo tee /etc/yum.repos.d/alinux.repo <<'EOF'\n"
            "[alinux]\n"
            "baseurl=https://example.com/repo\n"
            "EOF\n"
            "dnf makecache\n",
            tmp_path,
        )
        assert "etc/yum.repos.d/alinux.repo" in skill.replace("\\", "/")
        assert "`[alinux]`" not in skill
        assert "`baseurl=" not in skill
        assert "`EOF`" not in skill

    def test_plain_redirect_form_still_works(self, tmp_path):
        skill = _skill(
            "#!/bin/bash\n"
            "cat <<'EOF' > /tmp/out.txt\n"
            "payload\n"
            "EOF\n",
            tmp_path,
        )
        assert "Write /tmp/out.txt" in skill
        assert "`payload`" not in skill

    def test_bare_heredoc_body_not_leaked(self, tmp_path):
        skill = _skill(
            "#!/bin/bash\n"
            "python3 - <<'PYEOF'\n"
            "import sys\n"
            "sys.exit(0)\n"
            "PYEOF\n"
            "echo done\n",
            tmp_path,
        )
        assert "`import sys`" not in skill
        assert "`sys.exit(0)`" not in skill
        assert "echo done" in skill

    def test_quoted_operator_is_data_not_heredoc(self, tmp_path):
        """echo "<<'EOF'" quotes the operator: it is data, not a heredoc.

        Matching it would swallow the following commands as body and
        mislabel the step as a write.
        """
        skill = _skill(
            "#!/bin/bash\n"
            "echo \"<<'EOF'\"\n"
            "echo next\n"
            "echo last\n",
            tmp_path,
        )
        assert "with heredoc" not in skill
        assert "`echo next`" in skill
        assert "`echo last`" in skill

    def test_bare_heredoc_interpreter_not_a_write(self, tmp_path):
        """python3 - reads the heredoc on stdin: no file target, and the
        receiving command must survive in the step instead of a bogus
        "Write -" label.
        """
        skill = _skill(
            "#!/bin/bash\n"
            "python3 - <<'PYEOF'\n"
            "print('hi')\n"
            "PYEOF\n"
            "echo done\n",
            tmp_path,
        )
        assert "Write -" not in skill
        assert "python3 -" in skill
        assert "Provide heredoc input to `python3 -`:" in skill
        assert "print('hi')" in skill
        assert "`echo done`" in skill

    def test_bare_heredoc_tee_infers_target_only_for_writes(self, tmp_path):
        """The bare form infers a file target only for known writers —
        sudo tee writes the named file; an interpreter flag word is never
        a target.
        """
        skill = _skill(
            "#!/bin/bash\n"
            "sudo tee /etc/yum.repos.d/alinux2.repo <<'EOF'\n"
            "[alinux]\n"
            "EOF\n"
            "dnf makecache\n",
            tmp_path,
        )
        assert "etc/yum.repos.d/alinux2.repo" in skill.replace("\\", "/")
        assert "`dnf makecache`" in skill


def test_commented_heredoc_does_not_swallow_later_steps(tmp_path):
    skill = _skill("echo ready # formerly cat <<EOF\nprintf next\n", tmp_path)
    assert "heredoc input" not in skill
    assert "`echo ready`" in skill
    assert "`printf next`" in skill


def test_heredoc_redirect_with_comment_keeps_target_and_body(tmp_path):
    skill = _skill("cat <<EOF > /app/file # write file\n# body\nEOF\nprintf done\n", tmp_path)
    assert "Write /app/file with heredoc:" in skill
    assert "# body" in skill
    assert "`printf done`" in skill


def test_escaped_heredoc_operator_does_not_swallow_later_steps(tmp_path):
    skill = _skill("echo \\<<EOF\necho step2\necho step3\n", tmp_path)
    assert "heredoc input" not in skill
    assert "`echo step2`" in skill
    assert "`echo step3`" in skill


def test_arithmetic_shifts_keep_subsequent_solution_steps(tmp_path: Path) -> None:
    for expression in (
        "size=$((1 << bits))",
        "(( size = (base + 1) << bits ))",
        "size=$(((1 << bits) + (2 << extra)))",
    ):
        skill = _skill(f"bits=8\n{expression}\nprintf '%s' \"$size\"\n", tmp_path)
        assert (
            f"1. `bits=8`\n2. `{expression}`\n3. `printf '%s' \"$size\"`"
        ) in skill


def test_shift_before_real_heredoc_keeps_body_and_followup(tmp_path: Path) -> None:
    command = "head -n $((1 << bits))"
    skill = _skill(f"{command} <<'DATA'\none\ntwo\nDATA\nprintf done\n", tmp_path)
    assert (
        f"1. Provide heredoc input to `{command}`:\none\ntwo\n2. `printf done`"
    ) in skill


def test_shell_commands_inside_parentheses_keep_real_heredocs(tmp_path: Path) -> None:
    for command, end in (
        ("printf '((%s' hi && cat", ""),
        ("data=$(cat", ")"),
        ("( cat", ")"),
        ("size=$((1 + $(cat", ")))"),
    ):
        skill = _skill(f"{command} <<DATA\n2\nDATA\n{end}\n", tmp_path)
        assert f"Provide heredoc input to `{command}`:\n2\n" in skill


def test_redirected_heredoc_keeps_the_receiving_command(tmp_path: Path) -> None:
    for header, command in (
        ("sort -u <<'DATA' > names.txt", "sort -u > names.txt"),
        ("sort -u > names.txt <<'DATA'", "sort -u > names.txt"),
        ("cat -n <<'DATA' >> names.txt", "cat -n >> names.txt"),
        ("cat <<'DATA' | sort -u > out", "cat | sort -u > out"),
        ("tee copy <<'DATA' > 'other file'", "tee copy > 'other file'"),
    ):
        skill = _skill(f"{header}\nzoe\nada\nzoe\nDATA\nwc -l names.txt\n", tmp_path)
        assert (
            f"1. Provide heredoc input to `{command}`:\n"
            "zoe\nada\nzoe\n2. `wc -l names.txt`"
        ) in skill, header


def test_plain_cat_redirect_before_heredoc_keeps_write_hint(tmp_path: Path) -> None:
    skill = _skill("cat >names.txt <<'DATA'\nzoe\nDATA\nwc -l names.txt\n", tmp_path)
    assert "1. Write names.txt with heredoc:\nzoe\n2. `wc -l names.txt`" in skill


def test_append_and_tee_options_keep_the_command(tmp_path: Path) -> None:
    for header, command in (
        ("tee -a names.txt <<'DATA'", "tee -a names.txt"),
        ("tee <<'DATA' --append names.txt", "tee --append names.txt"),
        ("sudo tee -i names.txt <<'DATA'", "sudo tee -i names.txt"),
        ("cat >>names.txt <<'DATA'", "cat >>names.txt"),
        ("cat <<'DATA' >> names.txt", "cat >> names.txt"),
    ):
        skill = _skill(f"{header}\nada\nDATA\nwc -l names.txt\n", tmp_path)
        assert (
            f"1. Provide heredoc input to `{command}`:\nada\n2. `wc -l names.txt`"
        ) in skill, header
        assert "Write names.txt" not in skill


def test_plain_tee_keeps_write_hint(tmp_path: Path) -> None:
    skill = _skill("tee names.txt <<'DATA'\nada\nDATA\n", tmp_path)
    assert "1. Write names.txt with heredoc:\nada" in skill


def test_punctuated_delimiters_keep_body_and_following_steps(tmp_path: Path) -> None:
    for marker in ("END.sql", "01_END", "END:DATA", "ENV@2"):
        for token in (marker, f"'{marker}'", f'"{marker}"', "\\" + marker):
            skill = _skill(
                f"cat <<{token} > /app/input\nEND\n# literal\n{marker}\nprintf done\n",
                tmp_path,
            )
            assert "Write /app/input with heredoc:\nEND\n# literal\n" in skill
            assert "2. `printf done`" in skill


def test_operator_adjacent_comments_do_not_consume_steps(tmp_path: Path) -> None:
    for line in ("echo ready;# cat <<EOF", "echo ready &# cat <<EOF", "(echo ready)# <<EOF"):
        skill = _skill(f"{line}\nprintf next\n", tmp_path)
        assert "heredoc input" not in skill
        assert "2. `printf next`" in skill
    for line in ("echo 'a;#b'", r"echo a\;#b", "echo name#part"):
        assert f"`{line}`" in _skill(line + "\n", tmp_path)


def test_multiple_heredocs_keep_each_body_in_the_same_step(tmp_path: Path) -> None:
    cmd = "cat <<'ONE' > first; cat <<-TWO > second"
    skill = _skill(f"{cmd}\nfirst data\nONE\n\t# literal\n\tsecond data\n\tTWO\nprintf done\n", tmp_path)
    assert cmd in skill
    assert "first data" in skill
    assert "# literal\nsecond data" in skill
    assert "2. `printf done`" in skill
    assert "3. " not in skill


def test_repeated_delimiters_and_quoted_operator(tmp_path: Path) -> None:
    cmd = 'cat <<END; echo "<<example"; cat <<END'
    skill = _skill(f"{cmd}\na\nEND\nb\nEND\nprintf next\n", tmp_path)
    assert cmd in skill
    assert "\na\n" in skill and "\nb\n" in skill
    assert "2. `printf next`" in skill


def test_quoted_heredoc_words_keep_literal_contents(tmp_path: Path) -> None:
    for marker in ("END DATA", "C++", "end#1", "finish!"):
        for quote in ("'", '"'):
            token = f"{quote}{marker}{quote}"
            skill = _skill(
                f"cat <<{token} > input\n# literal\npayload\n{marker}\nprintf next\n",
                tmp_path,
            )
            assert "Write input with heredoc:\n# literal\npayload\n" in skill
            assert "2. `printf next`" in skill
