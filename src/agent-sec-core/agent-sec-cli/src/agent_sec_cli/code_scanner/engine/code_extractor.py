import re
from dataclasses import dataclass, field

from agent_sec_cli.code_scanner.models import Language

_INTERPRETER_LANGUAGES = {
    "bash": Language.BASH,
    "sh": Language.BASH,
    "zsh": Language.BASH,
    "python": Language.PYTHON,
    "python3": Language.PYTHON,
}

# An interpreter after `uv run` or shell command delimiters (`;`, `|`, `&`, `(`,
# `` ` ``) starts at a whitespace or delimiter boundary. The two possessive
# whitespace matches each traverse a run at most once.
_INLINE_START = re.compile(r"""(?<![^\s;|&(`])(bash|sh|zsh|python3?)\s++-c\s++(["'])""")

# Shell lexical scanner constants
_FRAME_TOP = 0
_FRAME_SUBSHELL = 1
_FRAME_DQUOTE = 2
_FRAME_BRACE = 3
_FRAME_HEREDOC = 4

_CASE_WAIT_SUBJECT = 0
_CASE_WAIT_IN = 1
_CASE_PATTERN = 2
_CASE_PATTERN_PAREN = 3
_CASE_BODY = 4

# POSIX/Bash shell metacharacters (excluding `{`, `}`, and `\r`, which are not
# lexing blanks/metacharacters so `a}#`, `a{#`, and `a\r#` never start comments).
_WORD_BOUNDARY_CHARS = frozenset(" \t\n;|&()<>")
_WORD_STOP_CHARS = frozenset(" \t\n;|&()<>\"'`\\")
_CMD_PREFIX_KEYWORDS = frozenset(
    {"if", "then", "elif", "else", "do", "while", "until", "!", "time", "coproc"}
)
_CMD_WRAPPERS = frozenset(
    {
        "uv",
        "sudo",
        "doas",
        "env",
        "command",
        "exec",
        "nohup",
        "nice",
        "timeout",
        "setsid",
        "xargs",
        "watch",
        "strace",
        "ltrace",
        "parallel",
        "busybox",
        "find",
    }
)
_FIND_EXEC_PREDICATES = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_PARALLEL_ARG_SEPARATORS = frozenset({":::", "::::"})


@dataclass(frozen=True, slots=True)
class _WrapperSpec:
    """Option and positional-operand specification for a command wrapper."""

    short_value_flags: frozenset[str] = frozenset()
    short_optional_flags: frozenset[str] = frozenset()
    long_value_flags: frozenset[str] = frozenset()
    positional_args: int = 0


_WRAPPER_SPECS: dict[str, _WrapperSpec] = {
    "uv": _WrapperSpec(
        short_value_flags=frozenset({"p"}),
        long_value_flags=frozenset(
            {"--directory", "--project", "--python", "--config-file"}
        ),
    ),
    "uv_run": _WrapperSpec(
        short_value_flags=frozenset({"w", "p", "f", "m", "s"}),
        long_value_flags=frozenset(
            {
                "--with",
                "--with-editable",
                "--with-requirements",
                "--python",
                "--directory",
                "--project",
                "--env-file",
                "--index",
                "--default-index",
                "--index-url",
                "--extra-index-url",
                "--find-links",
                "--package",
                "--module",
                "--script",
                "--gui-script",
            }
        ),
    ),
    "sudo": _WrapperSpec(
        short_value_flags=frozenset(
            {"u", "g", "C", "D", "R", "T", "U", "h", "p", "r", "t"}
        ),
        long_value_flags=frozenset(
            {
                "--user",
                "--group",
                "--close-from",
                "--chdir",
                "--chroot",
                "--command-timeout",
                "--other-user",
                "--host",
                "--prompt",
                "--role",
                "--type",
            }
        ),
    ),
    "doas": _WrapperSpec(short_value_flags=frozenset({"C", "u"})),
    "env": _WrapperSpec(
        short_value_flags=frozenset({"u", "C", "S"}),
        long_value_flags=frozenset({"--unset", "--chdir", "--split-string"}),
    ),
    "command": _WrapperSpec(),
    "exec": _WrapperSpec(short_value_flags=frozenset({"a"})),
    "nohup": _WrapperSpec(),
    "nice": _WrapperSpec(
        short_value_flags=frozenset({"n"}),
        long_value_flags=frozenset({"--adjustment"}),
    ),
    "timeout": _WrapperSpec(
        short_value_flags=frozenset({"k", "s"}),
        long_value_flags=frozenset({"--kill-after", "--signal"}),
        positional_args=1,
    ),
    "setsid": _WrapperSpec(),
    "xargs": _WrapperSpec(
        short_value_flags=frozenset(
            {"a", "d", "E", "I", "J", "L", "n", "P", "R", "S", "s"}
        ),
        short_optional_flags=frozenset({"e", "i", "l"}),
        long_value_flags=frozenset(
            {
                "--arg-file",
                "--delimiter",
                "--max-args",
                "--max-procs",
                "--max-chars",
                "--process-slot-var",
            }
        ),
    ),
    "watch": _WrapperSpec(
        short_value_flags=frozenset({"n"}),
        short_optional_flags=frozenset({"d"}),
        long_value_flags=frozenset({"--interval"}),
    ),
    "strace": _WrapperSpec(
        short_value_flags=frozenset(
            {"a", "b", "e", "E", "I", "o", "O", "p", "P", "s", "S", "u"}
        ),
        long_value_flags=frozenset(
            {
                "--env",
                "--output",
                "--trace",
                "--attach",
                "--user",
                "--string-limit",
                "--sort-by",
                "--interruptible",
                "--detach-on",
                "--trace-path",
            }
        ),
    ),
    "ltrace": _WrapperSpec(
        short_value_flags=frozenset(
            {"a", "A", "d", "e", "F", "l", "n", "o", "p", "s", "u", "w", "x", "X"}
        ),
        long_value_flags=frozenset(
            {"--output", "--library", "--config", "--indent", "--align", "--user"}
        ),
    ),
    "parallel": _WrapperSpec(
        short_value_flags=frozenset({"a", "I", "j", "n", "N", "S"}),
        long_value_flags=frozenset(
            {
                "--arg-file",
                "--colsep",
                "--joblog",
                "--jobs",
                "--results",
                "--sshlogin",
                "--tagstring",
            }
        ),
    ),
    "busybox": _WrapperSpec(),
    "find": _WrapperSpec(),
}
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


