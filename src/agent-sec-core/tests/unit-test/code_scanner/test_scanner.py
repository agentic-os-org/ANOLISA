from unittest.mock import patch

import pytest
from agent_sec_cli.code_scanner.errors import (
    ErrRegexCompile,
    ErrRuleFileNotFound,
    ErrRuleRefResolve,
    ErrRuleValidation,
    ErrRuleYamlParse,
)
from agent_sec_cli.code_scanner.models import (
    Finding,
    Language,
    Severity,
    Verdict,
)
from agent_sec_cli.code_scanner.scanner import scan


def test_scan_detection(scan_test_case: tuple) -> None:
    """Parametrised four-tuple test: (code, language, rule_id, expected_count)."""
    code, language, rule_id, expected_count = scan_test_case
    result = scan(code, language, rules=[rule_id])
    assert result.ok is True
    assert len(result.findings) == expected_count, (
        f"Expected {expected_count} finding(s) for rule '{rule_id}' on: {code!r}, "
        f"got {len(result.findings)}: {[f.rule_id for f in result.findings]}"
    )


def test_scan_pass_verdict() -> None:
    """When no rule matches, verdict should be PASS."""
    result = scan("echo hello", Language.BASH)
    assert result.ok is True
    assert result.verdict == Verdict.PASS
    assert result.findings == []


def test_scan_warn_verdict() -> None:
    """A matching warn-severity rule should produce WARN verdict."""
    result = scan("rm -rf /tmp/test", Language.BASH)
    assert result.ok is True
    assert result.verdict == Verdict.WARN
    assert len(result.findings) > 0
    assert all(f.severity.value == "warn" for f in result.findings)


def test_scan_result_schema_fields() -> None:
    """ScanResult must expose all required fields."""
    result = scan("ls -la", Language.BASH)
    assert result.language == Language.BASH
    assert isinstance(result.elapsed_ms, int)
    assert result.elapsed_ms >= 0


def test_scan_evidence_is_list() -> None:
    """evidence field must be a list of strings."""
    result = scan("rm -rf /a && rm -r /b", Language.BASH)
    assert result.ok is True
    for finding in result.findings:
        assert isinstance(finding.evidence, list)
        assert len(finding.evidence) >= 1
        assert all(isinstance(e, str) for e in finding.evidence)


def test_scan_unknown_language_no_rules() -> None:
    """Scanning with a language that has no rule files still returns ok=True, PASS."""
    result = scan("print('hello')", Language.PYTHON)
    assert result.ok is True
    assert result.verdict == Verdict.PASS
    assert result.findings == []


# -- Error handling tests --


def test_scan_empty_code_returns_error() -> None:
    """Empty input should return ERROR verdict with ErrInputEmpty message."""
    result = scan("", Language.BASH)
    assert result.ok is False
    assert result.verdict == Verdict.ERROR
    assert result.summary == "scan error: empty input code"


def test_scan_whitespace_only_returns_error() -> None:
    """Whitespace-only input should return ERROR verdict."""
    result = scan("   \n\t  ", Language.BASH)
    assert result.ok is False
    assert result.verdict == Verdict.ERROR
    assert result.summary == "scan error: empty input code"


@patch("agent_sec_cli.code_scanner.scanner.load_rules")
def test_scan_rule_file_not_found(mock_load: object) -> None:
    mock_load.side_effect = ErrRuleFileNotFound("/missing/path")  # type: ignore[attr-defined]
    result = scan("echo hello", Language.BASH)
    assert result.ok is False
    assert result.verdict == Verdict.ERROR
    assert "rule file not found" in result.summary


@patch("agent_sec_cli.code_scanner.scanner.load_rules")
def test_scan_rule_yaml_parse_error(mock_load: object) -> None:
    mock_load.side_effect = ErrRuleYamlParse()  # type: ignore[attr-defined]
    result = scan("echo hello", Language.BASH)
    assert result.ok is False
    assert result.verdict == Verdict.ERROR
    assert "rule file YAML parse error" in result.summary


