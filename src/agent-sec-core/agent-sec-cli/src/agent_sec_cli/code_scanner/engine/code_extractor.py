import re
from typing import List, NamedTuple, Optional, Tuple

from agent_sec_cli.code_scanner.models import Language

# Interpreter -> Language mapping
_INTERPRETER_LANGUAGES = {
    "bash": Language.BASH,
    "sh": Language.BASH,
    "zsh": Language.BASH,
    "python": Language.PYTHON,
    "python3": Language.PYTHON,
}

# Bare interpreter form: `<interpreter> -c <quoted code>` at a whitespace
# boundary. The boundary rule is historical: a bare interpreter token after any
# whitespace counts, so `uv run [options]` needs no separate prefix parse. The
# code body is scanned linearly by _find_quote_end; matching it with a
# backtracking pattern was the ReDoS vector fixed on main in 208314699.
_BARE_START = re.compile(
    r"""(?<!\S)(?P<interpreter>bash|sh|zsh|python3?)\s++-c\s++(?P<quote>["'])"""
)


def _find_quote_end(command: str, start: int, quote: str) -> Optional[int]:
    """Return the index that closes a quoted body, or ``None``.

    A scan that finds no closing quote proves no later quote of that kind can
    close either, so callers can retire the quote kind after one failure and
    keep extraction linear on unclosed input.
    """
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


# A path-qualified interpreter only counts when it sits in executable
# position, so a tokenizer reads command boundaries and wrapper modes instead
# of a regex that cannot tell operands from invocations.
_COMMAND_SEPARATORS = frozenset(";&|\n(){}")
_COMMAND_KEYWORDS = frozenset(
    {"if", "then", "elif", "else", "while", "until", "do", "for", "!"}
)
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
# Characters that carry shell syntax inside a word. A token containing any of
# them is not a plain pathname, so its basename must not qualify it.
_SHELL_SYNTAX = frozenset("'\"`\\$(){}[]*?!#;&|<> \t\n")


class _Token(NamedTuple):
    start: int
    text: str


class _WrapperSpec(NamedTuple):
    value_short: str = ""
    bool_short: str = ""
    query_short: str = ""
    value_long: frozenset[str] = frozenset()
    bool_long: frozenset[str] = frozenset()
    query_long: frozenset[str] = frozenset()
    takes_assignments: bool = False


# Option arity per wrapper. A query option means the wrapper does not execute
# the following command, so its text must not reach a rule pack.
_WRAPPERS = {
    "sudo": _WrapperSpec(
        value_short="ugprtTCDRUrac",
        bool_short="nSEisbAPHNBkK",
        query_short="lVhv",
        value_long=frozenset(
            {
                "--user",
                "--group",
                "--prompt",
                "--close-from",
                "--chdir",
                "--chroot",
                "--command-timeout",
                "--other-user",
                "--role",
                "--type",
                "--auth-type",
                "--login-class",
                "--host",
            }
        ),
        bool_long=frozenset(
            {
                "--preserve-env",
                "--set-home",
                "--login",
                "--shell",
                "--stdin",
                "--non-interactive",
                "--askpass",
                "--background",
                "--bell",
                "--preserve-groups",
                "--no-update",
                # With a command these reset the cached timestamp and then
                # still execute it; without one they are a no-op.
                "--reset-timestamp",
                "--remove-timestamp",
            }
        ),
        query_long=frozenset({"--list", "--version", "--help", "--validate"}),
        takes_assignments=True,
    ),
    "env": _WrapperSpec(
        value_short="uCS",
        bool_short="i0v",
        value_long=frozenset({"--unset", "--chdir", "--split-string"}),
        bool_long=frozenset({"--ignore-environment", "--null", "--debug"}),
        takes_assignments=True,
    ),
    "command": _WrapperSpec(
        bool_short="p",
        query_short="vV",
        query_long=frozenset({"--help", "--version"}),
    ),
    "exec": _WrapperSpec(value_short="a", bool_short="cl"),
    "nohup": _WrapperSpec(),
    "time": _WrapperSpec(
        value_short="fo",
        bool_short="pvq",
        value_long=frozenset({"--format", "--output"}),
        bool_long=frozenset({"--portability", "--verbose", "--quiet"}),
    ),
}