@dataclass(slots=True)
class _CaseState:
    """State for an active POSIX/Bash ``case ... in ... esac`` block."""

    state: int
    base_paren_depth: int


@dataclass(slots=True)
class _HeredocSpec:
    """Pending or active POSIX/Bash heredoc body specification."""

    delimiter: str
    strip_tabs: bool
    quoted: bool


@dataclass(slots=True)
class _ScanFrame:
    """Iterative stack frame for the O(N) Bash lexical scanner."""

    kind: int
    paren_depth: int = 0
    case_stack: list[_CaseState] = field(default_factory=list)
    at_cmd_pos: bool = True
    at_word_start: bool = True
    after_time: bool = False
    after_for: bool = False
    in_dquote: bool = False
    in_arith: bool = False
    open_pos: int = -1
    pending_heredocs: list[_HeredocSpec] = field(default_factory=list)
    heredoc: _HeredocSpec | None = None
    at_line_start: bool = True
    cmd_wrapper: str | None = None
    wrapper_skip_next: bool = False
    wrapper_skip_positional: int = 0
    wrapper_flags_ended: bool = False
    redirect_operand: bool = False
    find_action: bool = False
    find_placeholder: bool = False


def _scan_ansi_c_quote(text: str, start: int) -> int:
    """Return index immediately after an ANSI-C ``$'...'`` literal."""
    length = len(text)
    i = start + 2
    while i < length:
        if text[i] == "\\" and i + 1 < length:
            i += 2
            continue
        if text[i] == "'":
            return i + 1
        i += 1
    return length


def _scan_backtick_bounds(text: str, start: int) -> tuple[int, bool]:
    """Return ``(end, closed)`` for a backtick substitution `` `...` ``."""
    length = len(text)
    if start >= length or text[start] != "`":
        return (start, False)
    i = start + 1
    while i < length:
        if text[i] == "\\" and i + 1 < length:
            i += 2
            continue
        if text[i] == "`":
            return (i + 1, True)
        i += 1
    return (length, False)


def scan_backtick(text: str, start: int) -> int:
    """Return index immediately after a backtick substitution `` `...` ``."""
    end, _ = _scan_backtick_bounds(text, start)
    return end


def _unescape_backtick_body(
    body: str,
    *,
    in_dquote: bool,
) -> tuple[str, list[int], list[int]]:
    """Apply POSIX backtick backslash unescaping while tracking source spans."""
    escapable = frozenset('$`\\"' if in_dquote else "$`\\")
    chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    i = 0
    length = len(body)
    while i < length:
        ch = body[i]
        if ch == "\\" and i + 1 < length:
            nxt = body[i + 1]
            if nxt == "\n":
                i += 2
                continue
            if nxt in escapable:
                chars.append(nxt)
                starts.append(i)
                ends.append(i + 2)
                i += 2
                continue
        chars.append(ch)
        starts.append(i)
        ends.append(i + 1)
        i += 1
    return ("".join(chars), starts, ends)


def _child_backtick_scopes(
    segment: str,
    seg_starts: list[int],
    seg_ends: list[int],
    backticks: list[tuple[int, int, bool]],
) -> list[tuple[str, list[int], list[int]]]:
    """Build unescaped child scopes with coordinate maps into the root command."""
    children: list[tuple[str, list[int], list[int]]] = []
    for body_start, body_end, in_dquote in backticks:
        if body_end <= body_start:
            continue
        body = segment[body_start:body_end]
        unescaped, rel_starts, rel_ends = _unescape_backtick_body(
            body, in_dquote=in_dquote
        )
        if not unescaped:
            continue
        child_starts = [seg_starts[body_start + s] for s in rel_starts]
        child_ends = [seg_ends[body_start + e - 1] for e in rel_ends]
        children.append((unescaped, child_starts, child_ends))
    return children


