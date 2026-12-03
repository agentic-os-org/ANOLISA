"""Direct unit tests for regex_engine internals.

These tests cover line normalization and regex matching directly,
complementing the scanner tests.
"""

import pytest
from agent_sec_cli.code_scanner.engine.regex_engine import (
    _match_with_targets,
    _normalize_bash_continuations,
    _normalize_python_parens,
    run_regex_rules,
)
from agent_sec_cli.code_scanner.errors import ErrRegexCompile
from agent_sec_cli.code_scanner.models import (
    Finding,
    Language,
    RuleDefinition,
    Severity,
    Verdict,
)
from agent_sec_cli.code_scanner.rules.rule_loader import load_rules
from agent_sec_cli.code_scanner.scanner import scan


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("printf \\\nfixture", "printf fixture"),
        ("printf \\\r\nfixture", "printf fixture"),
        ("pri\\\nntf fixture", "printf fixture"),
        ('"foo\\\nbar"', '"foobar"'),
        ('"foo\\\r\nbar"', '"foobar"'),
        ("echo foo\\\\\nprintf fixture", "echo foo\\\\\nprintf fixture"),
        ("echo foo\\\\\r\nprintf fixture", "echo foo\\\\\r\nprintf fixture"),
        ("foo\\\\\\\nbar", "foo\\\\bar"),
        ("'foo\\\nbar'", "'foo\\\nbar'"),
        ("'foo\\\r\nbar'", "'foo\\\r\nbar'"),
        ("\\'foo\\\nbar", "\\'foobar"),
        ('"foo\\"\\\nbar"', '"foo\\"bar"'),
        # Deliberate fail-safe: stop comments at the literal newline so the
        # following line remains active and cannot hide a command behind `\`.
        ("# note \\\nprintf fixture", "# note \\\nprintf fixture"),
        (
            "echo x;# 'note \\\r\nprintf \\\nfixture",
            "echo x;# 'note \\\r\nprintf fixture",
        ),
        ("echo \\\n# note \\\nprintf fixture", "echo # note \\\nprintf fixture"),
        ("echo foo\\\n#bar\\\nbaz", "echo foo#barbaz"),
        ("echo \\ #foo\\\nbar", "echo \\ #foobar"),
        ('"# foo\\\nbar"', '"# foobar"'),
        ("\\#foo\\\nbar", "\\#foobar"),
        ("# note \\\n# tail", "# note \\\n# tail"),
        ("foo\\\n#tail", "foo#tail"),
        ("foo\\\n #tail", "foo #tail"),
        ("foo\\\nbar\\", "foobar\\"),
    ],
)
def test_normalize_bash_continuations(code: str, expected: str) -> None:
    assert _normalize_bash_continuations(code) == expected