@patch("agent_sec_cli.code_scanner.scanner.run_regex_rules")
@patch("agent_sec_cli.code_scanner.scanner.load_rules", return_value=[])
def test_scan_regex_compile_error(mock_load: object, mock_run: object) -> None:
    mock_run.side_effect = ErrRegexCompile("bad pattern")  # type: ignore[attr-defined]
    result = scan("echo hello", Language.BASH)
    assert result.ok is False
    assert result.verdict == Verdict.ERROR
    assert "regex compile failed" in result.summary


@patch("agent_sec_cli.code_scanner.scanner.load_rules")
def test_scan_memory_error(mock_load: object) -> None:
    mock_load.side_effect = MemoryError()  # type: ignore[attr-defined]
    result = scan("echo hello", Language.BASH)
    assert result.ok is False
    assert result.verdict == Verdict.ERROR
    assert result.summary == "scan error: engine resource exhausted"


@patch("agent_sec_cli.code_scanner.scanner.load_rules")
def test_scan_unexpected_exception(mock_load: object) -> None:
    mock_load.side_effect = RuntimeError("boom")  # type: ignore[attr-defined]
    result = scan("echo hello", Language.BASH)
    assert result.ok is False
    assert result.verdict == Verdict.ERROR
    assert result.summary == "scan error: internal error"


def test_scan_normal_no_error_summary() -> None:
    """Normal scan should not have 'scan error' in summary."""
    result = scan("echo hello", Language.BASH)
    assert result.ok is True
    assert "scan error" not in result.summary


# -- Language extraction / auto-switch tests --


def test_scan_inline_python_switches_language() -> None:
    """bash input containing `python3 -c "..."` should switch to Python rules."""
    result = scan('python3 -c "pickle.loads(data)"', Language.BASH)
    assert result.ok is True
    assert result.language == Language.PYTHON
    matched = [f for f in result.findings if f.rule_id == "py-unsafe-deserialization"]
    assert len(matched) == 1


def test_scan_inline_bash_keeps_language() -> None:
    """bash input containing `bash -c "..."` should stay on Bash rules."""
    result = scan('bash -c "rm -rf /tmp"', Language.BASH)
    assert result.ok is True
    assert result.language == Language.BASH
    matched = [f for f in result.findings if f.rule_id == "shell-recursive-delete"]
    assert len(matched) == 1


def test_scan_inline_python_no_bash_rules() -> None:
    """The Python payload is scanned as Python, not as Bash.

    The complete original Bash command is additionally scanned as Bash, but a
    plain `python3 -c "..."` line carries no shell-rule evidence, so no
    shell-* finding is expected from either pass.
    """
    result = scan("python3 -c \"exec(base64.b64decode('cHJpbnQ='))\"", Language.BASH)
    assert result.ok is True
    assert result.language == Language.PYTHON
    # Should trigger py-obfuscation, NOT any shell-* rule
    bash_findings = [f for f in result.findings if f.rule_id.startswith("shell-")]
    assert bash_findings == [], f"Unexpected bash findings: {bash_findings}"
    py_findings = [f for f in result.findings if f.rule_id == "py-obfuscation"]
    assert len(py_findings) == 1


def test_scan_inline_uv_run_python_switches() -> None:
    """uv run prefix should not prevent language detection."""
    result = scan("uv run python3 -c \"pty.spawn('/bin/sh')\"", Language.BASH)
    assert result.ok is True
    assert result.language == Language.PYTHON
    matched = [f for f in result.findings if f.rule_id == "py-reverse-shell"]
    assert len(matched) == 1


def test_scan_no_inline_keeps_bash() -> None:
    """Plain bash code without -c pattern should stay on Bash."""
    result = scan("rm -rf /tmp/test", Language.BASH)
    assert result.ok is True
    assert result.language == Language.BASH
    assert any(f.rule_id.startswith("shell-") for f in result.findings)


def test_scan_python_input_no_extraction() -> None:
    """Language=PYTHON input should NOT trigger inline extraction at all."""
    result = scan('bash -c "rm -rf /"', Language.PYTHON)
    assert result.ok is True
    # extraction only runs for BASH input; Python input stays as-is
    assert result.language == Language.PYTHON
    # No Python rules should match raw bash text
    assert result.findings == []