def _active_case(frame: _ScanFrame) -> _CaseState | None:
    """Return top case state when at its base paren depth, else ``None``."""
    if frame.case_stack and frame.paren_depth == frame.case_stack[-1].base_paren_depth:
        return frame.case_stack[-1]
    return None


def _parse_heredoc_op(text: str, start: int) -> tuple[_HeredocSpec | None, int]:
    """Parse ``<<[-]?<delimiter>`` at *start* and return ``(spec, end_pos)``."""
    length = len(text)
    if text[start : start + 2] != "<<" or text[start : start + 3] == "<<<":
        return (None, start)
    j = start + 2
    strip_tabs = False
    if j < length and text[j] == "-":
        strip_tabs = True
        j += 1
    while j < length:
        if text[j] in " \t":
            j += 1
        elif text[j : j + 2] == "\\\n":
            j += 2
        else:
            break
    delim_parts: list[str] = []
    quoted = False
    while j < length:
        c = text[j]
        if c in _WORD_BOUNDARY_CHARS:
            break
        if c == "\\" and j + 1 < length:
            if text[j + 1] != "\n":
                quoted = True
                delim_parts.append(text[j + 1])
            j += 2
            continue
        if c == "'":
            quoted = True
            close = text.find("'", j + 1)
            if close == -1:
                delim_parts.append(text[j + 1 :])
                j = length
            else:
                delim_parts.append(text[j + 1 : close])
                j = close + 1
            continue
        if c == '"':
            quoted = True
            j += 1
            while j < length and text[j] != '"':
                if text[j] == "\\" and j + 1 < length and text[j + 1] in '$`"\\\n':
                    if text[j + 1] != "\n":
                        delim_parts.append(text[j + 1])
                    j += 2
                else:
                    delim_parts.append(text[j])
                    j += 1
            if j < length and text[j] == '"':
                j += 1
            continue
        if c == "$" and j + 1 < length and text[j + 1] == "'":
            quoted = True
            end = _scan_ansi_c_quote(text, j)
            delim_parts.append(text[j + 2 : end - 1 if end > j + 2 else end])
            j = end
            continue
        delim_parts.append(c)
        j += 1
    delimiter = "".join(delim_parts)
    if not delimiter and not quoted:
        return (None, start + 2)
    return (_HeredocSpec(delimiter, strip_tabs, quoted), j)


def _reset_cmd_state(frame: _ScanFrame, *, at_cmd_pos: bool) -> None:
    """Reset command-position and wrapper tracking on *frame*."""
    frame.at_cmd_pos = at_cmd_pos
    frame.after_time = False
    frame.after_for = False
    frame.cmd_wrapper = None
    frame.wrapper_skip_next = False
    frame.wrapper_skip_positional = 0
    frame.wrapper_flags_ended = False


def _enter_wrapper(frame: _ScanFrame, wrapper: str) -> None:
    """Enter a supported command wrapper state on *frame*."""
    spec = _WRAPPER_SPECS[wrapper]
    frame.cmd_wrapper = wrapper
    frame.wrapper_skip_next = False
    frame.wrapper_skip_positional = spec.positional_args
    frame.wrapper_flags_ended = False
    frame.at_cmd_pos = wrapper != "find"
    frame.after_time = False
    frame.after_for = False


def _flag_takes_next_arg(
    spec: _WrapperSpec,
    word: str,
    *,
    is_bare_token: bool,
) -> bool:
    """Return ``True`` when *word* expects the following shell token as its value."""
    if not is_bare_token or not word.startswith("-") or len(word) <= 1:
        return False
    if word.startswith("--"):
        return "=" not in word and word in spec.long_value_flags
    for idx in range(1, len(word)):
        opt = word[idx]
        if opt in spec.short_optional_flags:
            return False
        if opt in spec.short_value_flags:
            return idx + 1 == len(word)
    return False


