import pytest
from agent_sec_cli.code_scanner.errors import ErrRuleValidation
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