def test_scan_path_operand_preserves_outer_bash_finding() -> None:
    """A path operand must not replace the command or hide its Bash finding."""
    result = scan('rm -rf -- /tmp/python3 -c "print(1)"', Language.BASH)
    assert result.ok is True
    assert result.verdict == Verdict.WARN
    assert [f.rule_id for f in result.findings] == ["shell-recursive-delete"]


def test_scan_inline_payload_keeps_outer_bash_finding() -> None:
    """The outer Bash scan survives a recognised inline payload."""
    result = scan('rm -rf /tmp/x && /usr/bin/python3 -c "print(1)"', Language.BASH)
    assert result.ok is True
    shell = [f for f in result.findings if f.rule_id == "shell-recursive-delete"]
    assert len(shell) == 1


def test_scan_mixed_call_keeps_later_python_finding() -> None:
    """An earlier path-qualified call must not hide a later Python payload."""
    for code in (
        '/bin/bash -c "echo hi"; python3 -c "pickle.loads(data)"',
        '/bin/bash -c "echo hi"; /usr/bin/python3 -c "pickle.loads(data)"',
    ):
        result = scan(code, Language.BASH)
        assert result.ok is True
        assert result.verdict == Verdict.WARN
        # The reported language stays that of the first payload (here the
        # earlier Bash call); aggregated findings may cover several languages.
        assert result.language == Language.BASH
        matched = [
            f for f in result.findings if f.rule_id == "py-unsafe-deserialization"
        ]
        assert len(matched) == 1, f"{code}: {[f.rule_id for f in result.findings]}"
        narrowed = scan(code, Language.BASH, rules=["py-unsafe-deserialization"])
        assert narrowed.ok is True
        assert [f.rule_id for f in narrowed.findings] == ["py-unsafe-deserialization"]


@pytest.mark.parametrize(
    "code",
    [
        'if true; then /usr/bin/python3 -c "pickle.loads(data)"; fi',
        'sudo -u root /usr/bin/python3 -c "pickle.loads(data)"',
        'if false; then :; else /usr/bin/python3 -c "pickle.loads(data)"; fi',
        'true && /usr/bin/python3 -c "pickle.loads(data)"',
        'false || /usr/bin/python3 -c "pickle.loads(data)"',
        'case x in a) /usr/bin/python3 -c "pickle.loads(data)" ;; esac',
        "env -u FOO /usr/bin/python3 -c 'pickle.loads(data)'",
        "command /usr/bin/python3 -c 'pickle.loads(data)'",
        "sudo -k /usr/bin/python3 -c 'pickle.loads(data)'",
        "sudo -K /usr/bin/python3 -c 'pickle.loads(data)'",
        "sudo --reset-timestamp /usr/bin/python3 -c 'pickle.loads(data)'",
        "sudo --remove-timestamp /usr/bin/python3 -c 'pickle.loads(data)'",
        "sudo --no-update /usr/bin/python3 -c 'pickle.loads(data)'",
        "sudo FOO=bar /usr/bin/python3 -c 'pickle.loads(data)'",
        "sudo -- FOO=bar /usr/bin/python3 -c 'pickle.loads(data)'",
        "env -- FOO=bar /usr/bin/python3 -c 'pickle.loads(data)'",
        "/usr/bin/python3 -c 'pickle.loads(data)' # don't run",
        "echo hi # comment\n/usr/bin/python3 -c 'pickle.loads(data)'",
    ],
)
def test_scan_valid_command_positions_keep_python_finding(code: str) -> None:
    """Control-flow bodies, branches and wrapper option values execute."""
    result = scan(code, Language.BASH)
    assert result.ok is True
    assert result.verdict == Verdict.WARN
    matched = [f for f in result.findings if f.rule_id == "py-unsafe-deserialization"]
    assert len(matched) == 1, f"{code}: {[f.rule_id for f in result.findings]}"