def _advance_cmd_word(
    frame: _ScanFrame,
    word: str,
    *,
    was_word_start: bool,
    is_bare_token: bool,
    is_env_assign: bool = False,
) -> bool:
    """Update command/wrapper state for *word*; return ``True`` if at command position."""
    if not was_word_start:
        return False

    if frame.wrapper_skip_next:
        frame.wrapper_skip_next = False
        return False

    if frame.cmd_wrapper is not None:
        if frame.cmd_wrapper == "find":
            if is_bare_token and word in _FIND_EXEC_PREDICATES:
                _reset_cmd_state(frame, at_cmd_pos=True)
                frame.find_action = True
            return False

        if frame.cmd_wrapper == "uv":
            if is_bare_token and word == "run" and not frame.wrapper_flags_ended:
                frame.cmd_wrapper = "uv_run"
                return False
            if not frame.wrapper_flags_ended and word.startswith("-") and len(word) > 1:
                if is_bare_token and word == "--":
                    frame.wrapper_flags_ended = True
                    return False
                if _flag_takes_next_arg(
                    _WRAPPER_SPECS["uv"], word, is_bare_token=is_bare_token
                ):
                    frame.wrapper_skip_next = True
                return False
            _reset_cmd_state(frame, at_cmd_pos=False)
            return False

        if is_bare_token and word == "--" and not frame.wrapper_flags_ended:
            frame.wrapper_flags_ended = True
            return False

        if not frame.wrapper_flags_ended and word.startswith("-") and len(word) > 1:
            if frame.cmd_wrapper == "command" and any(
                c in word[1:] for c in ("v", "V")
            ):
                _reset_cmd_state(frame, at_cmd_pos=False)
                return False
            spec = _WRAPPER_SPECS[frame.cmd_wrapper]
            if _flag_takes_next_arg(spec, word, is_bare_token=is_bare_token):
                frame.wrapper_skip_next = True
            return False

        if frame.cmd_wrapper == "env" and is_env_assign:
            return False

        if (
            frame.cmd_wrapper == "parallel"
            and is_bare_token
            and word in _PARALLEL_ARG_SEPARATORS
        ):
            _reset_cmd_state(frame, at_cmd_pos=False)
            return False

        if frame.wrapper_skip_positional > 0:
            frame.wrapper_skip_positional -= 1
            return False

        frame.cmd_wrapper = None
        frame.wrapper_flags_ended = False
        if is_bare_token and word in _CMD_PREFIX_KEYWORDS:
            frame.at_cmd_pos = True
            frame.after_time = word == "time"
            return False
        if is_bare_token and word in _CMD_WRAPPERS:
            _enter_wrapper(frame, word)
            return True
        frame.at_cmd_pos = False
        return True

    if frame.at_cmd_pos:
        if is_env_assign:
            frame.at_cmd_pos = True
            return False
        if is_bare_token and word in _CMD_WRAPPERS:
            _enter_wrapper(frame, word)
            return True
        frame.at_cmd_pos = False
        return True

    return False


def _advance_case_subject(frame: _ScanFrame) -> None:
    """Advance ``WAIT_SUBJECT -> WAIT_IN`` after consuming a non-word token."""
    if frame.case_stack and frame.case_stack[-1].state == _CASE_WAIT_SUBJECT:
        frame.case_stack[-1].state = _CASE_WAIT_IN
    was_word_start = frame.at_word_start
    frame.at_word_start = False
    if frame.redirect_operand:
        return
    frame.find_placeholder = False
    if frame.wrapper_skip_next:
        frame.wrapper_skip_next = False
        return
    if frame.wrapper_skip_positional > 0:
        frame.wrapper_skip_positional -= 1
        return
    if frame.cmd_wrapper == "find":
        return
    if not was_word_start and (frame.at_cmd_pos or frame.cmd_wrapper is not None):
        return
    _reset_cmd_state(frame, at_cmd_pos=False)


def _drop_incomplete_case(frame: _ScanFrame) -> None:
    """Discard an incomplete ``case`` header if terminated before ``in``."""
    if frame.case_stack and frame.case_stack[-1].state in (
        _CASE_WAIT_SUBJECT,
        _CASE_WAIT_IN,
    ):
        frame.case_stack.pop()


