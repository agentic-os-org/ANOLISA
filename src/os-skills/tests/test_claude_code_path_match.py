#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check PATH persistence in a fresh Bash using only temporary startup files."""

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-claude-code"
    / "scripts"
    / "install-claude-code.sh"
)
BASH = shutil.which("bash")
BASE_PATH = "/usr/bin:/bin"


@unittest.skipUnless(BASH, "bash required")
class PathMatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        source = SCRIPT.read_text(encoding="utf-8")
        match = re.search(r"^ensure_path\(\) \{.*?^\}", source, re.M | re.S)
        if match is None:
            raise AssertionError("ensure_path() missing from installer")
        cls.driver = (
            "set -euo pipefail\n"
            'warn() { echo "$*" >&2; }\n'
            "info() { :; }\n"
            f"{match.group()}\n"
            'ensure_path "$1"\n'
            'printf %s "$PATH"'
        )

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.rc = self.home / ".bashrc"
        self.target = str(self.home / ".local/bin")

    def bash(self, code: str, *args: str) -> str:
        result = subprocess.run(
            [BASH, "--noprofile", "--norc", "-c", code, "test", *args],
            cwd=self.home,
            env={"HOME": str(self.home), "PATH": BASE_PATH, "LC_ALL": "C"},
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        return result.stdout

    def target_count(self) -> int:
        # Load only the controlled fixture in a separate, non-interactive shell.
        path = self.bash('set -e; source "$HOME/.bashrc"; printf %s "$PATH"')
        return sum(entry.rstrip("/") == self.target for entry in path.split(":"))

    def assert_path(self, initial: str, *, present: bool) -> None:
        self.rc.write_text(initial, encoding="utf-8")
        self.assertEqual(self.target_count(), int(present))
        expected = initial
        if not present:
            if not initial.endswith("\n"):
                expected += "\n"
            expected += f'export PATH="{self.target}:$PATH"\n'

        # Each invocation starts without the installer's temporary PATH change.
        for _ in range(2):
            current = self.bash(self.driver, self.target)
            self.assertEqual(current, f"{self.target}:{BASE_PATH}")
            self.assertEqual(self.rc.read_text(encoding="utf-8"), expected)
        self.assertEqual(self.target_count(), 1)

    def test_quoted_whitespace_belongs_to_the_entry(self) -> None:
        for name in (self.target, "$HOME/.local/bin", "${HOME}/.local/bin"):
            for suffix in (" tools", "\told", " ", "/ tools"):
                with self.subTest(name=name, suffix=suffix):
                    row = f'export PATH="{name}{suffix}:$PATH"\n'
                    self.assert_path(row, present=False)

    def test_lookalikes_in_different_positions(self) -> None:
        for value in (
            f"/opt{self.target}:$PATH",
            "$HOME/.local/bin-old:$PATH",
            "$PATH:$HOME/.local/bin tools:/other",
            "$PATH:${HOME}/.local/bin tools",
            "::$HOME/.local/bin tools::",
            " $HOME/.local/bin:$PATH",
            "$HOME/.local/bin;old:$PATH",
            "$HOME/.local/bin#old:$PATH",
            "$HOME/.local/bin$USER:$PATH",
        ):
            with self.subTest(value=value):
                self.assert_path(f'USER=old\nexport PATH="{value}"\n', present=False)

    def test_exact_first_middle_last_and_empty_entries(self) -> None:
        for value in (
            f"{self.target}:$PATH",
            "$PATH:$HOME/.local/bin:/opt/bin",
            "$PATH:${HOME}/.local/bin/",
            "::$HOME/.local/bin::",
            "/tools#1:$HOME/.local/bin:$PATH",
            "$HOME/.local/bin tools:$HOME/.local/bin:$PATH",
            "$HOME/.local/bin${PATH:+:$PATH}",
            "/other${PATH:+:$PATH}:$HOME/.local/bin",
            "${PATH:+$PATH:}$HOME/.local/bin",
        ):
            with self.subTest(value=value):
                self.assert_path(f'export PATH="{value}"\n', present=True)

    def test_literal_spaces_and_pattern_characters_in_target(self) -> None:
        self.target = str(self.home / "my tools[1]+(dev)/bin")
        for name in (self.target, "$HOME/my tools[1]+(dev)/bin"):
            with self.subTest(name=name):
                self.assert_path(f'PATH="{name}/:$PATH"\n', present=True)
                self.assert_path(f'PATH="{name} old:$PATH"\n', present=False)

    def test_quotes_and_shell_word_boundaries(self) -> None:
        for row in (
            f"export PATH='{self.target} tools:/usr/bin'",
            "export PATH='$HOME/.local/bin:/usr/bin'",
            r'export PATH="\$HOME/.local/bin:$PATH"',
            r"export PATH=\$HOME/.local/bin:$PATH",
            'export PATH="~/.local/bin:$PATH"',
            'export PATH="$HOME/.local/bin"-old:$PATH',
            'PATH+="$HOME/.local/bin:$PATH"',
            'export PATH="/tools PATH=$HOME/.local/bin extra:$PATH"',
            'export PATH="/tools; PATH=$HOME/.local/bin extra:$PATH"',
            'export PATH=/bin; echo PATH="$HOME/.local/bin" >/dev/null',
            'export PATH=/usr/bin # PATH="$HOME/.local/bin"',
            'export OTHER_PATH="$HOME/.local/bin:$PATH"',
        ):
            with self.subTest(row=row):
                self.assert_path(row + "\n", present=False)

    def test_command_boundaries_and_multiple_assignments(self) -> None:
        for row in (
            'if true; then export PATH="$HOME/.local/bin:$PATH"; fi',
            'export X=1 PATH="$HOME/.local/bin:$PATH"',
            'declare -x PATH="$HOME/.local/bin:$PATH"',
        ):
            with self.subTest(row=row):
                self.assert_path(row + "\n", present=True)
        for row in (
            'export OTHER="x; PATH=$HOME/.local/bin:$PATH"',
            'export OTHER="PATH=$HOME/.local/bin:$PATH"',
            'export PATH="$HOME/.local/bin:$PATH" PATH=/usr/bin',
            ': PATH="$HOME/.local/bin:$PATH"',
        ):
            with self.subTest(row=row):
                self.assert_path(row + "\n", present=False)

    def test_existing_shell_spellings(self) -> None:
        for row in (
            f"export PATH='{self.target}:/usr/bin'",
            'PATH+=":$HOME/.local/bin"',
            "export PATH=~/.local/bin:$PATH",
            "export PATH=$HOME/.local/bin OTHER=ok",
            'export PATH="$PATH":$HOME/.local/bin # comment',
            "export PATH=$HOME/.local/bin\\\n:$PATH",
        ):
            with self.subTest(row=row):
                self.assert_path(row + "\n", present=True)

    def test_unterminated_lookalike_gets_a_separate_export(self) -> None:
        self.assert_path('export PATH="$HOME/.local/bin tools:$PATH"', present=False)

    def test_installer_does_not_execute_startup_commands(self) -> None:
        initial = 'exit 42\nexport PATH="$HOME/.local/bin tools:$PATH"\n'
        self.rc.write_text(initial, encoding="utf-8")
        self.bash(self.driver, self.target)
        self.assertEqual(
            self.rc.read_text(encoding="utf-8"),
            initial + f'export PATH="{self.target}:$PATH"\n',
        )

    def test_case_blocks_match_real_path_exports(self) -> None:
        cases = (
            (
                "hermes_case_guard",
                'case ":$PATH:" in\n'
                '    *":$HOME/.local/bin:"*) ;;\n'
                '    *) export PATH="$HOME/.local/bin:$PATH" ;;\n'
                "esac\n",
            ),
            (
                "single_line_case",
                'case ":$PATH:" in *":$HOME/.local/bin:"*) ;; '
                '*) export PATH="$HOME/.local/bin:$PATH" ;; esac\n',
            ),
            (
                "no_space_case_branch",
                'case ":$PATH:" in *":$HOME/.local/bin:"*);;'
                '*)export PATH="$HOME/.local/bin:$PATH";;esac\n',
            ),
            (
                "multi_pattern_case",
                "SHELL=/bin/bash\n"
                'case "$SHELL" in *bash*|*sh*) export PATH="$HOME/.local/bin:$PATH" ;; esac\n',
            ),
            (
                "optional_leading_paren_wildcard",
                'case ":$PATH:" in (*":$HOME/.local/bin:"*) ;; '
                '(*) export PATH="$HOME/.local/bin:$PATH" ;; esac\n',
            ),
            (
                "optional_leading_paren_pattern",
                "SHELL=/bin/bash\n"
                'case "$SHELL" in (*bash*) export PATH="$HOME/.local/bin:$PATH" ;; esac\n',
            ),
            (
                "nested_case_blocks",
                "SHELL=/bin/bash\n"
                'case "$SHELL" in\n'
                "  *bash*)\n"
                '    case ":$PATH:" in\n'
                '      *":$HOME/.local/bin:"*) ;;\n'
                '      *) export PATH="$HOME/.local/bin:$PATH" ;;\n'
                "    esac\n"
                "    ;;\n"
                "esac\n",
            ),
            (
                "case_fallthrough_semicolon_amp",
                'case "a" in a) : ;& *) export PATH="$HOME/.local/bin:$PATH" ;; esac\n',
            ),
            (
                "case_fallthrough_double_semicolon_amp",
                'case "a" in a) : ;;& *) export PATH="$HOME/.local/bin:$PATH" ;; esac\n',
            ),
            (
                "case_without_trailing_double_semicolon",
                'case ":$PATH:" in *) export PATH="$HOME/.local/bin:$PATH"; esac\n',
            ),
        )
        for label, content in cases:
            with self.subTest(case=label):
                self.assert_path(content, present=True)

    def test_brace_groups_match_real_path_exports(self) -> None:
        (self.home / ".local" / "bin").mkdir(parents=True, exist_ok=True)
        cases = (
            (
                "conditional_brace_group",
                '[ -d "$HOME/.local/bin" ] && { export PATH="$HOME/.local/bin:$PATH"; }\n',
            ),
            (
                "standalone_brace_group",
                '{ export PATH="$HOME/.local/bin:$PATH"; }\n',
            ),
            (
                "multiline_brace_group",
                '{\n  export PATH="$HOME/.local/bin:$PATH"\n}\n',
            ),
            (
                "brace_group_after_empty_array",
                'arr=(); { export PATH="$HOME/.local/bin:$PATH"; }\n',
            ),
        )
        for label, content in cases:
            with self.subTest(case=label):
                self.assert_path(content, present=True)

    def test_case_non_exports_and_pattern_lookalikes_are_ignored(self) -> None:
        cases = (
            (
                "case_echo_lookalike",
                "SHELL=/bin/bash\n"
                'case "$SHELL" in *) echo PATH="$HOME/.local/bin" >/dev/null ;; esac\n',
            ),
            (
                "case_pattern_lookalike",
                'case ":$PATH:" in *":$HOME/.local/bin:"*) ;; esac\n',
            ),
            (
                "case_pattern_optional_paren_lookalike",
                'case ":$PATH:" in (*":$HOME/.local/bin:"*) ;; esac\n',
            ),
            (
                "case_pattern_assignment_lookalike",
                'case "x" in PATH="$HOME/.local/bin:$PATH") ;; esac\n',
            ),
        )
        for label, content in cases:
            with self.subTest(case=label):
                self.assert_path(content, present=False)

    def test_subshells_and_command_substitutions_do_not_match(self) -> None:
        for label, content in (
            ("subshell_export", '(export PATH="$HOME/.local/bin:$PATH")\n'),
            ("subshell_with_spaces", '( export PATH="$HOME/.local/bin:$PATH" )\n'),
            ("unquoted_cmd_subst", 'x=$(export PATH="$HOME/.local/bin:$PATH")\n'),
            ("quoted_cmd_subst", 'x="$(export PATH="$HOME/.local/bin:$PATH")"\n'),
            (
                "cmd_subst_with_case_inside",
                'x=$(case ":$PATH:" in *) export PATH="$HOME/.local/bin:$PATH" ;; esac)\n',
            ),
        ):
            with self.subTest(case=label):
                self.assert_path(content, present=False)

        for label, content in (
            (
                "export_after_subshell",
                '(export PATH=/usr/bin); export PATH="$HOME/.local/bin:$PATH"\n',
            ),
            (
                "brace_export_after_cmd_subst_case",
                'x=$(case "a" in *) echo ok ;; esac); { export PATH="$HOME/.local/bin:$PATH"; }\n',
            ),
        ):
            with self.subTest(case=label):
                self.assert_path(content, present=True)

    def test_function_bodies_do_not_match(self) -> None:
        for label, content in (
            ("posix_function", 'add_bin() { export PATH="$HOME/.local/bin:$PATH"; }\n'),
            (
                "posix_function_spaced_parens",
                'add_bin () { export PATH="$HOME/.local/bin:$PATH"; }\n',
            ),
            (
                "posix_function_multiline",
                'add_bin() {\n  export PATH="$HOME/.local/bin:$PATH"\n}\n',
            ),
            (
                "posix_function_newline_before_brace",
                'add_bin()\n{\n  export PATH="$HOME/.local/bin:$PATH"\n}\n',
            ),
            (
                "posix_function_nested_brace",
                "add_bin() {\n"
                '  if [ -d "$HOME" ]; then\n'
                '    { export PATH="$HOME/.local/bin:$PATH"; }\n'
                "  fi\n"
                "}\n",
            ),
            (
                "posix_function_with_braces_in_args_and_expansion",
                "add_bin() {\n"
                '  echo "}" >/dev/null\n'
                "  echo } >/dev/null\n"
                '  export PATH="${HOME}/.local/bin:$PATH"\n'
                "}\n",
            ),
            (
                "bash_function_keyword",
                'function add_bin { export PATH="$HOME/.local/bin:$PATH"; }\n',
            ),
            (
                "bash_function_keyword_multiline",
                'function add_bin {\n  export PATH="$HOME/.local/bin:$PATH"\n}\n',
            ),
            (
                "bash_function_keyword_with_parens",
                'function add_bin() {\n  export PATH="$HOME/.local/bin:$PATH"\n}\n',
            ),
            (
                "function_with_case_inside",
                "add_bin() {\n"
                '  case ":$PATH:" in\n'
                '    *":$HOME/.local/bin:"*) ;;\n'
                '    *) export PATH="$HOME/.local/bin:$PATH" ;;\n'
                "  esac\n"
                "}\n",
            ),
            (
                "function_with_subshell_body",
                'add_bin() (export PATH="$HOME/.local/bin:$PATH")\n',
            ),
        ):
            with self.subTest(case=label):
                self.assert_path(content, present=False)

        for label, content in (
            (
                "export_after_function",
                'add_bin() { echo hi; }\nexport PATH="$HOME/.local/bin:$PATH"\n',
            ),
            (
                "brace_export_after_subshell_function",
                'add_bin() (export PATH=/usr/bin)\n{ export PATH="$HOME/.local/bin:$PATH"; }\n',
            ),
        ):
            with self.subTest(case=label):
                self.assert_path(content, present=True)

    def test_heredocs_are_skipped_without_corrupting_parser_state(self) -> None:
        for label, content in (
            (
                "quoted_heredoc_with_case_opener",
                "cat <<'EOF' >/dev/null\n"
                "case x in\n"
                "EOF\n"
                'export PATH="$HOME/.local/bin:$PATH"\n',
            ),
            (
                "quoted_heredoc_with_function_opener",
                "cat <<'EOF' >/dev/null\n"
                "foo() {\n"
                "EOF\n"
                'export PATH="$HOME/.local/bin:$PATH"\n',
            ),
            (
                "quoted_heredoc_with_unclosed_paren",
                "cat <<'EOF' >/dev/null\n"
                "(\n"
                "EOF\n"
                'export PATH="$HOME/.local/bin:$PATH"\n',
            ),
            (
                "quoted_heredoc_with_unclosed_quote_and_trailing_backslash",
                "cat <<'EOF' >/dev/null\n"
                "'\n"
                "line ending in \\\n"
                "EOF\n"
                'export PATH="$HOME/.local/bin:$PATH"\n',
            ),
            (
                "tab_indented_heredoc_with_openers",
                "cat <<-'EOF' >/dev/null\n"
                "\tcase x in\n"
                "\tfoo() {\n"
                "\t(\n"
                "\tEOF\n"
                'export PATH="$HOME/.local/bin:$PATH"\n',
            ),
            (
                "unquoted_heredoc_with_openers",
                "cat <<EOF >/dev/null\n"
                "case x in\n"
                "foo() {\n"
                "(\n"
                "EOF\n"
                'export PATH="$HOME/.local/bin:$PATH"\n',
            ),
            (
                "double_quoted_and_escaped_heredoc_delimiters",
                'cat <<"EOF" >/dev/null\n'
                "case x in\n"
                "EOF\n"
                "cat <<\\END >/dev/null\n"
                "foo() {\n"
                "END\n"
                "cat <<E'O'F >/dev/null\n"
                "(\n"
                "EOF\n"
                'export PATH="$HOME/.local/bin:$PATH"\n',
            ),
            (
                "multiple_heredocs_on_one_line",
                "{ cat <<'FIRST'; cat <<-'SECOND'; } >/dev/null\n"
                "case x in\n"
                "FIRST\n"
                "\tfoo() {\n"
                "\t(\n"
                "\tSECOND\n"
                'export PATH="$HOME/.local/bin:$PATH"\n',
            ),
            (
                "cmd_subst_heredoc_with_closing_paren_before_top_level_export",
                "msg=$(cat <<'EOF'\n"
                ")\n"
                "EOF\n"
                ")\n"
                'export PATH="$HOME/.local/bin:$PATH"\n',
            ),
            (
                "herestring_not_mistaken_for_heredoc",
                'cat <<< "hello" >/dev/null\n'
                'cat<<<"world" >/dev/null\n'
                "cat <<<'EOF' >/dev/null\n"
                'export PATH="$HOME/.local/bin:$PATH"\n',
            ),
            (
                "arithmetic_shift_not_mistaken_for_heredoc",
                "x=$((1 << 4))\n"
                "(( mask = 1 << 3 ))\n"
                "for ((i = 0; i < (1 << 2); i++)); do :; done\n"
                'export PATH="$HOME/.local/bin:$PATH"\n',
            ),
        ):
            with self.subTest(case=label):
                self.assert_path(content, present=True)

        for label, content in (
            (
                "heredoc_body_export_does_not_match",
                "cat <<'EOF' >/dev/null\n"
                'export PATH="$HOME/.local/bin:$PATH"\n'
                "EOF\n",
            ),
            (
                "tab_indented_heredoc_ignores_space_indented_terminator",
                "cat <<-'EOF' >/dev/null\n"
                "  EOF\n"
                'export PATH="$HOME/.local/bin:$PATH"\n'
                "\tEOF\n",
            ),
            (
                "function_heredoc_with_closing_brace_still_hides_body_export",
                "add_bin() {\n"
                "  cat <<'EOF' >/dev/null\n"
                "}\n"
                "EOF\n"
                '  export PATH="$HOME/.local/bin:$PATH"\n'
                "}\n",
            ),
            (
                "cmd_subst_heredoc_with_closing_paren_still_hides_inner_export",
                "msg=$(cat <<'EOF'\n"
                ")\n"
                "EOF\n"
                'export PATH="$HOME/.local/bin:$PATH"\n'
                ")\n",
            ),
        ):
            with self.subTest(case=label):
                self.assert_path(content, present=False)


if __name__ == "__main__":
    unittest.main()
