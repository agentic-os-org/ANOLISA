import re

from agent_sec_cli.code_scanner.models import Language

_INTERPRETER_LANGUAGES = {
    "bash": Language.BASH,
    "sh": Language.BASH,
    "zsh": Language.BASH,
    "python": Language.PYTHON,
    "python3": Language.PYTHON,
}

# An interpreter after `uv run` or its flags already starts at a whitespace
# boundary. Searching from that boundary avoids parsing ambiguous option values.
# The two possessive whitespace matches each traverse a run at most once.
_INLINE_START = re.compile(r"""(?<!\S)(bash|sh|zsh|python3?)\s++-c\s++(["'])""")


def _find_quote_end(command: str, start: int, quote: str) -> int | None:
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


def extract_inline_code(command: str) -> tuple[str, Language] | None:
    """Extract inline code from a shell command string.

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
    # A failed body scan proves there is no later quote of that kind, since even
    # an escaped quote would give a fallback. There is at most one body scan per
    # quote kind, and the prefix search advances monotonically.
    for match in _INLINE_START.finditer(command):
        interpreter, quote = match.groups()
        start = match.end()
        end = _find_quote_end(command, start, quote)
        if end is not None:
            return command[start:end], _INTERPRETER_LANGUAGES[interpreter]
    return None