@pytest.mark.parametrize(
    "code",
    [
        'sudo -l /usr/bin/python3 -c "pickle.loads(data)"',
        'sudo -l python3 -c "pickle.loads(data)"',
        'sudo --help python3 -c "pickle.loads(data)"',
        'sudo -v /usr/bin/python3 -c "pickle.loads(data)"',
        'sudo --validate /usr/bin/python3 -c "pickle.loads(data)"',
        'command -v python3 -c "pickle.loads(data)"',
        "sudo -k",
        "sudo -K",
    ],
)
def test_scan_query_modes_do_not_reach_rule_packs(code: str) -> None:
    """A query wrapper prints its operands; it never executes them, so the
    inner Python text must not be scanned as Python. An option-only sudo
    invocation has no command to execute either."""
    result = scan(code, Language.BASH, rules=["py-unsafe-deserialization"])
    assert result.ok is True
    assert result.findings == [], f"{code}: {[f.rule_id for f in result.findings]}"


def test_scan_surfaces_incomplete_extraction() -> None:
    """An unparsable tail is reported without discarding completed findings."""
    complete = scan("/usr/bin/python3 -c 'pickle.loads(data)'", Language.BASH)
    assert complete.extraction_incomplete is False
    result = scan(
        "/usr/bin/python3 -c 'pickle.loads(data)'; "
        "/usr/bin/python3 -c 'pickle.loads(data)",
        Language.BASH,
    )
    assert result.ok is True
    assert result.verdict == Verdict.WARN
    assert result.extraction_incomplete is True
    matched = [f for f in result.findings if f.rule_id == "py-unsafe-deserialization"]
    assert len(matched) == 1
    assert scan("pickle.loads(data)", Language.PYTHON).extraction_incomplete is False


def test_scan_parameter_expansion_keeps_python_finding() -> None:
    """A `${#...}` length expansion is not a comment; the call after it runs."""
    for code in (
        "echo ${#HOME}; /usr/bin/python3 -c 'pickle.loads(data)'",
        "echo ${#HOME}; python3 -c 'pickle.loads(data)'",
    ):
        result = scan(code, Language.BASH)
        assert result.ok is True
        assert result.verdict == Verdict.WARN
        assert result.extraction_incomplete is False
        matched = [
            f for f in result.findings if f.rule_id == "py-unsafe-deserialization"
        ]
        assert len(matched) == 1, f"{code}: {[f.rule_id for f in result.findings]}"


def test_scan_comment_quote_does_not_swallow_next_line_call() -> None:
    """An unmatched quote inside a comment must not consume the next call."""
    for code in (
        "# python3 -c '\npython3 -c 'pickle.loads(data)'",
        "# /usr/bin/python3 -c '\n/usr/bin/python3 -c 'pickle.loads(data)'",
    ):
        result = scan(code, Language.BASH)
        assert result.ok is True
        assert result.verdict == Verdict.WARN
        assert result.extraction_incomplete is False
        matched = [
            f for f in result.findings if f.rule_id == "py-unsafe-deserialization"
        ]
        assert len(matched) == 1, f"{code}: {[f.rule_id for f in result.findings]}"


def test_scan_quoted_expansion_keeps_python_finding() -> None:
    """Quoted braces and ``#`` inside ``${...}`` are literal; the call runs."""
    for code in (
        "echo ${VAR:-\"{\"}; /usr/bin/python3 -c 'pickle.loads(data)'",
        "echo ${VAR:-\"{\"}; python3 -c 'pickle.loads(data)'",
        "echo ${VAR:-\"}\"}; /usr/bin/python3 -c 'pickle.loads(data)'",
        "echo ${VAR:-\"}\"}; python3 -c 'pickle.loads(data)'",
        "echo ${V:-'} # note'}; python3 -c 'pickle.loads(data)'",
        "echo ${V:-'} # note'}; /usr/bin/python3 -c 'pickle.loads(data)'",
    ):
        result = scan(code, Language.BASH)
        assert result.ok is True
        assert result.verdict == Verdict.WARN
        assert result.extraction_incomplete is False
        matched = [
            f for f in result.findings if f.rule_id == "py-unsafe-deserialization"
        ]
        assert len(matched) == 1, f"{code}: {[f.rule_id for f in result.findings]}"