def _scan_shell(
    text: str,
    start: int,
    *,
    initial_frame: _ScanFrame,
    stop_on_empty: bool,
    exec_mask: bytearray | None = None,
    cmd_mask: bytearray | None = None,
    backtick_spans: list[tuple[int, int, bool]] | None = None,
    quote_ends: dict[int, int] | None = None,
) -> tuple[int, bool]:
    """Iteratively scan Bash syntax in O(N) time without recursion.

    Returns ``(end_pos, closed)`` where ``closed`` is ``True`` when the initial
    frame popped cleanly (for ``stop_on_empty=True``).
    """
    length = len(text)
    stack: list[_ScanFrame] = [initial_frame]
    i = start

    while i < length and stack:
        frame = stack[-1]
        ch = text[i]
        pair = text[i : i + 2]

        if frame.kind == _FRAME_HEREDOC:
            spec = frame.heredoc
            if spec is None:
                stack.pop()
                continue
            if frame.at_line_start:
                nl = text.find("\n", i)
                line_end = nl if nl != -1 else length
                raw_line = text[i:line_end]
                if raw_line.endswith("\r"):
                    raw_line = raw_line[:-1]
                candidate = raw_line.lstrip("\t") if spec.strip_tabs else raw_line
                if candidate == spec.delimiter:
                    stack.pop()
                    i = line_end + 1 if nl != -1 else length
                    continue
                if spec.quoted:
                    i = line_end + 1 if nl != -1 else length
                    continue
                frame.at_line_start = False
            if ch == "\\" and i + 1 < length:
                i += 2
                continue
            if pair == "$(":
                if text[i : i + 3] == "$((":
                    stack.append(
                        _ScanFrame(_FRAME_SUBSHELL, paren_depth=2, in_arith=True)
                    )
                    i += 3
                else:
                    stack.append(_ScanFrame(_FRAME_SUBSHELL, paren_depth=1))
                    i += 2
                continue
            if pair == "${":
                stack.append(_ScanFrame(_FRAME_BRACE, in_dquote=True))
                i += 2
                continue
            if ch == "`":
                bt_end, closed = _scan_backtick_bounds(text, i)
                if backtick_spans is not None:
                    bt_close = bt_end - 1 if closed else bt_end
                    backtick_spans.append((i + 1, bt_close, False))
                i = bt_end
                continue
            if ch == "\n":
                frame.at_line_start = True
            i += 1
            continue

        if frame.kind in (_FRAME_DQUOTE, _FRAME_BRACE):
            if ch == "\\" and i + 1 < length:
                if (
                    frame.kind == _FRAME_DQUOTE
                    and text[i + 1] == '"'
                    and i + 2 == length
                ):
                    if stop_on_empty and len(stack) == 1:
                        # Preserve legacy single-trailing-backslash compat at EOF only.
                        return (length, True)
                    if (
                        quote_ends is not None
                        and len(stack) == 2
                        and stack[0].kind == _FRAME_TOP
                        and frame.open_pos >= 0
                    ):
                        quote_ends[frame.open_pos] = i + 1
                i += 2
                continue
            if pair == "$(":
                if text[i : i + 3] == "$((":
                    stack.append(
                        _ScanFrame(_FRAME_SUBSHELL, paren_depth=2, in_arith=True)
                    )
                    i += 3
                else:
                    stack.append(_ScanFrame(_FRAME_SUBSHELL, paren_depth=1))
                    i += 2
                continue
            if pair == "${":
                in_dq = frame.kind == _FRAME_DQUOTE or frame.in_dquote
                stack.append(_ScanFrame(_FRAME_BRACE, in_dquote=in_dq))
                i += 2
                continue
            if ch == "`":
                bt_end, closed = _scan_backtick_bounds(text, i)
                if backtick_spans is not None:
                    bt_close = bt_end - 1 if closed else bt_end
                    in_dq = frame.kind == _FRAME_DQUOTE or frame.in_dquote
                    backtick_spans.append((i + 1, bt_close, in_dq))
                i = bt_end
                continue
            if ch == '"':
                if frame.kind == _FRAME_DQUOTE:
                    if quote_ends is not None and frame.open_pos >= 0:
                        quote_ends[frame.open_pos] = i
                    stack.pop()
                    i += 1
                    if stop_on_empty and not stack:
                        return (i, True)
                else:
                    stack.append(_ScanFrame(_FRAME_DQUOTE, open_pos=i))
                    i += 1
                continue
            if frame.kind == _FRAME_BRACE:
                if not frame.in_dquote and pair == "$'":
                    i = _scan_ansi_c_quote(text, i)
                    continue
                if not frame.in_dquote and ch == "'":
                    close = text.find("'", i + 1)
                    i = close + 1 if close != -1 else length
                    continue
                if ch == "}":
                    stack.pop()
                    i += 1
                    continue
            i += 1
            continue

        # _FRAME_TOP or _FRAME_SUBSHELL
        if ch in "\n;|&()" and pair != "&>":
            frame.redirect_operand = False
            frame.find_action = False
            frame.find_placeholder = False

        if ch == "#" and frame.at_word_start:
            while i < length and text[i] != "\n":
                i += 1
            continue

        # The shell passes these terminators as arguments to find.
        if frame.find_action and frame.at_word_start and not frame.redirect_operand:
            terminator_len = 0
            if pair == r"\;":
                terminator_len = 2
            elif text[i : i + 3] in ("';'", '";"'):
                terminator_len = 3
            elif ch == "+" and frame.find_placeholder:
                terminator_len = 1
            end = i + terminator_len
            if terminator_len and (end == length or text[end] in _WORD_BOUNDARY_CHARS):
                frame.find_action = False
                frame.find_placeholder = False
                _enter_wrapper(frame, "find")

        if ch == "`":
            if exec_mask is not None:
                exec_mask[i] = 1
            _advance_case_subject(frame)
            bt_end, closed = _scan_backtick_bounds(text, i)
            bt_close = bt_end - 1 if closed else bt_end
            if exec_mask is not None and closed:
                exec_mask[bt_close] = 1
            if backtick_spans is not None:
                backtick_spans.append((i + 1, bt_close, False))
            i = bt_end
            continue

        if exec_mask is not None:
            exec_mask[i] = 1

        if ch in " \t":
            # Whitespace ends the operand only after its first word part.
            if not frame.at_word_start:
                frame.redirect_operand = False
            frame.at_word_start = True
            i += 1
            continue

        if ch == "\n":
            _reset_cmd_state(frame, at_cmd_pos=True)
            frame.at_word_start = True
            if frame.pending_heredocs:
                for spec in reversed(frame.pending_heredocs):
                    stack.append(
                        _ScanFrame(_FRAME_HEREDOC, heredoc=spec, at_line_start=True)
                    )
                frame.pending_heredocs.clear()
            i += 1
            continue

        if ch == "\\":
            if i + 1 < length:
                if exec_mask is not None:
                    exec_mask[i + 1] = 1
                if text[i + 1] != "\n":
                    _advance_case_subject(frame)
                i += 2
            else:
                i += 1
            continue

        if pair in ("$'", "$(", "${"):
            if exec_mask is not None:
                exec_mask[i + 1] = 1
            _advance_case_subject(frame)
            if pair == "$'":
                i = _scan_ansi_c_quote(text, i)
            elif pair == "$(":
                if text[i : i + 3] == "$((":
                    if exec_mask is not None:
                        exec_mask[i + 2] = 1
                    stack.append(
                        _ScanFrame(_FRAME_SUBSHELL, paren_depth=2, in_arith=True)
                    )
                    i += 3
                else:
                    stack.append(_ScanFrame(_FRAME_SUBSHELL, paren_depth=1))
                    i += 2
            else:
                stack.append(_ScanFrame(_FRAME_BRACE, in_dquote=False))
                i += 2
            continue

        if ch in "'\"":
            quoted_find_placeholder = (
                frame.find_action
                and frame.at_word_start
                and not frame.redirect_operand
                and text[i + 1 : i + 4] == "{}" + ch
                and (i + 4 == length or text[i + 4] in _WORD_BOUNDARY_CHARS)
            )
            _advance_case_subject(frame)
            if quoted_find_placeholder:
                frame.find_placeholder = True
            if ch == "'":
                close = text.find("'", i + 1)
                if close != -1 and quote_ends is not None:
                    quote_ends[i] = close
                i = close + 1 if close != -1 else length
            else:
                stack.append(_ScanFrame(_FRAME_DQUOTE, open_pos=i))
                i += 1
            continue

        if frame.redirect_operand and pair in ("<(", ">("):
            if exec_mask is not None:
                exec_mask[i + 1] = 1
            frame.at_word_start = False
            stack.append(_ScanFrame(_FRAME_SUBSHELL, paren_depth=1))
            i += 2
            continue

        if ch in "<>" or pair == "&>":
            frame.after_time = False
            frame.after_for = False
            frame.redirect_operand = False
            if text[i : i + 3] in ("<<<", "&>>"):
                if exec_mask is not None:
                    exec_mask[i : i + 3] = b"\x01\x01\x01"
                frame.at_word_start = True
                frame.redirect_operand = not frame.in_arith
                i += 3
                continue
            if not frame.in_arith and pair == "<<":
                spec, end_pos = _parse_heredoc_op(text, i)
                if exec_mask is not None and end_pos > i:
                    exec_mask[i:end_pos] = b"\x01" * (end_pos - i)
                if spec is not None:
                    frame.pending_heredocs.append(spec)
                frame.at_word_start = spec is None
                i = end_pos
                continue
            op_len = 2 if pair in (">>", ">|", "<&", ">&", "<>", "&>") else 1
            if exec_mask is not None and op_len == 2:
                exec_mask[i + 1] = 1
            frame.at_word_start = True
            frame.redirect_operand = not frame.in_arith
            i += op_len
            continue

        active_case = _active_case(frame)

        if ch == ";":
            op_len = (
                3 if text[i : i + 3] == ";;&" else (2 if pair in (";;", ";&") else 1)
            )
            if exec_mask is not None and op_len > 1:
                exec_mask[i : i + op_len] = b"\x01" * op_len
            if op_len >= 2:
                if active_case is not None and active_case.state == _CASE_BODY:
                    active_case.state = _CASE_PATTERN
            else:
                _drop_incomplete_case(frame)
            frame.at_word_start = True
            _reset_cmd_state(frame, at_cmd_pos=True)
            i += op_len
            continue

        if ch == "|":
            if active_case is not None and active_case.state in (
                _CASE_PATTERN,
                _CASE_PATTERN_PAREN,
            ):
                _reset_cmd_state(frame, at_cmd_pos=False)
            else:
                _drop_incomplete_case(frame)
                _reset_cmd_state(frame, at_cmd_pos=True)
            frame.at_word_start = True
            i += 1
            continue

        if ch == "&":
            _drop_incomplete_case(frame)
            _reset_cmd_state(frame, at_cmd_pos=True)
            frame.at_word_start = True
            i += 1
            continue

        if ch == "(":
            was_after_for = frame.after_for
            frame.after_time = False
            frame.after_for = False
            frame.at_word_start = True
            if (
                active_case is not None
                and active_case.state == _CASE_PATTERN
                and frame.at_cmd_pos
            ):
                active_case.state = _CASE_PATTERN_PAREN
                _reset_cmd_state(frame, at_cmd_pos=False)
            elif pair == "((" and (frame.at_cmd_pos or was_after_for):
                if exec_mask is not None:
                    exec_mask[i + 1] = 1
                frame.at_word_start = False
                _reset_cmd_state(frame, at_cmd_pos=False)
                stack.append(_ScanFrame(_FRAME_SUBSHELL, paren_depth=2, in_arith=True))
                i += 2
                continue
            else:
                frame.paren_depth += 1
                _reset_cmd_state(frame, at_cmd_pos=True)
            i += 1
            continue

        if ch == ")":
            frame.after_time = False
            frame.after_for = False
            if active_case is not None and active_case.state in (
                _CASE_PATTERN,
                _CASE_PATTERN_PAREN,
            ):
                active_case.state = _CASE_BODY
                _reset_cmd_state(frame, at_cmd_pos=True)
                frame.at_word_start = True
                i += 1
                continue
            if frame.paren_depth > 0:
                frame.paren_depth -= 1
            i += 1
            if frame.kind == _FRAME_SUBSHELL and frame.paren_depth == 0:
                stack.pop()
                if stop_on_empty and not stack:
                    return (i, True)
            else:
                _reset_cmd_state(frame, at_cmd_pos=False)
                frame.at_word_start = True
            continue

        # Plain word token
        was_word_start = frame.at_word_start
        word_start = i
        while i < length:
            c = text[i]
            if c in _WORD_STOP_CHARS:
                break
            if c == "$" and i + 1 < length and text[i + 1] in ("(", "{", "'"):
                break
            i += 1
        if i == word_start:
            frame.at_word_start = False
            i += 1
            continue
        if exec_mask is not None:
            exec_mask[word_start:i] = b"\x01" * (i - word_start)

        frame.at_word_start = False
        word = text[word_start:i]
        is_bare_token = was_word_start and (
            i == length or text[i] in _WORD_BOUNDARY_CHARS
        )
        if frame.redirect_operand or (
            was_word_start
            and i < length
            and text[i] in "<>"
            and word.isascii()
            and word.isdecimal()
            and not frame.in_arith
        ):
            continue
        if frame.find_action:
            frame.find_placeholder = is_bare_token and word == "{}"

        in_case_pattern = active_case is not None and active_case.state in (
            _CASE_PATTERN,
            _CASE_PATTERN_PAREN,
        )

        frame.after_for = False
        in_wrapper_arg = (
            frame.wrapper_skip_next
            or frame.wrapper_skip_positional > 0
            or frame.cmd_wrapper is not None
        )
        if frame.case_stack and frame.case_stack[-1].state == _CASE_WAIT_SUBJECT:
            frame.case_stack[-1].state = _CASE_WAIT_IN
            _reset_cmd_state(frame, at_cmd_pos=False)
        elif (
            frame.case_stack
            and frame.case_stack[-1].state == _CASE_WAIT_IN
            and is_bare_token
            and word == "in"
        ):
            frame.case_stack[-1].state = _CASE_PATTERN
            _reset_cmd_state(frame, at_cmd_pos=True)
        elif (
            active_case is not None
            and active_case.state in (_CASE_PATTERN, _CASE_BODY)
            and frame.at_cmd_pos
            and not in_wrapper_arg
            and is_bare_token
            and word == "esac"
        ):
            frame.case_stack.pop()
            _reset_cmd_state(frame, at_cmd_pos=False)
        elif in_case_pattern:
            _reset_cmd_state(frame, at_cmd_pos=False)
        elif (
            not in_wrapper_arg and frame.at_cmd_pos and is_bare_token and word == "case"
        ):
            frame.case_stack.append(_CaseState(_CASE_WAIT_SUBJECT, frame.paren_depth))
            _reset_cmd_state(frame, at_cmd_pos=False)
        elif (
            not in_wrapper_arg and frame.at_cmd_pos and is_bare_token and word == "for"
        ):
            _reset_cmd_state(frame, at_cmd_pos=False)
            frame.after_for = True
        elif not in_wrapper_arg and is_bare_token and word == "{":
            _reset_cmd_state(frame, at_cmd_pos=True)
        elif (
            not in_wrapper_arg and frame.at_cmd_pos and is_bare_token and word == "time"
        ):
            _reset_cmd_state(frame, at_cmd_pos=True)
            frame.after_time = True
        elif frame.after_time and is_bare_token and word in ("-p", "--"):
            _reset_cmd_state(frame, at_cmd_pos=True)
            frame.after_time = word == "-p"
        elif (
            not in_wrapper_arg
            and frame.at_cmd_pos
            and is_bare_token
            and word in _CMD_PREFIX_KEYWORDS
        ):
            _reset_cmd_state(frame, at_cmd_pos=True)
        else:
            is_env_assign = _ENV_ASSIGN_RE.match(text[word_start:i]) is not None
            is_cmd_word = _advance_cmd_word(
                frame,
                word,
                was_word_start=was_word_start,
                is_bare_token=is_bare_token,
                is_env_assign=is_env_assign,
            )
            if is_cmd_word and cmd_mask is not None:
                cmd_mask[word_start:i] = b"\x01" * (i - word_start)

    return (i, not stack)