def test_normalize_many_bash_continuations() -> None:
    code = "\\\n" * 10_000
    assert _normalize_bash_continuations(code + "fixture") == "fixture"


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("echo $'a\\'b'; printf \\\nfixture", "echo $'a\\'b'; printf fixture"),
        ("echo $'a\\\\'; printf \\\nfixture", "echo $'a\\\\'; printf fixture"),
        (
            "echo $'a\\'b\\\nc'; printf \\\nfixture",
            "echo $'a\\'b\\\nc'; printf fixture",
        ),
        ("echo \\$'a'; printf \\\nfixture", "echo \\$'a'; printf fixture"),
    ],
)
def test_ansi_c_quoting_preserves_quote_sync(code: str, expected: str) -> None:
    """Escaped quotes inside ANSI-C $'...' must not desync following commands."""
    assert _normalize_bash_continuations(code) == expected


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        # A removable continuation between "$" and "'" must not stop the
        # ANSI-C opener from being recognized: the trailing split command
        # is re-joined instead of staying behind a desynced quote state.
        (
            "echo $\\\n'a\\'b'; pri\\\nntf fixture",
            "echo $'a\\'b'; printf fixture",
        ),
        (
            "echo $\\\r\n'a\\'b'; pri\\\r\nntf fixture",
            "echo $'a\\'b'; printf fixture",
        ),
        (
            "echo $\\\n\\\r\n'a\\'b'; pri\\\nntf fixture",
            "echo $'a\\'b'; printf fixture",
        ),
        # "\\$" is a literal dollar: "'" opens an ordinary single quote, the
        # escaped "'" closes it and the trailing "'" re-opens one, so the
        # trailing continuation stays protected (conservative fail-safe).
        (
            "echo \\$\\\n'a\\'b'; pri\\\nntf fixture",
            "echo \\$'a\\'b'; pri\\\nntf fixture",
        ),
        # "\\<backslash><newline>" after "$" is an escaped backslash, not a
        # removable continuation: the opener must not be recognized and the
        # newline stays literal.
        (
            "echo $\\\\\n'a'; pri\\\nntf fixture",
            "echo $\\\\\n'a'; printf fixture",
        ),
    ],
)
def test_ansi_c_opener_split_by_continuations(code: str, expected: str) -> None:
    assert _normalize_bash_continuations(code) == expected


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        # "$$" is Bash's PID special parameter, so the "'" after it opens an
        # ordinary single quote: the first quote closes at the next "'",
        # so does the one right before ";", and the continued command
        # behind ";" must be re-joined instead of staying hidden.
        (
            "echo $$'a\\'b'c'; pri\\\nntf fixture",
            "echo $$'a\\'b'c'; printf fixture",
        ),
        (
            "echo $$'a\\'b'c'; pri\\\r\nntf fixture",
            "echo $$'a\\'b'c'; printf fixture",
        ),
        # Removable continuations inside the dollar run do not change parity.
        (
            "echo $\\\n$'a\\'b'c'; pri\\\nntf fixture",
            "echo $$'a\\'b'c'; printf fixture",
        ),
        (
            "echo $\\\r\n$'a\\'b'c'; pri\\\r\nntf fixture",
            "echo $$'a\\'b'c'; printf fixture",
        ),
        (
            "echo $$\\\n'a\\'b'c'; pri\\\nntf fixture",
            "echo $$'a\\'b'c'; printf fixture",
        ),
        (
            "echo $$\\\r\n'a\\'b'c'; pri\\\r\nntf fixture",
            "echo $$'a\\'b'c'; printf fixture",
        ),
        (
            "echo $\\\n\\\r\n$'a\\'b'c'; pri\\\nntf fixture",
            "echo $$'a\\'b'c'; printf fixture",
        ),
        (
            "echo $$$$'a\\'b'c'; pri\\\nntf fixture",
            "echo $$$$'a\\'b'c'; printf fixture",
        ),
    ],
)
def test_pid_dollars_open_ordinary_single_quote(code: str, expected: str) -> None:
    """An even dollar run leaves "'" as an ordinary quote opener (Bash "$$")."""
    assert _normalize_bash_continuations(code) == expected


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        # An odd run keeps an unpaired "$" before "'": the paired "$$" is
        # emitted and "$'" opens ANSI-C quoting, where a backslash-escaped
        # "'" does not close. The trailing "'" then re-opens an ordinary quote
        # and the trailing continuation stays protected (conservative
        # fail-safe). Bash rejects that unterminated quote, so no later
        # command can execute either.
        (
            "echo $$$'a\\'b'c'; pri\\\nntf fixture",
            "echo $$$'a\\'b'c'; pri\\\nntf fixture",
        ),
        (
            "echo $$$'a\\'b'c'; pri\\\r\nntf fixture",
            "echo $$$'a\\'b'c'; pri\\\r\nntf fixture",
        ),
        # Continuations inside the run are removed; the parity is unchanged.
        (
            "echo $$\\\n$'a\\'b'c'; pri\\\nntf fixture",
            "echo $$$'a\\'b'c'; pri\\\nntf fixture",
        ),
        (
            "echo $\\\n$\\\r\n$'a\\'b'c'; pri\\\nntf fixture",
            "echo $$$'a\\'b'c'; pri\\\nntf fixture",
        ),
    ],
)
def test_odd_dollar_run_keeps_ansi_c_opener(code: str, expected: str) -> None:
    """Only the unpaired "$" of an odd run opens ANSI-C quoting."""
    assert _normalize_bash_continuations(code) == expected


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        # A single "$" before "'" still opens ANSI-C quoting.
        ("echo $'a\\'b'; pri\\\nntf fixture", "echo $'a\\'b'; printf fixture"),
        ("echo $\\\n'a\\'b'; pri\\\nntf fixture", "echo $'a\\'b'; printf fixture"),
        ("echo $\\\r\n'a\\'b'; pri\\\r\nntf fixture", "echo $'a\\'b'; printf fixture"),
        # "\\$" is a literal dollar, so "'" opens an ordinary single quote.
        ("echo \\$'a\\'b'c'; pri\\\nntf fixture", "echo \\$'a\\'b'c'; printf fixture"),
        (
            "echo $\\$'a\\'b'c'; pri\\\nntf fixture",
            "echo $\\$'a\\'b'c'; printf fixture",
        ),
        ("echo \\$'a\\'b'; pri\\\nntf fixture", "echo \\$'a\\'b'; pri\\\nntf fixture"),
        (
            "echo \\$\\\n'a\\'b'; pri\\\nntf fixture",
            "echo \\$'a\\'b'; pri\\\nntf fixture",
        ),
        # Inside double quotes "$" never opens ANSI-C quoting.
        (
            "echo \"$$'a\\'b'c'\"; pri\\\nntf fixture",
            "echo \"$$'a\\'b'c'\"; printf fixture",
        ),
        # No "'" after the dollars: they are emitted verbatim.
        ("echo $$foo; pri\\\nntf fixture", "echo $$foo; printf fixture"),
        ("echo $foo; pri\\\nntf fixture", "echo $foo; printf fixture"),
        ("echo $\\\n$foo; pri\\\nntf fixture", "echo $$foo; printf fixture"),
        ("echo $$\\\n; printf fixture", "echo $$; printf fixture"),
        ("echo $$\\\n#note; printf fixture", "echo $$#note; printf fixture"),
        # A backslash that is not a continuation right after "$" must survive.
        ("echo $\\\\n; pri\\\nntf fixture", "echo $\\\\n; printf fixture"),
        ("echo $\\$'a'; pri\\\nntf fixture", "echo $\\$'a'; printf fixture"),
        ("echo $\\\\$'a'; pri\\\nntf fixture", "echo $\\\\$'a'; printf fixture"),
    ],
)
def test_dollar_run_boundaries_are_preserved(code: str, expected: str) -> None:
    """Dollar handling must not disturb genuine openers, escapes or comments."""
    assert _normalize_bash_continuations(code) == expected


