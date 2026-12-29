import re
from typing import List, Optional

from agent_sec_cli.code_scanner.errors import ErrRegexCompile
from agent_sec_cli.code_scanner.models import Finding, Language, RuleDefinition


def _find_closing_quote(
    code: str, start: int, quote: str, *, escape_in_single: bool, triple: bool
) -> int:
    """Return index immediately after matching closing quote, or -1."""
    allow_escape = quote == '"' or escape_in_single
    delim = quote * 3 if triple else quote
    i = start + len(delim)
    n = len(code)
    while i < n:
        ch = code[i]
        if allow_escape and ch == "\\" and i + 1 < n:
            i += 2
            continue
        if code.startswith(delim, i):
            return i + len(delim)
        i += 1
    return -1


def _split_segments(code: str, language: Language) -> list[str]:
    """Split *code* on unquoted command separators (``;``, ``\\n``, ``|``, ``&&``).

    Separators inside matched single- or double-quoted strings do not split a
    segment, so commands like ``sed -i 's|a|b|' /etc/shadow`` or
    ``tar -czf "a|b.tgz" /etc/shadow`` stay intact for target matching.
    Unquoted ``#`` comments run until newline so apostrophes in comments do not
    merge adjacent lines.
    """
    escape_in_single = language == Language.PYTHON
    segments: list[str] = []
    start = 0
    i = 0
    n = len(code)
    while i < n:
        ch = code[i]
        if ch == "\\" and i + 1 < n and code[i + 1] != "\n":
            i += 2
            continue
        if ch == "#" and (
            language == Language.PYTHON or i == 0 or code[i - 1] in " \t\n;|&("
        ):
            nl = code.find("\n", i + 1)
            if nl == -1:
                break
            segments.append(code[start:nl])
            i = nl + 1
            start = i
            continue
        if ch in ("'", '"'):
            triple = language == Language.PYTHON and code.startswith(ch * 3, i)
            end_quote = _find_closing_quote(
                code, i, ch, escape_in_single=escape_in_single, triple=triple
            )
            if end_quote != -1:
                i = end_quote
                continue
            i += 1
            continue
        if ch in (";", "\n", "|"):
            segments.append(code[start:i])
            i += 1
            start = i
            continue
        if ch == "&" and i + 1 < n and code[i + 1] == "&":
            segments.append(code[start:i])
            i += 2
            start = i
            continue
        i += 1
    segments.append(code[start:])
    return segments


def _normalize_python_parens(code: str) -> str:
    """Collapse newlines inside parentheses into spaces.

    Python allows implicit line continuation inside ``()``.  Multi-line
    calls such as ``open(\n    '/etc/shadow'\n)`` must be treated as a
    single logical line so that segment-level matching can see both the
    function call and its arguments together.
    """
    result, depth = [], 0
    for ch in code:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(depth - 1, 0)
        if ch == "\n" and depth > 0:
            result.append(" ")
        else:
            result.append(ch)
    return "".join(result)


def _match_with_targets(
    code: str, rule: RuleDefinition, language: Language
) -> list[str]:
    """Segment-level matching for rules with *target_regexes*.

    Splits *code* by unquoted command separators (``;``, ``\n``, ``|``, ``&&``),
    then checks each segment for **both** the main regex and at least one
    target regex.  Returns a list of matched segments (empty = no match).

    For Python code, parenthesised newlines are first collapsed so that
    multi-line function calls stay within a single segment.
    """
    if language == Language.PYTHON:
        code = _normalize_python_parens(code)
    segments = _split_segments(code, language)
    try:
        main_pat = re.compile(rule.regex)
        target_pats = [re.compile(t) for t in rule.target_regexes]  # type: ignore[union-attr]
    except re.error:
        raise ErrRegexCompile(rule.rule_id)
    evidence: list[str] = []
    for seg in segments:
        m = main_pat.search(seg)
        if m and any(tp.search(seg, m.start() + 1) for tp in target_pats):
            evidence.append(seg.strip())
    return evidence