def scan_command_substitution(text: str, start: int) -> int:
    """Return index immediately after a ``$(...)`` substitution starting at *start*."""
    if text[start : start + 2] != "$(":
        return start
    end, _ = _scan_shell(
        text,
        start + 2,
        initial_frame=_ScanFrame(_FRAME_SUBSHELL, paren_depth=1),
        stop_on_empty=True,
    )
    return end


def build_executable_mask(command: str) -> bytearray:
    """Return a byte mask marking executable shell positions (``1``) vs data (``0``)."""
    mask = bytearray(len(command))
    backticks: list[tuple[int, int, bool]] = []
    _scan_shell(
        command,
        0,
        initial_frame=_ScanFrame(_FRAME_TOP),
        stop_on_empty=False,
        exec_mask=mask,
        backtick_spans=backticks,
    )
    if not backticks:
        return mask
    n = len(command)
    worklist = _child_backtick_scopes(
        command, list(range(n)), list(range(1, n + 1)), backticks
    )
    while worklist:
        segment, seg_starts, seg_ends = worklist.pop()
        sub_mask = bytearray(len(segment))
        child_backticks: list[tuple[int, int, bool]] = []
        _scan_shell(
            segment,
            0,
            initial_frame=_ScanFrame(_FRAME_TOP),
            stop_on_empty=False,
            exec_mask=sub_mask,
            backtick_spans=child_backticks,
        )
        for idx, flag in enumerate(sub_mask):
            if flag:
                start_i = seg_starts[idx]
                end_i = seg_ends[idx]
                mask[start_i:end_i] = b"\x01" * (end_i - start_i)
        if child_backticks:
            worklist.extend(
                _child_backtick_scopes(segment, seg_starts, seg_ends, child_backticks)
            )
    return mask