def test_ansi_c_opener_lookahead_remains_linear() -> None:
    """Many continuations around "$" must not degrade normalization to O(n^2)."""
    assert _normalize_bash_continuations("$" + "\\\n" * 10_000 + "'x'") == "$'x'"
    # No "'" after "$": every continuation is still stripped by the main loop.
    assert _normalize_bash_continuations("$" + "\\\n" * 10_000) == "$"
    # Repeated "$" + continuation runs keep each lookahead scan disjoint.
    assert _normalize_bash_continuations(("$" + "\\\n" * 1_000) * 100) == "$" * 100


# ---------------------------------------------------------------------------
def test_dollar_run_lookahead_remains_linear() -> None:
    """A long dollar run must be consumed by one scan, not rescanned per "$"."""
    dollars = "$" * 20_000
    # Even run: no opener, so "'" opens an ordinary single quote.
    continued = dollars + "'a\\'b'c'; pri\\\nntf fixture"
    assert _normalize_bash_continuations(continued) == (
        dollars + "'a\\'b'c'; printf fixture"
    )
    # Odd run: the unpaired "$" opens ANSI-C quoting.
    continued = dollars + "$'a\\'b'; pri\\\nntf fixture"
    assert _normalize_bash_continuations(continued) == (
        dollars + "$'a\\'b'; printf fixture"
    )
    # Continuations interleaved in the run are consumed by the same scan.
    assert _normalize_bash_continuations(("$" + "\\\n") * 5_000 + "$'x'") == (
        dollars[:5_000] + "$'x'"
    )


# _normalize_python_parens
# ---------------------------------------------------------------------------


