import re
from typing import NamedTuple

from agent_sec_cli.code_scanner.models import Language

_INTERPRETER_LANGUAGES = {
    "bash": Language.BASH,
    "sh": Language.BASH,
    "zsh": Language.BASH,
    "python": Language.PYTHON,
    "python3": Language.PYTHON,
}

# An interpreter after `uv run` or its flags already starts at a whitespace
# boundary. Shell separators without trailing whitespace (``;``, ``&&``,
# ``|``, ``(``, backticks) also start a command and must not hide an inline
# interpreter. Searching from that boundary avoids parsing ambiguous option
# values. The two possessive whitespace matches each traverse a run at most
# once, keeping the pattern linear on long option lists.
_INLINE_START = re.compile(
    r"""(?:^|(?<=[\s;|&(){}`]))(bash|sh|zsh|python3?)[ \t\v\f]++-c\s++(["'])"""
)

_COMMENT_LEADERS = " \t\n;|&("


class InlineBlock(NamedTuple):
    """One inline interpreter payload found in a shell command."""

    code: str
    language: Language
    start: int
    end: int
    quote: str


def _scan_shell_span(
    text: str,
    start: int,
    closer: str,
    skipped: list[tuple[int, int]] | None = None,
) -> tuple[int | None, int | None]:
    """Find a quote or substitution end without recursing on nested spans.

    In a double quote only the literal runs are skipped. A substitution
    opens a new shell context where comments and quotes have their own
    boundaries. Keep the last escaped quote of the outer payload for the
    existing truncated-input fallback.
    """
    stack = [closer]
    literal_start = start - 1
    last_escaped_quote = None
    index = start
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            if len(stack) == 1 and closer == '"' and text[index + 1] == '"':
                last_escaped_quote = index + 1
            index += 2
            continue
        if char == stack[-1]:
            if char == '"' and skipped is not None:
                skipped.append((literal_start, index + 1))
            stack.pop()
            index += 1
            if not stack:
                return index, last_escaped_quote
            if stack[-1] == '"':
                literal_start = index
            continue
        if stack[-1] == '"':
            if char == "`" or text.startswith("$(", index):
                if skipped is not None and literal_start < index:
                    skipped.append((literal_start, index))
                stack.append("`" if char == "`" else ")")
                index += 1 if char == "`" else 2
            else:
                index += 1
            continue
        if char == "'":
            end = text.find("'", index + 1)
            if end == -1:
                break
            if skipped is not None:
                skipped.append((index, end + 1))
            index = end + 1
            continue
        if char == "#" and text[index - 1] in _COMMENT_LEADERS:
            end = text.find("\n", index + 1)
            if end == -1:
                break
            if skipped is not None:
                skipped.append((index, end))
            index = end + 1
            continue
        if char == '"':
            literal_start = index
            stack.append('"')
        elif char == "`":
            stack.append("`")
        elif char == "(":
            stack.append(")")
        index += 1
    return None, last_escaped_quote


def _skip_backtick(text: str, index: int) -> int | None:
    """Return the index after a backtick command substitution."""
    return _scan_shell_span(text, index + 1, "`")[0]


def _skip_dollar_paren(text: str, index: int) -> int | None:
    """Return the index after a balanced ``$(...)`` command substitution."""
    return _scan_shell_span(text, index + 2, ")")[0]


def _find_quote_end(command: str, start: int, quote: str) -> int | None:
    """Return the index of the closing *quote* for a payload starting at *start*.

    Single quotes follow POSIX rules: backslash is an ordinary character and
    the span ends at the next ``'``. Double quotes honour backslash escapes and
    command substitutions (``$(...)``, backticks) so embedded quotes do not end
    the payload early; the legacy fallback to the last escaped quote is kept.
    """
    if quote == "'":
        end = command.find("'", start)
        return None if end == -1 else end
    closing, last_escaped_quote = _scan_shell_span(command, start, '"')
    if closing is not None:
        return closing - 1
    return last_escaped_quote