def test_scan_expansion_command_substitution_keeps_python_finding() -> None:
    """A ``$(...)`` inside an expansion word remains an executable position."""
    for code in (
        "unset V; echo ${V:-$(/usr/bin/python3 -c 'pickle.loads(data)')}",
        "unset V; echo ${V:=$(/usr/bin/python3 -c 'pickle.loads(data)')}",
    ):
        result = scan(code, Language.BASH)
        assert result.ok is True
        assert result.verdict == Verdict.WARN
        assert result.extraction_incomplete is False
        matched = [
            f for f in result.findings if f.rule_id == "py-unsafe-deserialization"
        ]
        assert len(matched) == 1, f"{code}: {[f.rule_id for f in result.findings]}"


def test_scan_substitution_comment_quote_keeps_python_finding() -> None:
    """A quote inside a ``$(...)`` comment stays local; the call after the
    closing ``)`` still runs and is scanned."""
    for code in (
        "unset V; echo ${V:-$(echo hi # don't\n)}; "
        "/usr/bin/python3 -c 'pickle.loads(data)'",
        "unset V; echo ${V:-$(echo hi # don't\n)}; python3 -c 'pickle.loads(data)'",
        'unset V; echo ${V:-$(echo hi # "quote\n)}; '
        "/usr/bin/python3 -c 'pickle.loads(data)'",
        "unset V; echo ${V:=$(echo hi # \"quote\n)}; python3 -c 'pickle.loads(data)'",
    ):
        result = scan(code, Language.BASH)
        assert result.ok is True
        assert result.verdict == Verdict.WARN
        assert result.extraction_incomplete is False
        matched = [
            f for f in result.findings if f.rule_id == "py-unsafe-deserialization"
        ]
        assert len(matched) == 1, f"{code}: {[f.rule_id for f in result.findings]}"


def test_scan_literal_expansion_parenthesis_has_no_invocation() -> None:
    """Literal parentheses in an expansion word are not a substitution, so an
    interpreter spelled inside them produces no finding even when its payload
    matches a rule."""
    for code in (
        "echo ${V:-(/usr/bin/python3 -c 'pickle.loads(data)')}",
        'echo ${V:-(python3 -c "pickle.loads(data)")}',
    ):
        result = scan(code, Language.BASH)
        assert result.ok is True
        assert result.extraction_incomplete is False
        matched = [
            f for f in result.findings if f.rule_id == "py-unsafe-deserialization"
        ]
        assert matched == [], f"{code}: {[f.rule_id for f in result.findings]}"


def test_scan_nested_substitution_and_subshell_keep_python_finding() -> None:
    """A nested ``$(...)`` or a subshell inside a substitution body keeps the
    enclosed interpreter call, so its payload still reaches the rule pack."""
    for code in (
        "unset V; echo ${V:-$(echo $(/usr/bin/python3 -c " "'pickle.loads(data)'))}",
        "unset V; echo ${V:-$( (/usr/bin/python3 -c 'pickle.loads(data)') )}",
    ):
        result = scan(code, Language.BASH)
        assert result.ok is True
        assert result.verdict == Verdict.WARN
        assert result.extraction_incomplete is False
        matched = [
            f for f in result.findings if f.rule_id == "py-unsafe-deserialization"
        ]
        assert len(matched) == 1, f"{code}: {[f.rule_id for f in result.findings]}"


def test_scan_operator_adjacent_and_arithmetic_groups_keep_python_finding() -> None:
    """A grouping parenthesis without its own executable context must not let
    its closer end the enclosing substitution, so the later call is scanned."""
    for code in (
        "unset V; echo ${V:-$(if(true); then /usr/bin/python3 -c "
        "'pickle.loads(data)'; fi)}",
        "unset V; echo ${V:-$(echo $((1+(2))); "
        "/usr/bin/python3 -c 'pickle.loads(data)')}",
    ):
        result = scan(code, Language.BASH)
        assert result.ok is True
        assert result.verdict == Verdict.WARN
        assert result.extraction_incomplete is False
        matched = [
            f for f in result.findings if f.rule_id == "py-unsafe-deserialization"
        ]
        assert len(matched) == 1, f"{code}: {[f.rule_id for f in result.findings]}"