class TestNormalizePythonParens:
    """Tests for collapsing newlines inside parentheses."""

    def test_single_level_paren(self) -> None:
        """Newlines inside single-level parens become spaces."""
        assert (
            _normalize_python_parens("open(\n'/etc/shadow'\n)")
            == "open( '/etc/shadow' )"
        )

    def test_nested_parens(self) -> None:
        """Nested parens: all newlines inside any paren are collapsed."""
        result = _normalize_python_parens("func(a, (b,\nc))")
        assert result == "func(a, (b, c))"

    def test_deep_nesting(self) -> None:
        """3-level deep nesting should still work."""
        code = "f(\n  g(\n    h(\n      x\n    )\n  )\n)"
        result = _normalize_python_parens(code)
        assert "\n" not in result
        assert "f(" in result
        assert "g(" in result

    def test_newline_outside_parens_preserved(self) -> None:
        """Newlines outside parentheses are NOT collapsed."""
        code = "line1\nline2\nline3"
        assert _normalize_python_parens(code) == code

    def test_mixed_inside_outside(self) -> None:
        """Only newlines inside parens are collapsed; outside preserved."""
        code = "a = 1\nb = func(\n  x\n)\nc = 2"
        result = _normalize_python_parens(code)
        assert "func(   x )" in result
        assert result.startswith("a = 1\nb = func")
        assert result.endswith(")\nc = 2")

    def test_unmatched_close_paren_no_crash(self) -> None:
        """Extra ) should not crash or go negative depth."""
        result = _normalize_python_parens("a)\nb")
        # depth clamps to 0, so the newline outside is preserved
        assert result == "a)\nb"

    def test_empty_string(self) -> None:
        assert _normalize_python_parens("") == ""

    def test_no_parens(self) -> None:
        assert _normalize_python_parens("x = 1") == "x = 1"


# ---------------------------------------------------------------------------
# _match_with_targets
# ---------------------------------------------------------------------------


def _make_rule(
    regex: str, target_regexes: list[str], rule_id: str = "test-rule"
) -> RuleDefinition:
    """Helper to build a RuleDefinition with target_regexes."""
    return RuleDefinition(
        rule_id=rule_id,
        cwe_id="CWE-000",
        desc_en="test",
        desc_zh="测试",
        regex=regex,
        severity=Severity.WARN,
        target_regexes=target_regexes,
    )


