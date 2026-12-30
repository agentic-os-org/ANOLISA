from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "assets" / "scripts" / "extract_tool_results.py"


def test_proxy_log_skips_deep_and_huge_lines(tmp_path: Path) -> None:
    depth = 20000
    log_path = tmp_path / "proxy.jsonl"
    log_path.write_text(
        "[" * depth + "]" * depth + "\n",
        encoding="utf-8",
    )
    out_path = tmp_path / "results.json"
    result = subprocess.run(
        [
            sys.executable, str(SCRIPT),
            "--arm", "c",
            "--since", "2026-12-04T00:00:00Z",
            "--proxy-log", str(log_path),
            "--min-chars", "0",
            "--output", str(out_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert not result.stderr.strip().startswith("Traceback")
    assert json.loads(out_path.read_text(encoding="utf-8"))["rows"] == []