def _extract_inline_from_scope(
    segment: str,
    scope_mask: bytearray,
    quote_ends: dict[int, int],
    seg_starts: list[int] | None,
    seg_ends: list[int] | None,
) -> list[tuple[str, Language, tuple[int, int]]]:
    """Extract inline code matches within one bounded lexical scope in O(N) time."""
    matches: list[tuple[str, Language, tuple[int, int]]] = []
    pos = 0
    length = len(segment)
    while pos < length:
        match = _INLINE_START.search(segment, pos)
        if match is None:
            break
        if not scope_mask[match.start(1)]:
            pos = match.end(1)
            continue
        language = _INTERPRETER_LANGUAGES.get(match.group(1))
        quote_pos = match.start(2)
        close_pos = quote_ends.get(quote_pos)
        if language is None or close_pos is None:
            pos = quote_pos + 1
            continue
        payload_start = quote_pos + 1
        orig_start = payload_start if seg_ends is None else seg_ends[quote_pos]
        orig_end = close_pos if seg_starts is None else seg_starts[close_pos]
        matches.append(
            (segment[payload_start:close_pos], language, (orig_start, orig_end))
        )
        # Emit disjoint top-level spans per scope (total slice bytes <= N);
        # nested inline commands inside double quotes are scanned recursively
        # under _MAX_INLINE_DEPTH in scanner._scan_bash_with_inline.
        pos = close_pos + 1
    return matches


