from time import perf_counter

import pytest
from agent_sec_cli.code_scanner.engine.code_extractor import extract_inline_code
from agent_sec_cli.code_scanner.models import Language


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