_UV_VALUE_OPTIONS = frozenset(
    {
        "--with",
        "--python",
        "--index",
        "--extra",
        "--group",
        "--index-strategy",
        "--keyring-provider",
        "--resolution",
        "--prerelease",
        "--link-mode",
        "--config-file",
        "--directory",
        "--project",
        "--cache-dir",
        "--reinstall-package",
        "--upgrade-package",
        "--only-group",
        "--no-build-package",
        "--no-binary-package",
        "--no-binary",
        "--no-build",
        "--no-build-isolation-package",
    }
)
_UV_BOOL_OPTIONS = frozenset(
    {
        "--no-project",
        "--frozen",
        "--locked",
        "--no-sync",
        "--isolated",
        "--no-config",
        "--no-cache",
        "--refresh",
        "--all-extras",
        "--all-groups",
        "--dev",
        "--no-dev",
        "--no-default-groups",
        "--no-editable",
        "--exact",
        "--no-upgrade",
        "--modular",
        "--active",
        "--managed-python",
        "--no-managed-python",
        "--offline",
        "--no-progress",
        "--verbose",
        "--quiet",
        "--native-tls",
    }
)
_UV_VALUE_SHORT = frozenset({"w", "p", "i", "e"})


class _ShellState:
    """Quote, comment and expansion state of one executable context.

    A command substitution or subshell opens a fresh state so its quotes and
    comments stay local; the enclosing state resumes unchanged when it closes.
    """

    __slots__ = (
        "kind",
        "quote",
        "escaped",
        "comment",
        "comment_start",
        "word_start",
        "expansion",
        "group",
    )

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.quote: Optional[str] = None
        self.escaped = False
        self.comment = False
        self.comment_start = 0
        self.word_start = True
        self.expansion = 0
        self.group = 0


def _split_commands(
    command: str,
) -> Tuple[List[Tuple[int, str]], bool, List[Tuple[int, int]]]:
    """Split *command* at unquoted separators and shell comments.

    Also returns the comment spans so a bare-pattern scan can skip them: a
    comment may hold an unmatched quote that a regex would otherwise treat as
    the start of a payload reaching into the next line.

    A ``${...}`` parameter expansion is not a command boundary: unquoted braces
    only track its nesting and a ``#`` inside it is literal (``${#HOME}``), not
    a comment. Quotes and escapes inside the word still apply.

    A ``$(...)`` substitution or a subshell ``( ... )`` opens a fresh
    executable context: its body keeps comment and quote state local, so a
    quote in one context cannot swallow a call in another, and an interpreter
    inside stays in command position. Any other parenthesis opens only a
    grouping that keeps its closer from ending the enclosing context, so an
    operator-adjacent or arithmetic group neither creates a command boundary
    nor truncates the substitution around it.
    """
    segments: List[Tuple[int, str]] = []
    comments: List[Tuple[int, int]] = []
    start = 0
    state = _ShellState("top")
    stack = [state]
    index = 0
    length = len(command)

    def emit(end: int) -> None:
        nonlocal start
        segments.append((start, command[start:end]))
        start = end

    while index < length:
        char = command[index]
        following = command[index + 1 : index + 2]
        if state.comment:
            if char == "\n":
                emit(index)
                comments.append((state.comment_start, index))
                state.comment = False
                state.word_start = True
                start = index + 1
            index += 1
            continue
        if state.escaped:
            state.escaped = False
            state.word_start = False
            index += 1
            continue
        if char == "\\" and state.quote != "'":
            state.escaped = True
            state.word_start = False
            index += 1
            continue
        if state.quote is not None:
            if char == state.quote:
                state.quote = None
            index += 1
            continue
        if char == "$" and following == "{":
            state.expansion += 1
            state.word_start = False
            index += 2
            continue
        if char == "$" and following == "(":
            emit(index)
            stack.append(_ShellState("substitution"))
            state = stack[-1]
            start = index + 2
            index += 2
            continue
        if char in ("'", '"'):
            state.quote = char
            state.word_start = False
            index += 1
            continue
        if state.expansion:
            # Inside a parameter-expansion word only nesting and a ``$(``
            # opener matter: braces, parentheses, ``#`` and separators are
            # literal data, never shell comment or command state.
            if char == "}":
                state.expansion -= 1
                state.word_start = False
            else:
                state.word_start = char in " \t"
            index += 1
            continue
        if state.kind != "top" and char == "(" and state.word_start:
            emit(index)
            stack.append(_ShellState("subshell"))
            state = stack[-1]
            start = index + 1
            index += 1
            continue
        if state.kind != "top" and char == "(":
            # An operator-adjacent or arithmetic group has no executable
            # context of its own, but its closer must not end the enclosing
            # substitution.
            state.group += 1
        if state.kind != "top" and char == ")":
            if not state.group:
                emit(index)
                stack.pop()
                state = stack[-1]
                start = index + 1
                state.word_start = False
                index += 1
                continue
            state.group -= 1
        if char == "#" and state.word_start:
            state.comment = True
            state.comment_start = index
            index += 1
            continue
        if char in _COMMAND_SEPARATORS:
            emit(index)
            start = index + 1
            state.word_start = True
            index += 1
            continue
        state.word_start = char in " \t"
        index += 1
    emit(length)
    if state.comment:
        comments.append((state.comment_start, length))
    incomplete = len(stack) > 1 or any(
        context.quote is not None or context.escaped or context.expansion != 0
        for context in stack
    )
    return segments, incomplete, comments