def extract_all_inline_code(
    command: str,
) -> list[tuple[str, Language, tuple[int, int]]]:
    """Extract all inline code snippets and payload spans from *command*.

    Each item is ``(code, language, (start, end))`` where ``(start, end)`` is
    the slice inside *command* covering the quoted inline code payload.
    """
    if not command:
        return []
    root_mask = bytearray(len(command))
    root_quote_ends: dict[int, int] = {}
    backticks: list[tuple[int, int, bool]] = []
    _scan_shell(
        command,
        0,
        initial_frame=_ScanFrame(_FRAME_TOP),
        stop_on_empty=False,
        cmd_mask=root_mask,
        backtick_spans=backticks,
        quote_ends=root_quote_ends,
    )
    matches = _extract_inline_from_scope(
        command, root_mask, root_quote_ends, None, None
    )
    if not backticks:
        return matches
    n = len(command)
    worklist = _child_backtick_scopes(
        command, list(range(n)), list(range(1, n + 1)), backticks
    )
    while worklist:
        segment, seg_starts, seg_ends = worklist.pop()
        scope_mask = bytearray(len(segment))
        scope_quote_ends: dict[int, int] = {}
        child_backticks: list[tuple[int, int, bool]] = []
        _scan_shell(
            segment,
            0,
            initial_frame=_ScanFrame(_FRAME_TOP),
            stop_on_empty=False,
            cmd_mask=scope_mask,
            backtick_spans=child_backticks,
            quote_ends=scope_quote_ends,
        )
        matches.extend(
            _extract_inline_from_scope(
                segment, scope_mask, scope_quote_ends, seg_starts, seg_ends
            )
        )
        if child_backticks:
            worklist.extend(
                _child_backtick_scopes(segment, seg_starts, seg_ends, child_backticks)
            )
    matches.sort(key=lambda item: item[2])
    return matches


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