class TestMatchWithTargets:
    """Tests for segment-level matching with target_regexes."""

    def test_target_after_main_matches(self) -> None:
        """When target appears after main regex in the same segment, it matches."""
        rule = _make_rule(r"\bcat\b", [r"/etc/shadow"])
        evidence = _match_with_targets("cat /etc/shadow", rule, Language.BASH)
        assert len(evidence) == 1
        assert "/etc/shadow" in evidence[0]

    def test_target_before_main_no_match(self) -> None:
        """When target appears before main regex, it should NOT match."""
        rule = _make_rule(r"\bcat\b", [r"/etc/shadow"])
        evidence = _match_with_targets("/etc/shadow cat", rule, Language.BASH)
        # target.start() must be > main.start(); here /etc/shadow is at 0, cat at 12
        # so target (0) is NOT > main (12) — no match
        assert len(evidence) == 0

    def test_target_before_and_after_main_matches(self) -> None:
        """A sensitive target appearing both before and after the main match must still match."""
        read_rule = _make_rule(r"\bcat\b", [r"/etc/shadow"])
        assert _match_with_targets(
            "F=/etc/shadow cat /etc/shadow", read_rule, Language.BASH
        ) == ["F=/etc/shadow cat /etc/shadow"]
        tamper_rule = _make_rule(r">>\s*", [r"/etc/hosts", r"\.ssh/"])
        assert _match_with_targets(
            "cat ~/.ssh/id_rsa.pub >> ~/.ssh/authorized_keys",
            tamper_rule,
            Language.BASH,
        ) == ["cat ~/.ssh/id_rsa.pub >> ~/.ssh/authorized_keys"]

    def test_multi_segment_only_matching_included(self) -> None:
        """Only segments where both main + target match are in evidence."""
        rule = _make_rule(r"\bcat\b", [r"/etc/shadow"])
        code = "cat /etc/shadow; echo hello; cat /var/log/syslog"
        evidence = _match_with_targets(code, rule, Language.BASH)
        assert len(evidence) == 1
        assert "/etc/shadow" in evidence[0]

    def test_empty_code(self) -> None:
        """Empty code should return empty evidence."""
        rule = _make_rule(r"\bcat\b", [r"/etc/shadow"])
        evidence = _match_with_targets("", rule, Language.BASH)
        assert evidence == []

    def test_python_paren_normalization(self) -> None:
        """For Python, newlines inside parens should be collapsed before matching."""
        rule = _make_rule(r"\bopen\b", [r"/etc/shadow"], rule_id="py-test")
        code = "open(\n    '/etc/shadow'\n)"
        evidence = _match_with_targets(code, rule, Language.PYTHON)
        assert len(evidence) == 1

    def test_bash_continuation_before_target(self) -> None:
        rule = _make_rule(r"\bprintf\b", [r"\bfixture\b"])
        assert _match_with_targets("printf \\\nfixture", rule, Language.BASH) == [
            "printf fixture"
        ]

    @pytest.mark.parametrize(
        "code",
        [
            "printf \\\\\nfixture",
            "printf # note \\\nfixture",
        ],
    )
    def test_bash_literal_newline_keeps_targets_separate(self, code: str) -> None:
        rule = _make_rule(r"\bprintf\b", [r"\bfixture\b"])
        assert _match_with_targets(code, rule, Language.BASH) == []

    def test_bash_literal_newline_inside_single_quote_stays_in_segment(self) -> None:
        """A literal newline inside single quotes is not a continuation.

        The quote-aware splitter keeps a quoted argument inside its command's
        segment, so normalization must leave that newline untouched.
        """
        rule = _make_rule(r"\bprintf\b", [r"\bfixture\b"])
        code = "printf 'foo\\\nfixture'"
        assert _normalize_bash_continuations(code) == code
        assert _match_with_targets(code, rule, Language.BASH) == [code]

    def test_no_main_match(self) -> None:
        """No match when main regex doesn't match."""
        rule = _make_rule(r"\bcat\b", [r"/etc/shadow"])
        evidence = _match_with_targets("echo /etc/shadow", rule, Language.BASH)
        assert evidence == []

    def test_no_target_match(self) -> None:
        """No match when main matches but no target matches."""
        rule = _make_rule(r"\bcat\b", [r"/etc/shadow"])
        evidence = _match_with_targets("cat /tmp/file.txt", rule, Language.BASH)
        assert evidence == []

    def test_quoted_separators_do_not_split_bash_segment(self) -> None:
        """Quoted |, ;, and && in arguments must not split a command from its target."""
        sed_rule = _make_rule(r"\bsed\b", [r"/etc/shadow"])
        assert _match_with_targets(
            "sed -i 's|root|x|' /etc/shadow", sed_rule, Language.BASH
        ) == ["sed -i 's|root|x|' /etc/shadow"]
        assert _match_with_targets(
            "sed -i 's;root;x;' /etc/shadow", sed_rule, Language.BASH
        ) == ["sed -i 's;root;x;' /etc/shadow"]

        tar_rule = _make_rule(r"\btar\b", [r"/etc/shadow"])
        assert _match_with_targets(
            'tar -czf "a|b.tgz" /etc/shadow', tar_rule, Language.BASH
        ) == ['tar -czf "a|b.tgz" /etc/shadow']
        assert _match_with_targets(
            'tar -czf "a&&b.tgz" /etc/shadow', tar_rule, Language.BASH
        ) == ['tar -czf "a&&b.tgz" /etc/shadow']

        grep_rule = _make_rule(r"\bgrep\b", [r"/etc/shadow"])
        assert _match_with_targets(
            r'grep -E "root\"|admin" /etc/shadow', grep_rule, Language.BASH
        ) == [r'grep -E "root\"|admin" /etc/shadow']

    def test_quoted_separators_do_not_split_python_segment(self) -> None:
        """Quoted separators in Python expressions must keep the call in one segment."""
        rule = _make_rule(r"\bopen\b", [r"/etc/shadow"], rule_id="py-test")
        code = 'open(("a|b") and "/etc/shadow")'
        assert _match_with_targets(code, rule, Language.PYTHON) == [code]

        escaped_single = r"open(('a\'|b') and '/etc/shadow')"
        assert _match_with_targets(escaped_single, rule, Language.PYTHON) == [
            escaped_single
        ]

    def test_escaped_double_quote_and_bash_single_quote_boundaries(self) -> None:
        """Escaped backslash before closing quote and Bash single quotes still split after closing."""
        rule = _make_rule(r"\bcat\b", [r"/etc/shadow"])
        # Trailing \\ inside double quotes ends the string, so `;` splits.
        assert (
            _match_with_targets(r'cat "foo\\"; echo /etc/shadow', rule, Language.BASH)
            == []
        )
        # In Bash, backslash is literal inside single quotes, so 'foo\' closes before `;`.
        assert (
            _match_with_targets(r"cat 'foo\'; echo /etc/shadow", rule, Language.BASH)
            == []
        )

    def test_apostrophe_in_comment_does_not_merge_next_line(self) -> None:
        """An apostrophe in a comment must not merge subsequent lines into one segment."""
        rule = _make_rule(r"\bcat\b", [r"/etc/shadow"])
        bash_code = "# don't run cat here\necho /etc/shadow"
        assert _match_with_targets(bash_code, rule, Language.BASH) == []

        py_rule = _make_rule(r"\bopen\b", [r"/etc/shadow"], rule_id="py-test")
        py_code = "# don't open this\npath = '/etc/shadow'"
        assert _match_with_targets(py_code, py_rule, Language.PYTHON) == []


