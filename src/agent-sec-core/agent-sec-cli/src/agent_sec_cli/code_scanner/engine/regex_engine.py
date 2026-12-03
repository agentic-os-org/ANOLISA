import re
from typing import List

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


def _normalize_bash_continuations(code: str) -> str:
    """Remove escaped line endings outside single quotes and comments.

    Deliberate conservative trade-off (preferring false positives over
    rule-bypass gaps): ``#`` comments stop at the literal newline even when
    ending with ``\\<newline>``, keeping the following line active so a
    command cannot hide behind a comment continuation. ANSI-C ``$'...'``
    quotes are tracked with escape-pair handling so ``\\'`` inside ``$'...'``
    cannot desynchronize quote state for subsequent commands; the opener is
    also recognized when ``$`` and ``'`` are separated by removable
    continuations. Adjacent dollars pair up as Bash's PID special
    parameter ``$$``, so only an unpaired ``$`` before ``'`` opens ANSI-C
    quoting and ``$$'`` opens an ordinary single quote instead.
    """
    if "\\\n" not in code and "\\\r\n" not in code:
        return code

    result: list[str] = []
    quote = ""
    at_word_start = True
    index = 0
    while index < len(code):
        char = code[index]
        if quote == "$'":
            if char == "\\" and index + 1 < len(code):
                result.append(code[index : index + 2])
                index += 2
                continue
            if char == "'":
                quote = ""
            result.append(char)
            index += 1
            continue

        if char == "\\" and quote != "'" and index + 1 < len(code):
            if code[index + 1] == "\n":
                index += 2
                continue
            if code.startswith("\r\n", index + 1):
                index += 3
                continue
            # Consume the escape pair together so its second character stays literal.
            result.append(code[index : index + 2])
            at_word_start = False
            index += 2
            continue

        if not quote and char == "#" and at_word_start:
            newline = code.find("\n", index)
            if newline == -1:
                result.append(code[index:])
                break
            result.append(code[index : newline + 1])
            at_word_start = True
            index = newline + 1
            continue

        if not quote and char == "$":
            # POSIX removes continuations before tokenization, so the "'"
            # of a "$'..." opener may be split from the "$" by one or more
            # removable continuations. Lookahead past them to find it; a
            # scan stopping at "\" (escaped backslash) or any other
            # character must not open the quote. Bash also pairs adjacent
            # dollars left to right: every "$$" is the PID special
            # parameter, so only an unpaired "$" directly before "'"
            # opens ANSI-C quoting, and an even run leaves "'" to open an
            # ordinary single quote instead.
            dollars = 1
            lookahead = index + 1
            while True:
                if code.startswith("\\\r\n", lookahead):
                    lookahead += 3
                elif code.startswith("\\\n", lookahead):
                    lookahead += 2
                elif lookahead < len(code) and code[lookahead] == "$":
                    dollars += 1
                    lookahead += 1
                else:
                    break
            if dollars % 2 and lookahead < len(code) and code[lookahead] == "'":
                quote = "$'"
                result.append("$" * dollars + "'")
                at_word_start = False
                index = lookahead + 1
                continue
            # No opener: emit the dollars, with the continuations that
            # surrounded them already consumed, and resume at the next
            # character so a "\" that is not a continuation still reaches
            # the escape branch above.
            result.append("$" * dollars)
            at_word_start = False
            index = lookahead
            continue

        if char == quote:
            quote = ""
        elif not quote:
            if char in "'\"":
                quote = char
            at_word_start = char.isspace() or char in ";|&()"
        result.append(char)
        index += 1

    return "".join(result)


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
    code: str,
    rule: RuleDefinition,
    language: Language,
    *,
    bash_normalized: bool = False,
) -> list[str]:
    """Segment-level matching for rules with *target_regexes*.

    Splits *code* by unquoted command separators (``;``, ``\n``, ``|``, ``&&``),
    then checks each segment for **both** the main regex and at least one
    target regex.  Returns a list of matched segments (empty = no match).

    For Python code, parenthesised newlines are first collapsed so that
    multi-line function calls stay within a single segment.
    Bash line continuations are removed before splitting unless the caller
    has already normalized them.
    """
    if language == Language.PYTHON:
        code = _normalize_python_parens(code)
    elif language == Language.BASH and not bash_normalized:
        code = _normalize_bash_continuations(code)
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


def run_regex_rules(
    code: str, rules: List[RuleDefinition], language: Language
) -> List[Finding]:
    """Run all regex rules against *code* and return findings.

    Each rule that matches produces exactly one :class:`Finding` whose
    ``evidence`` list contains every matched substring.
    """
    if language == Language.BASH:
        code = _normalize_bash_continuations(code)

    findings: List[Finding] = []
    for rule in rules:
        if rule.target_regexes:
            evidence = _match_with_targets(code, rule, language, bash_normalized=True)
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
