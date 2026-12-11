from pathlib import Path

import pytest

from agent_sec_cli.code_scanner.errors import (
    ErrRuleRefResolve,
    ErrRuleValidation,
    ErrRuleYamlParse,
)
from agent_sec_cli.code_scanner.models import Language, Severity
from agent_sec_cli.code_scanner.rules import rule_loader
from agent_sec_cli.code_scanner.rules.rule_loader import load_rules


def test_load_bash_rules() -> None:
    """Should load at least one rule for bash."""
    rules = load_rules(Language.BASH)
    assert len(rules) > 0


def test_bash_rule_fields() -> None:
    """Each loaded rule must have all required fields populated."""
    rules = load_rules(Language.BASH)
    for rule in rules:
        assert rule.rule_id
        assert rule.cwe_id
        assert rule.desc_en
        assert rule.desc_zh
        assert rule.regex
        assert isinstance(rule.severity, Severity)


def test_load_python_rules() -> None:
    """Should load Python rules."""
    rules = load_rules(Language.PYTHON)
    assert len(rules) > 0


def test_python_rule_fields() -> None:
    """Each loaded Python rule must have all required fields populated."""
    rules = load_rules(Language.PYTHON)
    for rule in rules:
        assert rule.rule_id
        assert rule.cwe_id
        assert rule.desc_en
        assert rule.desc_zh
        assert rule.regex
        assert isinstance(rule.severity, Severity)


def test_shell_recursive_delete_rule_exists() -> None:
    """The example shell-recursive-delete rule should be loadable."""
    rules = load_rules(Language.BASH)
    rule_ids = {r.rule_id for r in rules}
    assert "shell-recursive-delete" in rule_ids


def _write_bash_rule(tmp_path, name: str, text: str) -> None:
    lang_dir = tmp_path / "bash"
    lang_dir.mkdir(exist_ok=True)
    (lang_dir / name).write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("missing-regex.yaml", "rule_id: x\n"),
        ("list-rule.yaml", "- rule_id: x\n"),
        ("scalar-rule.yaml", "just-a-string\n"),
        ("null-regex.yaml", "rule_id: x\nregex: ~\n"),
        ("numeric-regex.yaml", "rule_id: x\nregex: 42\n"),
    ],
)
def test_malformed_rule_raises_typed_error(
    tmp_path, monkeypatch, name, content
) -> None:
    """Malformed shapes must surface ErrRuleValidation, not raw interpreter errors."""
    _write_bash_rule(tmp_path, name, content)
    monkeypatch.setattr(rule_loader, "_RULES_DIR", tmp_path)
    with pytest.raises(ErrRuleValidation, match=name.removesuffix(".yaml")):
        rule_loader.load_rules(Language.BASH)


def test_empty_rule_file_is_skipped(tmp_path, monkeypatch) -> None:
    """An empty file still yields no rule instead of a validation error."""
    _write_bash_rule(tmp_path, "empty.yaml", "")
    monkeypatch.setattr(rule_loader, "_RULES_DIR", tmp_path)
    assert rule_loader.load_rules(Language.BASH) == []


@pytest.mark.parametrize(
    ("name", "ref_value"),
    [
        ("list-ref.yaml", "[a, b]"),
        ("dict-ref.yaml", "{a: b}"),
        ("int-ref.yaml", "5"),
    ],
)
def test_non_string_shared_ref_raises_ref_error(
    tmp_path, monkeypatch, name, ref_value
) -> None:
    """A non-string target_regexes_ref must raise ErrRuleRefResolve, not TypeError."""
    content = (
        "rule_id: x\ncwe_id: CWE-1\ndesc_en: d\ndesc_zh: d\n"
        f"regex: foo\nseverity: warn\ntarget_regexes_ref: {ref_value}\n"
    )
    _write_bash_rule(tmp_path, name, content)
    monkeypatch.setattr(rule_loader, "_RULES_DIR", tmp_path)
    with pytest.raises(ErrRuleRefResolve, match=name.removesuffix(".yaml")):
        rule_loader.load_rules(Language.BASH)


def test_valid_shared_ref_still_resolves(tmp_path, monkeypatch) -> None:
    """A string reference to a shared definition still populates target_regexes."""
    lang_dir = tmp_path / "bash"
    lang_dir.mkdir()
    (lang_dir / "_shared.yaml").write_text(
        "my_regexes:\n  - foo\n  - bar\n", encoding="utf-8"
    )
    _write_bash_rule(
        tmp_path,
        "ok.yaml",
        "rule_id: x\ncwe_id: CWE-1\ndesc_en: d\ndesc_zh: d\n"
        "regex: foo\nseverity: warn\ntarget_regexes_ref: my_regexes\n",
    )
    monkeypatch.setattr(rule_loader, "_RULES_DIR", tmp_path)
    rules = rule_loader.load_rules(Language.BASH)
    assert len(rules) == 1
    assert rules[0].target_regexes == ["foo", "bar"]


def test_invalid_shared_yaml_raises_parse_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Malformed _shared.yaml must raise ErrRuleYamlParse, not raw yaml.YAMLError."""
    _write_bash_rule(tmp_path, "_shared.yaml", "invalid: [unclosed\n")
    _write_bash_rule(
        tmp_path,
        "demo.yaml",
        (
            "rule_id: demo-rule\n"
            "cwe_id: CWE-78\n"
            "desc_en: demo\n"
            "desc_zh: 示例\n"
            "regex: foo\n"
            "severity: deny\n"
        ),
    )
    monkeypatch.setattr(rule_loader, "_RULES_DIR", tmp_path)
    with pytest.raises(ErrRuleYamlParse) as exc_info:
        load_rules(Language.BASH)
    assert "_shared" in exc_info.value.message
