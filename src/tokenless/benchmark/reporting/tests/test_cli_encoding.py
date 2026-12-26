# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
"""终端编码不应改变报告生成结果或命令退出状态。"""

import os
import subprocess
import sys
from pathlib import Path

import pytest


def run_cli(encoding: str, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-m", "reportgen", *args],
        cwd=Path(__file__).resolve().parents[1],
        # Keep argparse from wrapping the phrases under test at the caller's terminal width.
        env={**os.environ, "PYTHONIOENCODING": encoding, "COLUMNS": "100"},
        capture_output=True,
        timeout=30,
    )


@pytest.mark.parametrize("encoding", ["ascii", "cp1252", "gbk", "utf-8"])
def test_report_stdout(tmp_path: Path, encoding: str) -> None:
    source = tmp_path / "one.json"
    source.write_text(
        '{"rows":[{"case":{"id":"a","input":"example"},'
        '"tokens_before":5,"tokens_after":3,"output":"out"}]}',
        encoding="utf-8",
    )
    out = tmp_path / "reports"
    result = run_cli(encoding, "--l1", str(source), "--out", str(out))
    assert result.returncode == 0, result.stderr
    message = result.stdout.decode(encoding)
    expected = "Reports generated" if encoding in ("ascii", "cp1252") else "已生成独立结果报告"
    assert expected in message
    for name in ("tokenless-report_zh.md", "comparison-report_zh.md"):
        assert "未测" in (out / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("encoding", ["ascii", "cp1252", "gbk", "utf-8"])
def test_report_help(encoding: str) -> None:
    result = run_cli(encoding, "--help")
    assert result.returncode == 0, result.stderr
    help_text = result.stdout.decode(encoding)
    expected = "offline reports" if encoding in ("ascii", "cp1252") else "独立结果报告"
    assert expected in help_text
    assert "--l1" in help_text and "--out" in help_text


def test_missing_input_on_ascii_stdout(tmp_path: Path) -> None:
    result = run_cli("ascii", "--l1", str(tmp_path / "missing"), "--out", str(tmp_path))
    assert result.returncode == 2
    assert not result.stdout and result.stderr
    assert not list(tmp_path.glob("*.md"))