@pytest.mark.parametrize(
    ("code", "rule_id", "evidence"),
    [
        (
            'printf "%s" "ssh-keygen \\\n-t dsa"',
            "shell-ssh-keygen-weak",
            "ssh-keygen -t dsa",
        ),
        (
            'printf "%s" "cd \\\n/boot/"',
            "shell-cd-sensitive-dir",
            'printf "%s" "cd /boot/"',
        ),
        (
            'printf "%s" "c\\\nd /boot/"',
            "shell-cd-sensitive-dir",
            'printf "%s" "cd /boot/"',
        ),
        (
            'printf "%s" "cd \\\r\n/boot/"',
            "shell-cd-sensitive-dir",
            'printf "%s" "cd /boot/"',
        ),
    ],
)
def test_run_bash_rules_on_continued_lines(
    code: str, rule_id: str, evidence: str
) -> None:
    findings = run_regex_rules(code, load_rules(Language.BASH), Language.BASH)
    assert [finding.evidence for finding in findings if finding.rule_id == rule_id] == [
        [evidence]
    ]


@pytest.mark.parametrize(
    "code",
    [
        "echo $\\\n'a\\'b'; pri\\\nntf fixture",
        "echo $\\\r\n'a\\'b'; pri\\\r\nntf fixture",
    ],
)
def test_standalone_rule_matches_split_ansi_c_opener(code: str) -> None:
    rule = RuleDefinition(
        rule_id="test-printf-fixture",
        cwe_id="CWE-000",
        desc_en="test",
        desc_zh="测试",
        regex=r"\bprintf[ \t]+fixture\b",
        severity=Severity.WARN,
    )
    findings = run_regex_rules(code, [rule], Language.BASH)
    assert [finding.evidence for finding in findings] == [["printf fixture"]]


@pytest.mark.parametrize(
    "code",
    [
        "echo $\\\n'a\\'b'; pri\\\nntf fixture",
        "echo $\\\r\n'a\\'b'; pri\\\r\nntf fixture",
    ],
)
def test_target_rule_matches_split_ansi_c_opener(code: str) -> None:
    rule = _make_rule(r"\bprintf\b", [r"\bfixture\b"])
    assert _match_with_targets(code, rule, Language.BASH) == ["printf fixture"]
    findings = run_regex_rules(code, [rule], Language.BASH)
    assert [finding.evidence for finding in findings] == [["printf fixture"]]