def _is_python_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_" or ord(ch) >= 0x80


def _python_string_delim(code: str, i: int) -> Optional[tuple[int, str]]:
    """If *code* at *i* starts a Python string literal, return ``(quote_pos, delim)``."""
    if i > 0 and _is_python_ident_char(code[i - 1]):
        return None
    n = len(code)
    j = i
    while j < n and j - i < 2 and code[j] in "rRuUbBfF":
        j += 1
    if j < n and code[j] in ("'", '"'):
        q = code[j]
        delim = q * 3 if code.startswith(q * 3, j) else q
        return j, delim
    return None


def _python_yaml_load_has_loader_kwarg(code: str, open_paren: int) -> bool:
    """Return True iff ``yaml.load(...)`` starting at *open_paren* has a top-level ``Loader=`` kwarg.

    Scans arguments in linear time, skipping string literals (including triple
    quotes and escapes), ``#`` comments, and nested parentheses.
    """
    n = len(code)
    if open_paren >= n or code[open_paren] != "(":
        return False
    i = open_paren + 1
    depth = 0
    at_arg_start = True
    while i < n:
        ch = code[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "#":
            nl = code.find("\n", i + 1)
            if nl == -1:
                break
            i = nl + 1
            continue
        sdelim = _python_string_delim(code, i)
        if sdelim is not None:
            quote_pos, delim = sdelim
            j = quote_pos + len(delim)
            dlen = len(delim)
            while j < n:
                if code[j] == "\\" and j + 1 < n:
                    j += 2
                elif code.startswith(delim, j):
                    j += dlen
                    break
                else:
                    j += 1
            i = j
            at_arg_start = False
            continue
        if ch == "(":
            depth += 1
            at_arg_start = False
            i += 1
            continue
        if ch == ")":
            if depth == 0:
                return False
            depth -= 1
            at_arg_start = False
            i += 1
            continue
        if ch == "," and depth == 0:
            at_arg_start = True
            i += 1
            continue
        if depth == 0 and at_arg_start:
            if code.startswith("Loader", i):
                k = i + 6
                while k < n and code[k].isspace():
                    k += 1
                if k < n and code[k] == "=" and (k + 1 >= n or code[k + 1] != "="):
                    return True
            if _is_python_ident_char(ch):
                while i < n and _is_python_ident_char(code[i]):
                    i += 1
                at_arg_start = False
                continue
        at_arg_start = False
        i += 1
    return False


def run_regex_rules(
    code: str, rules: List[RuleDefinition], language: Language
) -> List[Finding]:
    """Run all regex rules against *code* and return findings.

    Each rule that matches produces exactly one :class:`Finding` whose
    ``evidence`` list contains every matched substring.
    """
    findings: List[Finding] = []
    for rule in rules:
        if rule.target_regexes:
            evidence = _match_with_targets(code, rule, language)
            if not evidence:
                continue
            findings.append(
                Finding(
                    rule_id=rule.rule_id,
                    severity=rule.severity,
                    desc_zh=rule.desc_zh,
                    desc_en=rule.desc_en,
                    evidence=evidence,
                )
            )
        else:
            try:
                pattern = re.compile(rule.regex)
            except re.error:
                raise ErrRegexCompile(rule.rule_id)
            matches = list(pattern.finditer(code))
            if (
                language == Language.PYTHON
                and rule.rule_id == "py-unsafe-deserialization"
            ):
                matches = [
                    m
                    for m in matches
                    if not (
                        m.group().startswith("yaml.load")
                        and _python_yaml_load_has_loader_kwarg(code, m.end() - 1)
                    )
                ]
            if not matches:
                continue
            findings.append(
                Finding(
                    rule_id=rule.rule_id,
                    severity=rule.severity,
                    desc_zh=rule.desc_zh,
                    desc_en=rule.desc_en,
                    evidence=[m.group() for m in matches],
                )
            )
    return findings
