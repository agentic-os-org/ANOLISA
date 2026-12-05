import re
from typing import List, NamedTuple, Optional, Tuple

from agent_sec_cli.code_scanner.models import Language

# Interpreter -> Language mapping
_SHELL_INTERPRETERS = {"bash", "sh", "zsh"}
_PYTHON_INTERPRETERS = {"python", "python3"}
_INTERPRETER_LANGUAGES = {
    "bash": Language.BASH,
    "sh": Language.BASH,
    "zsh": Language.BASH,
    "python": Language.PYTHON,
    "python3": Language.PYTHON,
}

# `[uv run [options]]` prefix used only by the historical bare pattern.
_UV_PREFIX = r"""(?:uv\s+run\s+(?:--\w[\w-]*(?:\s+\S+)?\s+)*)?"""

# Bare interpreter form: `[uv run [options]] <interpreter> -c '<code>'`.
# The whitespace prefix is historical: a bare interpreter token after any
# whitespace counts, as it always has.
_BARE_RE = re.compile(
    r"""(?:^|\s)""" + _UV_PREFIX + r"""(?P<interpreter>bash|sh|zsh|python3?)\s+"""
    r"""-c\s+"""
    r"""(?P<quote>["'])(?P<code>(?:\\.|(?!\2).)*)\2""",
    re.DOTALL,
)

# A path-qualified interpreter only counts when it sits in executable
# position, so a tokenizer reads command boundaries and wrapper modes instead
# of a regex that cannot tell operands from invocations.
_COMMAND_SEPARATORS = frozenset(";&|\n(){}")
_COMMAND_KEYWORDS = frozenset(
    {"if", "then", "elif", "else", "while", "until", "do", "for", "!"}
)
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")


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
        bool_short="nSEisbAPHNB",
        query_short="lVhkKv",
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
            }
        ),
        query_long=frozenset(
            {
                "--list",
                "--version",
                "--help",
                "--reset-timestamp",
                "--remove-timestamp",
                "--validate",
            }
        ),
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


def _split_commands(command: str) -> Tuple[List[Tuple[int, str]], bool]:
    """Split *command* at unquoted separators, keeping each segment's offset."""
    segments: List[Tuple[int, str]] = []
    start = 0
    quote: Optional[str] = None
    escaped = False
    for index, char in enumerate(command):
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote != "'":
            escaped = True
            continue
        if quote is not None:
            if char == quote:
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
            continue
        if char in _COMMAND_SEPARATORS:
            segments.append((start, command[start:index]))
            start = index + 1
    segments.append((start, command[start:]))
    return segments, quote is not None or escaped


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
    """Return the language of a path-qualified interpreter token."""
    if "/" not in token:
        return None
    return _INTERPRETER_LANGUAGES.get(token.rsplit("/", 1)[-1])


def _consume_options(
    tokens: List[_Token], index: int, spec: _WrapperSpec
) -> Tuple[int, str]:
    """Consume wrapper options; mode is ``exec``, ``none`` or ``incomplete``."""
    while index < len(tokens):
        text = tokens[index].text
        if text == "--":
            return index + 1, "exec"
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


def _payload_from_bare(match: "re.Match[str]") -> Optional[Tuple[str, Language]]:
    """Return the payload of a bare-pattern match, or ``None``."""
    interpreter = match.group("interpreter")
    code = match.group("code")
    if interpreter in _SHELL_INTERPRETERS:
        return (code, Language.BASH)
    if interpreter in _PYTHON_INTERPRETERS:
        return (code, Language.PYTHON)
    return None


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
    segments, incomplete = _split_commands(command)
    matches: List[Tuple[int, str, Language]] = []
    suppressed: List[Tuple[int, int]] = []
    for start, segment in segments:
        payloads, malformed, non_executing = _scan_segment(segment, start)
        matches.extend(payloads)
        incomplete = incomplete or malformed
        if non_executing:
            suppressed.append((start, start + len(segment)))
    for match in _BARE_RE.finditer(command):
        position = match.start()
        if any(begin <= position < end for begin, end in suppressed):
            continue
        payload = _payload_from_bare(match)
        if payload is not None:
            matches.append((position, payload[0], payload[1]))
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
