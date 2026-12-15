import time
from typing import Any, List, Optional

from agent_sec_cli.code_scanner.engine.code_extractor import (
    extract_inline_blocks,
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


def _run_for_language(
    code: str, language: Language, rules: Optional[List[str]]
) -> List[Finding]:
    """Run the rules for *language* on one piece of code."""
    active = load_rules(language)
    if rules is not None:
        enabled = set(rules)
        active = [rule for rule in active if rule.rule_id in enabled]
    return run_regex_rules(code, active, language)


def _merge_findings(findings: List[Finding]) -> List[Finding]:
    """Combine findings for the same rule across inline and outer scans."""
    merged: dict[str, Finding] = {}
    for finding in findings:
        existing = merged.get(finding.rule_id)
        if existing is None:
            merged[finding.rule_id] = finding.model_copy(
                update={"evidence": list(finding.evidence)}
            )
            continue
        evidence = list(existing.evidence)
        for item in finding.evidence:
            if item not in evidence:
                evidence.append(item)
        existing.evidence = evidence
    return list(merged.values())


def _scan_with_inline_blocks(
    code: str,
    blocks: List[Any],
    rules: Optional[List[str]],
) -> List[Finding]:
    """Scan every inline block in its language and the outer shell command.

    Inline payloads are masked in the outer text so Python or nested shell
    text cannot trigger unrelated outer rules, while executed command
    substitutions (``$(...)``, backticks) stay visible to shell rules.
    """
    findings = _run_for_language(
        mask_inline_payloads(code, blocks), Language.BASH, rules
    )
    for block in blocks:
        findings.extend(_run_for_language(block.code, block.language, rules))
    return _merge_findings(findings)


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
        findings: List[Finding] = []
        if language == Language.BASH:
            blocks = extract_inline_blocks(code)
            if blocks:
                findings = _scan_with_inline_blocks(code, blocks, rules)
                inline_languages = {block.language for block in blocks}
                if inline_languages == {Language.PYTHON}:
                    language = Language.PYTHON
                else:
                    language = Language.BASH
            else:
                findings = _run_for_language(code, Language.BASH, rules)
        else:
            findings = _run_for_language(code, language, rules)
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
