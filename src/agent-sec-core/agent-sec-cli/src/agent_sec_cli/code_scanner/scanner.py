import time
from typing import List, Optional, Set, Tuple

from agent_sec_cli.code_scanner.engine.code_extractor import (
    extract_inline_report,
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


def _run_rules(
    code: str,
    language: Language,
    enabled: Optional[Set[str]],
) -> List[Finding]:
    """Run *language*'s rules (optionally narrowed to *enabled*) on *code*."""
    all_rules = load_rules(language)
    if enabled is not None:
        all_rules = [r for r in all_rules if r.rule_id in enabled]
    return run_regex_rules(code, all_rules, language)


def _merge_findings(findings: List[Finding], additional: List[Finding]) -> None:
    """Merge *additional* into *findings*, combining evidence per rule id."""
    by_rule = {f.rule_id: f for f in findings}
    for finding in additional:
        existing = by_rule.get(finding.rule_id)
        if existing is None:
            findings.append(finding)
            by_rule[finding.rule_id] = finding
        else:
            seen = set(existing.evidence)
            existing.evidence.extend(
                item for item in finding.evidence if item not in seen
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

    enabled = set(rules) if rules is not None else None
    scanned_language = language

    try:
        # A Bash command keeps its own Bash scan; every supported inline
        # interpreter payload is additionally scanned as its own language.
        # Aggregating instead of replacing the command keeps findings that an
        # earlier or later wrapper would otherwise hide.
        payloads: List[Tuple[str, Language]] = []
        extraction_incomplete = False
        if language == Language.BASH:
            payloads, extraction_incomplete = extract_inline_report(code)
        scanned_language = payloads[0][1] if payloads else language

        findings: List[Finding] = []
        for payload_code, payload_language in payloads:
            _merge_findings(
                findings, _run_rules(payload_code, payload_language, enabled)
            )
        _merge_findings(findings, _run_rules(code, language, enabled))

        verdict = _compute_verdict(findings)
        summary = _build_summary(findings, scanned_language)
        elapsed = (time.monotonic_ns() - start) // 1_000_000
        return ScanResult(
            ok=True,
            verdict=verdict,
            summary=summary,
            findings=findings,
            language=scanned_language,
            extraction_incomplete=extraction_incomplete,
            elapsed_ms=elapsed,
        )
    except CodeScanError as exc:
        elapsed = (time.monotonic_ns() - start) // 1_000_000
        return _error_result(scanned_language, elapsed, exc)
    except MemoryError:
        elapsed = (time.monotonic_ns() - start) // 1_000_000
        return _error_result(scanned_language, elapsed, ErrEngineResource())
    except Exception:
        elapsed = (time.monotonic_ns() - start) // 1_000_000
        return _error_result(scanned_language, elapsed, CodeScanError())