def _tokenize(segment: str) -> Tuple[List[_Token], bool]:
    """Split *segment* into raw tokens, keeping quote characters and escapes."""
    tokens: List[_Token] = []
    quote: Optional[str] = None
    escaped = False
    token_start: Optional[int] = None
    for index, char in enumerate(segment):
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote != "'":
            if token_start is None:
                token_start = index
            escaped = True
            continue
        if quote is not None:
            if char == quote:
                quote = None
            continue
        if char in ("'", '"'):
            if token_start is None:
                token_start = index
            quote = char
            continue
        if char == "#" and token_start is None:
            break
        if char in " \t":
            if token_start is not None:
                tokens.append(_Token(token_start, segment[token_start:index]))
                token_start = None
            continue
        if token_start is None:
            token_start = index
    if token_start is not None:
        tokens.append(_Token(token_start, segment[token_start:]))
    return tokens, quote is not None or escaped


def _quoted_payload(token: str) -> Optional[str]:
    """Return the raw payload of a fully quoted token, or ``None``."""
    if len(token) < 2 or token[0] not in "\"'":
        return None
    quote = token[0]
    index = 1
    while index < len(token):
        char = token[index]
        if char == "\\" and quote == '"':
            index += 2
            continue
        if char == quote:
            return token[1:index] if index == len(token) - 1 else None
        index += 1
    return None


def _interpreter_language(token: str) -> Optional[Language]:
    """Return the language of a path-qualified interpreter token.

    The token must be a plain pathname. One carrying shell syntax (a quote, an
    expansion marker, a parenthesis left from a literal word) is not an
    executable invocation, so its basename alone must not qualify it. Other
    literal pathname characters, including ``@`` and non-ASCII text, stay
    valid.
    """
    if "/" not in token or any(char in _SHELL_SYNTAX for char in token):
        return None
    return _INTERPRETER_LANGUAGES.get(token.rsplit("/", 1)[-1])


def _consume_options(
    tokens: List[_Token], index: int, spec: _WrapperSpec
) -> Tuple[int, str]:
    """Consume wrapper options; mode is ``exec``, ``none`` or ``incomplete``."""
    while index < len(tokens):
        text = tokens[index].text
        if text == "--":
            index += 1
            if spec.takes_assignments:
                while index < len(tokens) and _ASSIGNMENT.match(tokens[index].text):
                    index += 1
            return index, "exec"
        if text.startswith("--"):
            name, separator, _ = text.partition("=")
            if name in spec.query_long:
                return index + 1, "none"
            if name in spec.value_long:
                if separator:
                    index += 1
                elif index + 1 >= len(tokens):
                    return index + 1, "incomplete"
                else:
                    index += 2
                continue
            if name in spec.bool_long:
                index += 1
                continue
            return index + 1, "incomplete"
        if text.startswith("-") and len(text) > 1:
            position = 1
            consume_next = False
            while position < len(text):
                char = text[position]
                if char in spec.query_short:
                    return index + 1, "none"
                if char in spec.value_short:
                    if position + 1 < len(text):
                        break
                    if index + 1 >= len(tokens):
                        return index + 1, "incomplete"
                    consume_next = True
                    break
                if char in spec.bool_short:
                    position += 1
                    continue
                return index + 1, "incomplete"
            index += 2 if consume_next else 1
            continue
        if spec.takes_assignments and _ASSIGNMENT.match(text):
            index += 1
            continue
        return index, "exec"
    return index, "none"


def _consume_uv_run(tokens: List[_Token], index: int) -> Tuple[int, str]:
    """Consume a `uv run [options]` prefix; mode is ``exec`` or ``none``."""
    if index >= len(tokens) or tokens[index].text != "uv":
        return index, "none"
    index += 1
    if index >= len(tokens) or tokens[index].text != "run":
        return index, "none"
    index += 1
    while index < len(tokens):
        text = tokens[index].text
        if text == "--":
            return index + 1, "exec"
        if text.startswith("--"):
            name, separator, _ = text.partition("=")
            if name in _UV_VALUE_OPTIONS:
                if separator:
                    index += 1
                elif index + 1 >= len(tokens):
                    return index + 1, "incomplete"
                else:
                    index += 2
                continue
            if name in _UV_BOOL_OPTIONS:
                index += 1
                continue
            return index + 1, "incomplete"
        if text.startswith("-") and len(text) > 1:
            if text[1] in _UV_VALUE_SHORT:
                if len(text) > 2:
                    index += 1
                elif index + 1 >= len(tokens):
                    return index + 1, "incomplete"
                else:
                    index += 2
                continue
            return index + 1, "incomplete"
        return index, "exec"
    return index, "none"