def test_scan_expansion_hash_inside_substitution_keeps_python_finding() -> None:
    """A ``#`` inside a ``${...}`` word nested in a substitution is data, not
    a comment, so the call after the substitution still runs and is scanned."""
    for code in (
        "unset V W; echo ${V:-$(echo ${W:- # marker})}; "
        "/usr/bin/python3 -c 'pickle.loads(data)'",
        "unset V W; echo ${V:-$(echo ${W:- # marker})}; "
        "python3 -c 'pickle.loads(data)'",
    ):
        result = scan(code, Language.BASH)
        assert result.ok is True
        assert result.verdict == Verdict.WARN
        assert result.extraction_incomplete is False
        matched = [
            f for f in result.findings if f.rule_id == "py-unsafe-deserialization"
        ]
        assert len(matched) == 1, f"{code}: {[f.rule_id for f in result.findings]}"


def test_scan_plain_path_interpreter_accepts_literal_characters() -> None:
    """``@`` and non-ASCII directory names are literal pathname characters,
    so such interpreter paths are still recognized and scanned."""
    for code in (
        "/opt/venv@3/bin/python3 -c 'pickle.loads(data)'",
        "/home/用户/python3 -c 'pickle.loads(data)'",
    ):
        result = scan(code, Language.BASH)
        assert result.ok is True
        assert result.verdict == Verdict.WARN
        assert result.extraction_incomplete is False
        matched = [
            f for f in result.findings if f.rule_id == "py-unsafe-deserialization"
        ]
        assert len(matched) == 1, f"{code}: {[f.rule_id for f in result.findings]}"


# -- DENY verdict path (no real DENY-severity rules exist yet) --


@patch("agent_sec_cli.code_scanner.scanner.run_regex_rules")
@patch("agent_sec_cli.code_scanner.scanner.load_rules", return_value=[])
def test_scan_deny_verdict(mock_load: object, mock_run: object) -> None:
    """A DENY-severity finding should produce verdict=DENY."""
    mock_run.return_value = [  # type: ignore[attr-defined]
        Finding(
            rule_id="test-deny-rule",
            severity=Severity.DENY,
            desc_en="test deny",
            desc_zh="测试拒绝",
            evidence=["evil code"],
        )
    ]
    result = scan("evil code", Language.BASH)
    assert result.ok is True
    assert result.verdict == Verdict.DENY


@patch("agent_sec_cli.code_scanner.scanner.run_regex_rules")
@patch("agent_sec_cli.code_scanner.scanner.load_rules", return_value=[])
def test_scan_mixed_severity_verdict(mock_load: object, mock_run: object) -> None:
    """Mixed WARN + DENY findings should produce verdict=DENY (highest severity wins)."""
    mock_run.return_value = [  # type: ignore[attr-defined]
        Finding(
            rule_id="warn-rule",
            severity=Severity.WARN,
            desc_en="test warn",
            desc_zh="测试警告",
            evidence=["warn evidence"],
        ),
        Finding(
            rule_id="deny-rule",
            severity=Severity.DENY,
            desc_en="test deny",
            desc_zh="测试拒绝",
            evidence=["deny evidence"],
        ),
    ]
    result = scan("evil code", Language.BASH)
    assert result.ok is True
    assert result.verdict == Verdict.DENY
    assert len(result.findings) == 2


# -- Missing error type tests --


@patch("agent_sec_cli.code_scanner.scanner.load_rules")
def test_scan_rule_validation_error(mock_load: object) -> None:
    """ErrRuleValidation should produce ERROR verdict."""
    mock_load.side_effect = ErrRuleValidation("bad-rule")  # type: ignore[attr-defined]
    result = scan("echo hello", Language.BASH)
    assert result.ok is False
    assert result.verdict == Verdict.ERROR
    assert "rule validation failed" in result.summary


@patch("agent_sec_cli.code_scanner.scanner.load_rules")
def test_scan_rule_ref_resolve_error(mock_load: object) -> None:
    """ErrRuleRefResolve should produce ERROR verdict."""
    mock_load.side_effect = ErrRuleRefResolve("missing-ref")  # type: ignore[attr-defined]
    result = scan("echo hello", Language.BASH)
    assert result.ok is False
    assert result.verdict == Verdict.ERROR
    assert "rule reference resolve failed" in result.summary


