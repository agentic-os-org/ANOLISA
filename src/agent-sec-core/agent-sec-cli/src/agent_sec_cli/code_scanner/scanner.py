import time
from typing import List, Optional

from agent_sec_cli.code_scanner.engine.code_extractor import (
    build_executable_mask,
    extract_all_inline_code,
    scan_backtick,
    scan_command_substitution,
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
_MAX_INLINE_DEPTH = 4


def _unescape_dquote_payload(payload: str) -> str:
    """Apply POSIX double-quote backslash unescaping for nested ``bash -c``."""
    chars: list[str] = []
    i = 0
    length = len(payload)
    while i < length:
        ch = payload[i]
        if ch == "\\" and i + 1 < length and payload[i + 1] in '$`"\\\n':
            if payload[i + 1] != "\n":
                chars.append(payload[i + 1])
            i += 2
            continue
        chars.append(ch)
        i += 1
    return "".join(chars)


def _scan_bash_with_inline(
    code: str,
    rules: Optional[List[str]],
    rule_cache: dict[Language, list[RuleDefinition]],
    findings: List[Finding],
    depth: int = 0,
    by_rule_id: Optional[dict[str, Finding]] = None,
    seen_evidence: Optional[dict[str, set[str]]] = None,
) -> Language:
    """Scan Bash *code* and inline interpreter snippets (depth <= _MAX_INLINE_DEPTH)."""
    if by_rule_id is None:
        by_rule_id = {finding.rule_id: finding for finding in findings}
    if seen_evidence is None:
        seen_evidence = {finding.rule_id: set(finding.evidence) for finding in findings}

    inline_matches = extract_all_inline_code(code)
    if not inline_matches:
        all_rules = _load_filtered_rules(Language.BASH, rules, rule_cache)
        _merge_findings(
            findings,
            run_regex_rules(code, all_rules, Language.BASH),
            by_rule_id=by_rule_id,
            seen_evidence=seen_evidence,
        )
        return Language.BASH

    for snippet, snippet_language, span in inline_matches:
        is_dquoted = span[0] > 0 and code[span[0] - 1] == '"'
        if snippet_language == Language.BASH:
            candidate = _unescape_dquote_payload(snippet) if is_dquoted else snippet
            if depth < _MAX_INLINE_DEPTH:
                _scan_bash_with_inline(
                    candidate,
                    rules,
                    rule_cache,
                    findings,
                    depth + 1,
                    by_rule_id=by_rule_id,
                    seen_evidence=seen_evidence,
                )
                continue
            snippet_rules = _load_filtered_rules(Language.BASH, rules, rule_cache)
            _merge_findings(
                findings,
                run_regex_rules(candidate, snippet_rules, Language.BASH),
                by_rule_id=by_rule_id,
                seen_evidence=seen_evidence,
            )
            continue
        snippet_rules = _load_filtered_rules(snippet_language, rules, rule_cache)
        _merge_findings(
            findings,
            run_regex_rules(snippet, snippet_rules, snippet_language),
            by_rule_id=by_rule_id,
            seen_evidence=seen_evidence,
        )
        if is_dquoted and depth < _MAX_INLINE_DEPTH:
            subs = _extract_command_substitutions(snippet)
            if subs:
                _scan_bash_with_inline(
                    subs,
                    rules,
                    rule_cache,
                    findings,
                    depth + 1,
                    by_rule_id=by_rule_id,
                    seen_evidence=seen_evidence,
                )
    masked_outer = _mask_spans(
        code,
        [span for _, _, span in inline_matches],
        snippets=[snippet for snippet, _, _ in inline_matches],
    )
    outer_rules = _load_filtered_rules(Language.BASH, rules, rule_cache)
    _merge_findings(
        findings,
        run_regex_rules(masked_outer, outer_rules, Language.BASH),
        by_rule_id=by_rule_id,
        seen_evidence=seen_evidence,
    )
    return inline_matches[0][1]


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
    finding_langs: list[str] = []
    for f in findings:
        if f.language is not None and f.language.value not in finding_langs:
            finding_langs.append(f.language.value)
    lang_label = "+".join(finding_langs) if finding_langs else language.value
    return (
        f"Detected {len(findings)} issue(s) in {lang_label} code: {', '.join(rule_ids)}"
    )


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


def _extract_command_substitutions(payload: str) -> str:
    """Return Bash command-substitution segments (``$(...)`` and `` `...` ``) from *payload*."""
    kept: list[str] = []
    i = 0
    length = len(payload)
    while i < length:
        if payload[i] == "\\" and i + 1 < length:
            i += 2
            continue
        if payload[i : i + 2] == "$(":
            end = scan_command_substitution(payload, i)
            kept.append(payload[i:end])
            i = end
            continue
        if payload[i] == "`":
            end = scan_backtick(payload, i)
            kept.append(payload[i:end])
            i = end
            continue
        i += 1
    return " ".join(kept)


def _mask_spans(
    text: str,
    spans: list[tuple[int, int]],
    *,
    snippets: list[str] | None = None,
) -> str:
    """Mask each ``(start, end)`` payload slice in *text*.

    For double-quoted payloads (preceded by ``"``), Bash still evaluates
    command substitutions (``$(...)`` and `` `...` ``) before invoking the
    interpreter, so those segments are preserved for outer Bash scanning.
    """
    if not spans:
        return text
    exec_mask = build_executable_mask(text)
    parts: list[str] = []
    cursor = 0
    length = len(text)
    if snippets is not None and len(snippets) == len(spans):
        entries: list[tuple[tuple[int, int], str | None]] = sorted(
            zip(spans, snippets), key=lambda item: item[0]
        )
    else:
        entries = [(span, None) for span in sorted(spans)]
    for (start, end), snippet in entries:
        if (
            start < cursor
            or start <= 0
            or end < start
            or end > length
            or text[start - 1] not in ('"', "'")
            or not exec_mask[start - 1]
        ):
            continue
        if start > cursor:
            parts.append(text[cursor:start])
        if text[start - 1] == '"':
            payload = snippet if snippet is not None else text[start:end]
            subs = _extract_command_substitutions(payload)
            if subs:
                parts.append(subs)
        cursor = end
    if cursor < length:
        parts.append(text[cursor:])
    return "".join(parts)


def _merge_findings(
    target: list[Finding],
    additional: list[Finding],
    by_rule_id: Optional[dict[str, Finding]] = None,
    seen_evidence: Optional[dict[str, set[str]]] = None,
) -> None:
    """Merge *additional* findings into *target*, deduplicating rule IDs and evidence."""
    if by_rule_id is None:
        by_rule_id = {finding.rule_id: finding for finding in target}
    if seen_evidence is None:
        seen_evidence = {}
    for finding in additional:
        existing = by_rule_id.get(finding.rule_id)
        if existing is None:
            copied = Finding(
                rule_id=finding.rule_id,
                severity=finding.severity,
                desc_zh=finding.desc_zh,
                desc_en=finding.desc_en,
                evidence=list(finding.evidence),
                language=finding.language,
            )
            target.append(copied)
            by_rule_id[copied.rule_id] = copied
            seen_evidence[copied.rule_id] = set(copied.evidence)
        else:
            if _SEVERITY_ORDER.get(finding.severity, 0) > _SEVERITY_ORDER.get(
                existing.severity, 0
            ):
                existing.severity = finding.severity
            if existing.language is None and finding.language is not None:
                existing.language = finding.language
            seen = seen_evidence.get(finding.rule_id)
            if seen is None:
                seen = set(existing.evidence)
                seen_evidence[finding.rule_id] = seen
            for item in finding.evidence:
                if item not in seen:
                    existing.evidence.append(item)
                    seen.add(item)


def _load_filtered_rules(
    language: Language,
    rules: Optional[List[str]],
    cache: dict[Language, list[RuleDefinition]],
) -> list[RuleDefinition]:
    """Load and optionally filter rules for *language*, caching per scan call."""
    if language not in cache:
        loaded = load_rules(language)
        if rules is not None:
            enabled = set(rules)
            loaded = [r for r in loaded if r.rule_id in enabled]
        cache[language] = loaded
    return cache[language]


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
        rule_cache: dict[Language, list[RuleDefinition]] = {}
        findings: List[Finding] = []
        if language == Language.BASH:
            # Report the first extracted interpreter's language for compatibility,
            # while scanning every extracted snippet AND the masked outer Bash.
            by_rule_id: dict[str, Finding] = {}
            seen_evidence: dict[str, set[str]] = {}
            language = _scan_bash_with_inline(
                code,
                rules,
                rule_cache,
                findings,
                by_rule_id=by_rule_id,
                seen_evidence=seen_evidence,
            )
        else:
            all_rules = _load_filtered_rules(language, rules, rule_cache)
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
