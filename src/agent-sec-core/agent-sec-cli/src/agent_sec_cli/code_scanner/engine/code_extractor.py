import re
from typing import List, Optional, Tuple

from agent_sec_cli.code_scanner.models import Language

# Interpreter -> Language mapping
_SHELL_INTERPRETERS = {"bash", "sh", "zsh"}
_PYTHON_INTERPRETERS = {"python", "python3"}

# `[uv run [options]]` prefix shared by the bare and path-qualified forms.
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

# A path-qualified interpreter only counts when it occupies executable
# position: at the start of the command or right after a command separator.
# Operands (`rm -- /tmp/python3`), assignment values (`x=/tmp/python3`) and
# other token positions are not invocations and must not match. Valid command
# positions include same-line control-flow bodies (`then`, `do`, `elif`) and
# wrappers with valued options (`sudo -u root`).
_COMMAND_START = r"""(?:^|(?<=[;&|({\n]))"""
_LEADING_TOKEN = (
    r"""(?:"""
    r"""then|do|elif"""
    r"""|[A-Za-z_]\w*=(?:"[^"]*"|'[^']*'|[^\s;&|()]*)"""
    r"""|(?:sudo|env|command|exec|nohup|time)"""
    r"""(?:[ \t]+-{1,2}[A-Za-z][\w-]*(?:[ \t]+[^\s/&;|()]+)?)*(?:[ \t]+--)?"""
    r""")\s+"""
)
# The path must be a real path token: each segment contains no `/`, so a
# multi-segment path has exactly one partition and backtracking stays bounded.
# `=` and shell metacharacters stay excluded so an assignment
# (`x=/tmp/python3`) cannot masquerade as one.
_PATH_TOKEN = r"""(?:/?[^/\s'";|&=()]+/)+"""

_PATH_RE = re.compile(
    _COMMAND_START
    + r"""[ \t]*"""
    + r"""(?:"""
    + _LEADING_TOKEN
    + r""")*"""
    + _UV_PREFIX
    + _PATH_TOKEN
    + r"""(?P<interpreter>bash|sh|zsh|python3?)\s+"""
    r"""-c\s+"""
    r"""(?P<quote>["'])(?P<code>(?:\\.|(?!\2).)*)\2""",
    re.DOTALL,
)


def _payload(match: "re.Match[str]") -> Optional[Tuple[str, Language]]:
    """Return the payload of a regex match, or ``None`` for unknown interpreters."""
    interpreter = match.group("interpreter")
    code = match.group("code")
    if interpreter in _SHELL_INTERPRETERS:
        return (code, Language.BASH)
    if interpreter in _PYTHON_INTERPRETERS:
        return (code, Language.PYTHON)
    return None


def extract_inline_payloads(command: str) -> List[Tuple[str, Language]]:
    """Extract every supported interpreter payload from *command*.

    Returns each payload in source order. Both the bare and the
    command-position path-qualified forms are recognised, so an earlier
    path-qualified call never hides a later bare Python payload that an
    earlier extractor generation reported.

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
    """
    matches: List[Tuple[int, Tuple[str, Language]]] = []
    for regex in (_BARE_RE, _PATH_RE):
        for match in regex.finditer(command):
            payload = _payload(match)
            if payload is not None:
                matches.append((match.start(), payload))
    matches.sort(key=lambda item: item[0])
    return [payload for _, payload in matches]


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