def test_scan_near_miss_option_cluster_stays_linear() -> None:
    """Overlapping option splits would backtrack quadratically on this input."""
    code = f"bash -{'c' * 100_000} x\nrm -rf /tmp/fixture\n"
    result = scan(
        code,
        Language.BASH,
        rules=["shell-download-exec", "shell-recursive-delete"],
    )
    assert result.ok is True
    assert result.elapsed_ms < 5_000
    findings = {finding.rule_id for finding in result.findings}
    assert "shell-download-exec" not in findings
    assert "shell-recursive-delete" in findings


def test_scan_leading_whitespace_runs_stay_linear() -> None:
    """Long leading space/tab runs must stay linear and preserve findings."""
    for prefix in (" " * 1_000, "\t" * 1_000, " " * 10_000, "\t" * 10_000):
        benign = scan(f"{prefix}echo hi", Language.BASH)
        assert benign.ok is True
        assert benign.verdict == Verdict.PASS
        assert benign.findings == []
        assert benign.elapsed_ms < 2_000

        for command, expected_rule in (
            ("rm -rf /", "shell-recursive-delete"),
            ("cat /etc/shadow", "shell-read-sensitive-file"),
            ("systemctl enable demo.service", "shell-persistence"),
        ):
            result = scan(f"{prefix}{command}", Language.BASH)
            assert result.ok is True
            assert result.verdict == Verdict.WARN
            assert expected_rule in {finding.rule_id for finding in result.findings}
            assert result.elapsed_ms < 2_000

        commented = scan(f"{prefix}# systemctl enable demo.service", Language.BASH)
        assert commented.ok is True
        assert commented.verdict == Verdict.PASS
        assert commented.findings == []


def test_scan_with_long_uv_options_still_checks_bash() -> None:
    flags = "--with=pkg " * 2_000
    result = scan(f"rm -rf /tmp/fixture # uv run {flags}script.py", Language.BASH)

    assert result.ok is True
    assert result.language == Language.BASH
    assert result.elapsed_ms < 1_000
    assert "shell-recursive-delete" in {finding.rule_id for finding in result.findings}


def test_scan_with_long_unclosed_inline_body_still_checks_bash() -> None:
    body = "print(1) " * 5_000
    result = scan(f'rm -rf /tmp/fixture # python3 -c "{body}', Language.BASH)

    assert result.ok is True
    assert result.language == Language.BASH
    assert result.elapsed_ms < 1_000
    assert "shell-recursive-delete" in {finding.rule_id for finding in result.findings}


def test_scan_python_wrapper_clean_source_passes() -> None:
    """The wrapper is scanned as Python and leaves no finding behind."""
    result = scan("python3 -c 'print(1)'", Language.BASH)
    assert result.ok is True
    assert result.language == Language.PYTHON
    assert result.verdict == Verdict.PASS
    assert result.findings == []


# -- Engine-mode dispatch (issue #6038) --


@patch("agent_sec_cli.code_scanner.scanner.scan_with_llm")
def test_scan_llm_mode_case_and_whitespace_insensitive(mock_scan_with_llm) -> None:
    """Any case/whitespace variant of "llm" must select the LLM engine."""
    mock_scan_with_llm.return_value = "llm-result"
    for mode in ("llm", "LLM", "Llm", " llm ", "\tLLM\n"):
        mock_scan_with_llm.reset_mock()
        result = scan("echo hello", Language.BASH, mode=mode)
        assert result == "llm-result", mode
        mock_scan_with_llm.assert_called_once_with("echo hello", Language.BASH)


@patch("agent_sec_cli.code_scanner.scanner.scan_with_llm")
def test_scan_regex_mode_does_not_use_llm(mock_scan_with_llm) -> None:
    """The default regex engine must not delegate to the LLM engine."""
    result = scan("echo hello", Language.BASH)
    assert result.ok is True
    mock_scan_with_llm.assert_not_called()