def _scan_segment(
    segment: str, segment_start: int
) -> Tuple[List[Tuple[int, str, Language]], bool, bool]:
    """Scan one command segment.

    Returns payloads with absolute offsets, whether parsing was incomplete,
    and whether the segment was a non-executing mode (query/env without a
    command) whose bare tokens must not be treated as executions.
    """
    tokens, malformed = _tokenize(segment)
    if malformed:
        return [], True, False

    index = 0
    while index < len(tokens) and tokens[index].text in _COMMAND_KEYWORDS:
        index += 1
    while index < len(tokens) and _ASSIGNMENT.match(tokens[index].text):
        index += 1

    while index < len(tokens):
        text = tokens[index].text
        if text in _WRAPPERS:
            index, mode = _consume_options(tokens, index + 1, _WRAPPERS[text])
        elif text == "uv":
            index, mode = _consume_uv_run(tokens, index)
        else:
            break
        if mode == "none":
            return [], False, True
        if mode == "incomplete":
            return [], True, False

    if index >= len(tokens):
        return [], False, True
    language = _interpreter_language(tokens[index].text)
    if language is None:
        return [], False, False
    if index + 2 < len(tokens) and tokens[index + 1].text == "-c":
        code = _quoted_payload(tokens[index + 2].text)
        if code is not None:
            return [(segment_start + tokens[index].start, code, language)], False, False
    return [], False, False


def extract_inline_report(
    command: str,
) -> Tuple[List[Tuple[str, Language]], bool]:
    """Extract every supported inline payload from *command*.

    Returns the payloads in source order plus whether any part of the command
    could not be parsed completely. Completed findings are always returned;
    an incomplete tail never discards the payloads found before it.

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
        '/usr/bin/python3 -c "..."'

    A path-qualified interpreter counts only in executable position: at a
    command boundary (separators, control-flow bodies such as `then`, `do`,
    `else`) or after wrappers whose option arity is known. Query modes
    (`sudo -l`, `command -v`, `env` without a command) do not execute their
    operands and are not extracted.
    """
    segments, incomplete, comments = _split_commands(command)
    matches: List[Tuple[int, str, Language]] = []
    suppressed: List[Tuple[int, int]] = []
    for start, segment in segments:
        payloads, malformed, non_executing = _scan_segment(segment, start)
        matches.extend(payloads)
        incomplete = incomplete or malformed
        if non_executing:
            suppressed.append((start, start + len(segment)))
    # Blank comment text before the bare scan runs. A comment can hold an
    # unmatched quote, so scanning the raw command would let one candidate
    # start inside the comment and swallow the real call on the next line.
    bare_input = command
    if comments:
        masked = list(command)
        for comment_start, comment_end in comments:
            masked[comment_start:comment_end] = " " * (comment_end - comment_start)
        bare_input = "".join(masked)
    suppressed_cursor = 0
    consumed_until = -1
    failed_quotes: set[str] = set()
    for match in _BARE_START.finditer(bare_input):
        position = match.start()
        if position < consumed_until or match.group("quote") in failed_quotes:
            continue
        while (
            suppressed_cursor < len(suppressed)
            and suppressed[suppressed_cursor][1] <= position
        ):
            suppressed_cursor += 1
        if (
            suppressed_cursor < len(suppressed)
            and suppressed[suppressed_cursor][0] <= position
        ):
            continue
        quote_start = match.end()
        quote_end = _find_quote_end(bare_input, quote_start, match.group("quote"))
        if quote_end is None:
            failed_quotes.add(match.group("quote"))
            continue
        consumed_until = quote_end + 1
        matches.append(
            (
                position,
                bare_input[quote_start:quote_end],
                _INTERPRETER_LANGUAGES[match.group("interpreter")],
            )
        )
    matches.sort(key=lambda item: item[0])
    return [(code, language) for _, code, language in matches], incomplete


def extract_inline_payloads(command: str) -> List[Tuple[str, Language]]:
    """Extract every supported inline payload from *command*."""
    return extract_inline_report(command)[0]


def extract_inline_code(command: str) -> Optional[Tuple[str, Language]]:
    """Extract the first inline payload from *command*.

    An interpreter invoked through an absolute or relative path counts as the
    same interpreter, but only in executable position; otherwise the path
    spelling would escape its rule pack while an operand would create a false
    match.

    Returns ``None`` when the command does not match any known pattern.
    """
    payloads = extract_inline_payloads(command)
    return payloads[0] if payloads else None
