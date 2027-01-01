import time
from typing import List, Optional

from agent_sec_cli.code_scanner.engine.code_extractor import (
    extract_all_inline_code,
    mask_inline_payloads,
)
from agent_sec_cli.code_scanner.engine.llm_engine import scan_with_llm
from agent_sec_cli.code_scanner.engine.regex_engine import run_regex_rules
from agent_sec_cli.code_scanner.errors import (
    CodeScanError,
    ErrEngineResource,
    ErrInputEmpty,
)
from agent_sec_cli.code_scanner.models import (
    Finding,
    Language,
    RuleDefinition,
    ScanResult,
    Severity,
    Verdict,
)
from agent_sec_cli.code_scanner.rules.rule_loader import load_rules

_SEVERITY_ORDER = {
    Severity.WARN: 0,
    Severity.DENY: 1,
}


def _compute_verdict(findings: List[Finding]) -> Verdict:
    """Return the verdict based on the highest severity across all findings."""
    if not findings:
        return Verdict.PASS
    max_severity = max(
        findings, key=lambda f: _SEVERITY_ORDER.get(f.severity, 0)
    ).severity
    if max_severity == Severity.DENY:
        return Verdict.DENY
    return Verdict.WARN


def _build_summary(findings: List[Finding], language: Language) -> str:
    """Build a human-readable summary string."""
    if not findings:
        return f"No issues found in {language.value} code"
    rule_ids = [f.rule_id for f in findings]
    return f"Detected {len(findings)} issue(s) in {language.value} code: {', '.join(rule_ids)}"


def _merge_findings(target: List[Finding], source: List[Finding]) -> None:
    """Merge findings by rule id, appending unique evidence in order."""
    for finding in source:
        existing = next(
            (item for item in target if item.rule_id == finding.rule_id), None
        )
        if existing is None:
            target.append(
                Finding(
                    rule_id=finding.rule_id,
                    severity=finding.severity,
                    desc_zh=finding.desc_zh,
                    desc_en=finding.desc_en,
                    evidence=list(finding.evidence),
                )
            )
            continue
        for evidence in finding.evidence:
            if evidence not in existing.evidence:
                existing.evidence.append(evidence)


def _load_enabled_rules(
    language: Language, rules: Optional[List[str]]
) -> List[RuleDefinition]:
    all_rules = load_rules(language)
    if rules is None:
        return all_rules
    enabled = set(rules)
    return [rule for rule in all_rules if rule.rule_id in enabled]


def _error_result(
    language: Language,
    elapsed_ms: int,
    exc: CodeScanError,
) -> ScanResult:
    """Build a ScanResult for an error case."""
    return ScanResult(
        ok=False,
        verdict=Verdict.ERROR,
        summary=f"scan error: {exc.message}",
        findings=[],
        language=language,
        elapsed_ms=elapsed_ms,
    )


def scan(
    code: str,
    language: Language,
    *,
    rules: Optional[List[str]] = None,
    mode: str = "regex",
) -> ScanResult:
    """Scan *code* written in *language* for security issues.

    This is the sole public entry point of the code_scanner module.

    Args:
        code: The source code to scan.
        language: The programming language of the code.
        rules: Optional list of rule_ids to enable. When ``None`` (default),
            all rules for the given language are used.
        mode: Engine mode — ``"regex"`` (default) or ``"llm"``.
    """
    start = time.monotonic_ns()

    if not code or not code.strip():
        return _error_result(language, 0, ErrInputEmpty())

    # LLM mode: delegate to LLM engine, bypass regex rules entirely.
    if isinstance(mode, str) and mode.strip().lower() == "llm":
        return scan_with_llm(code, language)

    try:
        # For bash code, scan every inline interpreter payload and the outer
        # command, masking payloads the outer shell does not expand.
        if language == Language.BASH:
            inline_targets = extract_all_inline_code(code)
            if inline_targets:
                findings: List[Finding] = []
                for snippet, target_language in inline_targets:
                    target_rules = _load_enabled_rules(target_language, rules)
                    _merge_findings(
                        findings,
                        run_regex_rules(snippet, target_rules, target_language),
                    )
                outer_code = mask_inline_payloads(code)
                outer_rules = _load_enabled_rules(Language.BASH, rules)
                _merge_findings(
                    findings,
                    run_regex_rules(outer_code, outer_rules, Language.BASH),
                )
                language = inline_targets[0][1]
            else:
                all_rules = _load_enabled_rules(language, rules)
                findings = run_regex_rules(code, all_rules, language)
        else:
            all_rules = _load_enabled_rules(language, rules)
            findings = run_regex_rules(code, all_rules, language)
        verdict = _compute_verdict(findings)
        summary = _build_summary(findings, language)
        elapsed = (time.monotonic_ns() - start) // 1_000_000
        return ScanResult(
            ok=True,
            verdict=verdict,
            summary=summary,
            findings=findings,
            language=language,
            elapsed_ms=elapsed,
        )
    except CodeScanError as exc:
        elapsed = (time.monotonic_ns() - start) // 1_000_000
        return _error_result(language, elapsed, exc)
    except MemoryError:
        elapsed = (time.monotonic_ns() - start) // 1_000_000
        return _error_result(language, elapsed, ErrEngineResource())
    except Exception:
        elapsed = (time.monotonic_ns() - start) // 1_000_000
        return _error_result(language, elapsed, CodeScanError())
