from typing import NamedTuple

from agent_sec_cli.code_scanner.models import Language

_INTERPRETER_LANGUAGES = {
    "bash": Language.BASH,
    "sh": Language.BASH,
    "zsh": Language.BASH,
    "python": Language.PYTHON,
    "python3": Language.PYTHON,
}

# A command token may start at the beginning of the string or directly after
# whitespace or a shell delimiter (e.g. ``echo ok;python3 -c ...``).
_START_BOUNDARY = frozenset(" \t\r\n;&|()<>")
_COMMENT_BOUNDARY = frozenset(" \t\r\n;&|()<>")
_TOKEN_STOP = frozenset(";&|()<>")


class _InlineMatch(NamedTuple):
    start: int
    end: int
    code_start: int
    code_end: int
    code: str
    language: Language
    quote: str


def _find_quote_end(command: str, start: int, quote: str) -> int | None:
    if quote == "'":
        # POSIX: a backslash has no special meaning inside single quotes.
        end = command.find("'", start)
        return end if end != -1 else None

    last_escaped_quote = None
    index = start
    while index < len(command):
        char = command[index]
        if char == quote:
            return index
        if char == "\\" and index + 1 < len(command):
            index += 1
            if command[index] == quote:
                last_escaped_quote = index
        index += 1

    # Preserve the legacy fallback to the last escaped quote if the preferred
    # escape-aware parse never finds an unescaped closing quote.
    return last_escaped_quote


def _skip_ws(command: str, start: int) -> int:
    index = start
    while index < len(command) and command[index].isspace():
        index += 1
    return index


def _read_token(command: str, start: int) -> tuple[str, int]:
    index = start
    while (
        index < len(command)
        and not command[index].isspace()
        and command[index] not in _TOKEN_STOP
    ):
        index += 1
    return command[start:index], index


def _parse_inline_at(command: str, start: int) -> _InlineMatch | None:
    token, pos = _read_token(command, start)
    if not token:
        return None

    if token == "uv":
        pos = _skip_ws(command, pos)
        run_token, pos = _read_token(command, pos)
        if run_token != "run":
            return None
        while True:
            pos = _skip_ws(command, pos)
            if pos >= len(command):
                return None
            token, next_pos = _read_token(command, pos)
            if not token:
                return None
            if token in _INTERPRETER_LANGUAGES:
                interpreter, pos = token, next_pos
                break
            if not token.startswith("-"):
                return None
            pos = next_pos
            if "=" in token:
                continue
            peek_pos = _skip_ws(command, pos)
            peek, peek_end = _read_token(command, peek_pos)
            if peek and peek not in _INTERPRETER_LANGUAGES and not peek.startswith("-"):
                pos = peek_end
    else:
        if token not in _INTERPRETER_LANGUAGES:
            return None
        interpreter = token

    flag_pos = _skip_ws(command, pos)
    if flag_pos >= len(command):
        return None
    flag, flag_end = _read_token(command, flag_pos)
    if flag != "-c":
        return None
    if flag_end >= len(command) or not command[flag_end].isspace():
        return None

    quote_pos = _skip_ws(command, flag_end)
    if quote_pos >= len(command) or command[quote_pos] not in ("'", '"'):
        return None
    quote = command[quote_pos]
    end = _find_quote_end(command, quote_pos + 1, quote)
    if end is None:
        return None

    code_start = quote_pos + 1
    return _InlineMatch(
        start=start,
        end=end + 1,
        code_start=code_start,
        code_end=end,
        code=command[code_start:end],
        language=_INTERPRETER_LANGUAGES[interpreter],
        quote=quote,
    )


def _find_all_inline(command: str) -> list[_InlineMatch]:
    matches: list[_InlineMatch] = []
    index = 0
    length = len(command)
    while index < length:
        char = command[index]
        if char == "#" and (index == 0 or command[index - 1] in _COMMENT_BOUNDARY):
            newline = command.find("\n", index + 1)
            if newline == -1:
                break
            index = newline + 1
            continue
        if (index == 0 or command[index - 1] in _START_BOUNDARY) and char.isalpha():
            match = _parse_inline_at(command, index)
            if match is not None:
                matches.append(match)
                index = match.end
                continue
        if char in ("'", '"'):
            end = _find_quote_end(command, index + 1, char)
            if end is not None:
                index = end + 1
                continue
        index += 1
    return matches


def extract_inline_code(command: str) -> tuple[str, Language] | None:
    """Extract the first inline interpreter snippet from a shell command.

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
    matches = _find_all_inline(command)
    if not matches:
        return None
    first = matches[0]
    return first.code, first.language


def extract_all_inline_code(command: str) -> list[tuple[str, Language]]:
    """Extract every inline interpreter snippet from a shell command."""
    return [(match.code, match.language) for match in _find_all_inline(command)]


def _has_shell_substitution(body: str) -> bool:
    escaped = False
    for char in body:
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char in ("$", "`"):
            return True
    return False


def mask_inline_payloads(command: str) -> str:
    """Mask inline payloads that the outer shell will not expand.

    Double-quoted payloads containing a command or parameter substitution are
    left intact so the outer Bash scan still sees the substituted command.
    """
    parts: list[str] = []
    last = 0
    for match in _find_all_inline(command):
        if match.quote == '"' and _has_shell_substitution(match.code):
            continue
        parts.append(command[last : match.code_start])
        parts.append(" ")
        last = match.code_end
    parts.append(command[last:])
    return "".join(parts)
