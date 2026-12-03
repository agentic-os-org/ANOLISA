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
)
from agent_sec_cli.code_scanner.rules.rule_loader import load_rules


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


def test_ansi_c_opener_lookahead_remains_linear() -> None:
    """Many continuations around "$" must not degrade normalization to O(n^2)."""
    assert _normalize_bash_continuations("$" + "\\\n" * 10_000 + "'x'") == "$'x'"
    # No "'" after "$": every continuation is still stripped by the main loop.
    assert _normalize_bash_continuations("$" + "\\\n" * 10_000) == "$"
    # Repeated "$" + continuation runs keep each lookahead scan disjoint.
    assert _normalize_bash_continuations(("$" + "\\\n" * 1_000) * 100) == "$" * 100


# ---------------------------------------------------------------------------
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
            "printf 'foo\\\nfixture'",
            "printf # note \\\nfixture",
        ],
    )
    def test_bash_literal_newline_keeps_targets_separate(self, code: str) -> None:
        rule = _make_rule(r"\bprintf\b", [r"\bfixture\b"])
        assert _match_with_targets(code, rule, Language.BASH) == []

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