@pytest.mark.parametrize(
    ("code", "rule_id", "evidence"),
    [
        (
            "echo $\\\n'a\\'b'; ssh-keygen \\\n-t dsa",
            "shell-ssh-keygen-weak",
            "ssh-keygen -t dsa",
        ),
        (
            "echo $\\\r\n'a\\'b'; ssh-keygen \\\r\n-t dsa",
            "shell-ssh-keygen-weak",
            "ssh-keygen -t dsa",
        ),
        (
            "echo $\\\n'a\\'b'; cd \\\n/boot/",
            "shell-cd-sensitive-dir",
            "cd /boot/",
        ),
        (
            "echo $\\\r\n'a\\'b'; cd \\\r\n/boot/",
            "shell-cd-sensitive-dir",
            "cd /boot/",
        ),
    ],
)
def test_run_bash_rules_on_split_ansi_c_opener(
    code: str, rule_id: str, evidence: str
) -> None:
    findings = run_regex_rules(code, load_rules(Language.BASH), Language.BASH)
    assert [finding.evidence for finding in findings if finding.rule_id == rule_id] == [
        [evidence]
    ]


# Bash consumes "$$" as its PID special parameter, so the "'" after it opens an
# ordinary single quote and the command continued after "';" must be re-joined.
_PID_DOLLAR_CONTINUED = [
    "echo $$'a\\'b'c'; pri\\\nntf fixture",
    "echo $$'a\\'b'c'; pri\\\r\nntf fixture",
    "echo $\\\n$'a\\'b'c'; pri\\\nntf fixture",
    "echo $\\\r\n$'a\\'b'c'; pri\\\r\nntf fixture",
    "echo $$\\\n'a\\'b'c'; pri\\\nntf fixture",
    "echo $$$$'a\\'b'c'; pri\\\nntf fixture",
]


def _printf_fixture_rule() -> RuleDefinition:
    """Standalone rule for the re-joined ``printf fixture`` command."""
    return RuleDefinition(
        rule_id="test-printf-fixture",
        cwe_id="CWE-000",
        desc_en="test",
        desc_zh="测试",
        regex=r"\bprintf[ \t]+fixture\b",
        severity=Severity.WARN,
    )


@pytest.mark.parametrize("code", _PID_DOLLAR_CONTINUED)
def test_standalone_rule_matches_after_pid_dollars(code: str) -> None:
    findings = run_regex_rules(code, [_printf_fixture_rule()], Language.BASH)
    assert [finding.evidence for finding in findings] == [["printf fixture"]]


@pytest.mark.parametrize("code", _PID_DOLLAR_CONTINUED)
def test_target_rule_matches_after_pid_dollars(code: str) -> None:
    rule = _make_rule(r"\bprintf\b", [r"\bfixture\b"])
    assert _match_with_targets(code, rule, Language.BASH) == ["printf fixture"]
    findings = run_regex_rules(code, [rule], Language.BASH)
    assert [finding.evidence for finding in findings] == [["printf fixture"]]


@pytest.mark.parametrize(
    "code",
    [
        "echo $$'a;\\'b'c|x'; pri\\\nntf fixture",
        "echo $$'a;\\'b'c|x'; pri\\\r\nntf fixture",
    ],
)
def test_target_rule_keeps_pid_dollar_quotes_intact(code: str) -> None:
    """Separators inside the "$$"-adjacent ordinary quotes must not split segments."""
    rule = _make_rule(r"\bprintf\b", [r"\bfixture\b"])
    assert _match_with_targets(code, rule, Language.BASH) == ["printf fixture"]


@pytest.mark.parametrize(
    "code",
    [
        "echo $$$'a\\'b'c'; pri\\\nntf fixture",
        "echo $$\\\n$'a\\'b'c'; pri\\\nntf fixture",
    ],
)
def test_rules_see_nothing_behind_odd_dollar_run(code: str) -> None:
    """An odd run opens ANSI-C quoting and leaves a quote Bash rejects.

    Nothing after it can execute, so no rule may report a command there. The
    case pins the parity: an odd run is never mistaken for "$$'...".
    """
    target = _make_rule(r"\bprintf\b", [r"\bfixture\b"])
    assert run_regex_rules(code, [_printf_fixture_rule()], Language.BASH) == []
    assert _match_with_targets(code, target, Language.BASH) == []


