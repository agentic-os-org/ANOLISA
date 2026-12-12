from time import perf_counter

import pytest

from agent_sec_cli.code_scanner.engine.code_extractor import (
    _FRAME_TOP,
    _WRAPPER_SPECS,
    _flag_takes_next_arg,
    _parse_heredoc_op,
    _scan_shell,
    _ScanFrame,
    extract_inline_code,
)
from agent_sec_cli.code_scanner.models import Language


@pytest.mark.parametrize(
    ("shell_text", "expected"),
    [
        (">output.txt printf sample", ["printf"]),
        ('2>>"sample output".txt printf sample', ["printf"]),
        ("<input.txt 2>&1 printf sample", ["printf"]),
        ("&>>output.txt printf sample", ["printf"]),
        ("printf &>output.txt sample", ["printf"]),
        (">sample.txt >second.txt printf sample", ["printf"]),
        (">$(printf name) printf sample", ["printf", "printf"]),
        ("> >(printf name) printf sample", ["printf", "printf"]),
        (
            r"find . -exec printf first \; -exec printf second \;",
            ["find", "printf", "printf"],
        ),
        (
            "find . -exec printf first ';' -exec printf second ';'",
            ["find", "printf", "printf"],
        ),
        ("find . -exec printf {} + -exec printf {} +", ["find", "printf", "printf"]),
        (
            """find . -exec printf '{}' + -exec printf "{}" +""",
            ["find", "printf", "printf"],
        ),
    ],
)
def test_shell_command_positions(shell_text: str, expected: list[str]) -> None:
    mask = bytearray(len(shell_text))
    _scan_shell(
        shell_text,
        0,
        initial_frame=_ScanFrame(_FRAME_TOP),
        stop_on_empty=False,
        cmd_mask=mask,
    )
    command_words = "".join(
        char if is_command else " " for char, is_command in zip(shell_text, mask)
    )
    assert command_words.split() == expected


@pytest.mark.parametrize(
    ("flag", "has_value"), [("-S", False), ("-d", True), ("-w", True), ("-w4", False)]
)
def test_ltrace_flag_arity(flag: str, has_value: bool) -> None:
    spec = _WRAPPER_SPECS["ltrace"]
    assert _flag_takes_next_arg(spec, flag, is_bare_token=True) is has_value


@pytest.mark.parametrize(
    ("delimiter", "quoted"),
    [("E\\\nOF", False), ("\\\n  EOF", False), ("\\EOF", True), ("'EOF'", True)],
)
def test_heredoc_delimiter_quoting(delimiter: str, quoted: bool) -> None:
    spec, end = _parse_heredoc_op("<<" + delimiter, 0)
    assert spec is not None
    assert spec.delimiter == "EOF"
    assert spec.quoted is quoted
    assert end == len(delimiter) + 2


@pytest.mark.parametrize(
    ("command", "code", "language"),
    [
        ('bash -c "echo ok"', "echo ok", Language.BASH),
        ("sh -c 'echo ok'", "echo ok", Language.BASH),
        ('zsh -c "echo ok"', "echo ok", Language.BASH),
        ('python -c "print(1)"', "print(1)", Language.PYTHON),
        ("python3 -c 'print(1)'", "print(1)", Language.PYTHON),
        ('uv run python -c "print(1)"', "print(1)", Language.PYTHON),
        ('uv run python3 -c "print(1)"', "print(1)", Language.PYTHON),
        ('uv run --with pkg python3 -c "print(1)"', "print(1)", Language.PYTHON),
        ('uv run --isolated python3 -c "print(1)"', "print(1)", Language.PYTHON),
        (
            'uv run --with=pkg --no-project python3 -c "print(1)"',
            "print(1)",
            Language.PYTHON,
        ),
        ('echo ok && python3 -c "print(1)"', "print(1)", Language.PYTHON),
        (
            'uv run --isolated script.py && uv run && python3 -c "print(1)"',
            "print(1)",
            Language.PYTHON,
        ),
        (
            'python3 -c "print(1)" && uv run --isolated script.py',
            "print(1)",
            Language.PYTHON,
        ),
        ('python3\t-c\n"a = 1\nprint(a)"', "a = 1\nprint(a)", Language.PYTHON),
        ("python3 -c 'a = 1\nprint(a)'", "a = 1\nprint(a)", Language.PYTHON),
        (r'bash -c "echo \"ok\""', r"echo \"ok\"", Language.BASH),
        (r"bash -c 'echo \'ok\''", r"echo \'ok\'", Language.BASH),
        (r'bash -c "echo \\"', r"echo \\", Language.BASH),
        (r'bash -c "echo ok\"', "echo ok\\", Language.BASH),
        ('bash -c ""', "", Language.BASH),
        ('bash -c "first" && sh -c "second"', "first", Language.BASH),
        ("bash -c \"unclosed && python3 -c 'print(1)'", "print(1)", Language.PYTHON),
    ],
)
def test_extract_inline_code(command: str, code: str, language: Language) -> None:
    assert extract_inline_code(command) == (code, language)


@pytest.mark.parametrize(
    "command",
    [
        "",
        "uv run --isolated script.py",
        "uv run python3",
        "python3 -c",
        "python3 -c print(1)",
        'python3 -c "unclosed',
        "python3 -c 'unclosed",
        'python3 -c "unclosed\\',
        'python3 -cc "print(1)"',
        'python3_utils -c "print(1)"',
    ],
)
def test_extract_inline_code_no_match(command: str) -> None:
    assert extract_inline_code(command) is None


@pytest.mark.parametrize("flag_count", [60, 2000])
def test_extract_inline_code_with_many_flags(flag_count: int) -> None:
    flags = "--isolated " * flag_count
    command = f'uv run {flags}python3 -c "print(1)"'

    start = perf_counter()
    assert extract_inline_code(command) == ("print(1)", Language.PYTHON)
    assert perf_counter() - start < 1.0


@pytest.mark.parametrize("quote", ['"', "'"])
@pytest.mark.parametrize("length", [60, 5000])
def test_extract_inline_code_with_many_backslashes(quote: str, length: int) -> None:
    code = "\\" * length
    command = f"python3 -c {quote}{code}{quote}"

    start = perf_counter()
    assert extract_inline_code(command) == (code, Language.PYTHON)
    assert perf_counter() - start < 1.0


@pytest.mark.parametrize("quote", ['"', "'"])
def test_extract_inline_code_with_long_unclosed_body(quote: str) -> None:
    code = "print(1)\n" * 5_000
    command = f"python3 -c {quote}{code}"

    start = perf_counter()
    assert extract_inline_code(command) is None
    assert perf_counter() - start < 1.0