def _skipped_ranges(command: str) -> list[tuple[int, int]]:
    """Return ranges of shell comments and closed quoted strings.

    Inline interpreters inside these ranges are not shell commands. Ranges
    are non-overlapping and produced in one linear pass.
    """
    ranges: list[tuple[int, int]] = []
    index = 0
    length = len(command)
    while index < length:
        char = command[index]
        if char == "#" and (index == 0 or command[index - 1] in _COMMENT_LEADERS):
            newline = command.find("\n", index + 1)
            if newline == -1:
                ranges.append((index, length))
                break
            ranges.append((index, newline))
            index = newline + 1
            continue
        if char == "'":
            end = command.find("'", index + 1)
            if end == -1:
                break
            ranges.append((index, end + 1))
            index = end + 1
            continue
        if char == '"':
            before = len(ranges)
            end, _ = _scan_shell_span(command, index + 1, '"', ranges)
            if end is None:
                # Preserve recovery after an unterminated earlier argument.
                del ranges[before:]
                break
            index = end
            continue
        index += 1
    return ranges


def extract_inline_blocks(command: str) -> list[InlineBlock]:
    """Return every inline interpreter block in *command*, in source order."""
    blocks: list[InlineBlock] = []
    skipped = _skipped_ranges(command)
    skipped_index = 0
    position = 0
    length = len(command)
    while position < length:
        match = _INLINE_START.search(command, position)
        if match is None:
            break
        interpreter, quote = match.groups()
        start = match.end()
        candidate = match.start()
        while skipped_index < len(skipped) and skipped[skipped_index][1] <= candidate:
            skipped_index += 1
        inside_skipped = (
            skipped_index < len(skipped)
            and skipped[skipped_index][0] <= candidate < skipped[skipped_index][1]
        )
        if inside_skipped:
            position = match.end()
            continue
        end = _find_quote_end(command, start, quote)
        if end is None:
            position = match.end()
            continue
        blocks.append(
            InlineBlock(
                code=command[start:end],
                language=_INTERPRETER_LANGUAGES[interpreter],
                start=start,
                end=end,
                quote=quote,
            )
        )
        position = end + 1
    return blocks


def _substitution_spans(payload: str) -> list[tuple[int, int]]:
    """Return shell command-substitution spans inside a double-quoted payload."""
    spans: list[tuple[int, int]] = []
    index = 0
    length = len(payload)
    while index < length:
        char = payload[index]
        if char == "\\" and index + 1 < length:
            index += 2
            continue
        if char == "$" and index + 1 < length and payload[index + 1] == "(":
            end = _skip_dollar_paren(payload, index)
            if end is None:
                spans.append((index, length))
                break
            spans.append((index, end))
            index = end
            continue
        if char == "`":
            end = _skip_backtick(payload, index)
            if end is None:
                spans.append((index, length))
                break
            spans.append((index, end))
            index = end
            continue
        index += 1
    return spans


def _mask_payload(payload: str, quote: str) -> str:
    """Blank a payload while keeping executed substitutions visible.

    Single-quoted payloads never run substitutions. In double quotes only
    ``$(...)`` and backtick spans are executed by the shell, so those spans are
    kept for the outer Bash pass while literal characters become spaces.
    """
    if quote == "'":
        return "".join("\n" if char == "\n" else " " for char in payload)
    spans = _substitution_spans(payload)
    if not spans:
        return "".join("\n" if char == "\n" else " " for char in payload)
    keep = [False] * len(payload)
    for start, end in spans:
        for index in range(start, end):
            keep[index] = True
    return "".join(
        char if keep[index] or char == "\n" else " "
        for index, char in enumerate(payload)
    )


def mask_inline_payloads(command: str, blocks: list[InlineBlock]) -> str:
    """Return *command* with non-substitution inline payloads blanked out."""
    if not blocks:
        return command
    pieces: list[str] = []
    cursor = 0
    for block in blocks:
        pieces.append(command[cursor : block.start])
        pieces.append(_mask_payload(block.code, block.quote))
        cursor = block.end
    pieces.append(command[cursor:])
    return "".join(pieces)


def extract_inline_code(command: str) -> tuple[str, Language] | None:
    """Extract the first inline code block from a shell command string.

    Supports:
      Shell (returned as Language.BASH):
        'bash -c "rm -rf /"'
        'sh -c "curl ... | sh"'
        'zsh -c "rm -rf /"'

      Python (returned as Language.PYTHON):
        'python -c "import os; ..."'
        'python3 -c "print(1)"'
        'uv run python -c "os.system(...)"'
        'uv run --with pkg python3 -c "..."'

    Returns ``None`` when the command does not match any known pattern.
    """
    blocks = extract_inline_blocks(command)
    if not blocks:
        return None
    first = blocks[0]
    return first.code, first.language