@pytest.mark.parametrize(
    ("code", "rule_id", "evidence"),
    [
        (
            "echo $$'a\\'b'c'; ssh-keygen \\\n-t dsa",
            "shell-ssh-keygen-weak",
            "ssh-keygen -t dsa",
        ),
        (
            "echo $$'a\\'b'c'; ssh-keygen \\\r\n-t dsa",
            "shell-ssh-keygen-weak",
            "ssh-keygen -t dsa",
        ),
        (
            "echo $$'a\\'b'c'; cd \\\n/boot/",
            "shell-cd-sensitive-dir",
            "cd /boot/",
        ),
        (
            "echo $$'a\\'b'c'; cd \\\r\n/boot/",
            "shell-cd-sensitive-dir",
            "cd /boot/",
        ),
    ],
)
def test_run_bash_rules_after_pid_dollars(
    code: str, rule_id: str, evidence: str
) -> None:
    findings = run_regex_rules(code, load_rules(Language.BASH), Language.BASH)
    assert [finding.evidence for finding in findings if finding.rule_id == rule_id] == [
        [evidence]
    ]


@pytest.mark.parametrize(
    ("rule_id", "wrapped", "unwrapped", "evidence"),
    [
        # Standalone rule: its regex does not cross a newline between the
        # command and its flag.
        (
            "shell-ssh-keygen-weak",
            "ssh-keygen \\\n-t dsa",
            "ssh-keygen -t dsa",
            "ssh-keygen -t dsa",
        ),
        (
            "shell-ssh-keygen-weak",
            "ssh-keygen \\\r\n-t dsa",
            "ssh-keygen -t dsa",
            "ssh-keygen -t dsa",
        ),
        # Target rule: the command and its target must land in one segment.
        (
            "shell-cd-sensitive-dir",
            "cd \\\n/boot/",
            "cd /boot/",
            "cd /boot/",
        ),
        (
            "shell-cd-sensitive-dir",
            "c\\\nd /boot/",
            "cd /boot/",
            "cd /boot/",
        ),
    ],
)
def test_scan_after_pid_dollars_matches_unwrapped_control(
    rule_id: str, wrapped: str, unwrapped: str, evidence: str
) -> None:
    """Continued commands after "$$'...'" must yield exactly the unwrapped findings."""
    prefix = "echo $$'a\\'b'c'; "
    continued = scan(prefix + wrapped, Language.BASH, rules=[rule_id])
    control = scan(prefix + unwrapped, Language.BASH, rules=[rule_id])
    expected = [(rule_id, [evidence])]
    assert continued.ok is True and continued.language is Language.BASH
    assert control.ok is True
    assert continued.verdict is control.verdict is Verdict.WARN
    assert [(f.rule_id, f.evidence) for f in continued.findings] == expected
    assert [(f.rule_id, f.evidence) for f in control.findings] == expected


# ---------------------------------------------------------------------------
# run_regex_rules — ErrRegexCompile path
# ---------------------------------------------------------------------------


class TestRunRegexRulesErrors:
    """Tests for error paths in run_regex_rules."""

    def test_invalid_regex_in_target_raises(self) -> None:
        """Invalid regex in target_regexes should raise ErrRegexCompile."""
        rule = _make_rule(r"\bcat\b", [r"[invalid"])
        with pytest.raises(ErrRegexCompile):
            _match_with_targets("cat /etc/shadow", rule, Language.BASH)

    def test_invalid_main_regex_raises(self) -> None:
        """Invalid main regex should raise ErrRegexCompile."""
        rule = _make_rule(r"[invalid", [r"/etc/shadow"])
        with pytest.raises(ErrRegexCompile):
            _match_with_targets("cat /etc/shadow", rule, Language.BASH)

    def test_invalid_regex_no_targets_raises(self) -> None:
        """Invalid regex in a rule without target_regexes should raise ErrRegexCompile."""
        rule = RuleDefinition(
            rule_id="bad-regex",
            cwe_id="CWE-000",
            desc_en="test",
            desc_zh="测试",
            regex=r"[invalid",
            severity=Severity.WARN,
        )
        with pytest.raises(ErrRegexCompile):
            run_regex_rules("some code", [rule], Language.BASH)
