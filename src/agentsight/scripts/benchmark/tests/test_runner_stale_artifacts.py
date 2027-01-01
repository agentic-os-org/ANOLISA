from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

BENCHMARK_DIR = Path(__file__).parents[1]
SINGLE_RUN_DIR = BENCHMARK_DIR / "single_run"

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="requires POSIX bash"
)


def _write_shim(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)


def _run_runner(tmp_path: Path, output: Path, *, curl_body: str = "exit 0") -> tuple[subprocess.CompletedProcess[str], str]:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    python_log = tmp_path / "python-args.log"
    _write_shim(fake_bin / "curl", curl_body)
    _write_shim(fake_bin / "h2load", "exit 0")
    _write_shim(
        fake_bin / "python3",
        f'printf "%s\\n" "$*" >> "{python_log}"\nexit 0',
    )
    result = subprocess.run(
        [
            "bash",
            str(SINGLE_RUN_DIR / "run.sh"),
            "--external-server",
            "--protocol",
            "h2",
            "--duration",
            "1",
            "--qps",
            "1",
            "--output-dir",
            str(output),
        ],
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "OUTPUT_DIR": str(output),
            "PYTHON": "python3",
        },
        timeout=60,
    )
    args = python_log.read_text(encoding="utf-8") if python_log.exists() else ""
    return result, args


def test_runner_ignores_stale_capture_and_process_artifacts(tmp_path: Path) -> None:
    output = tmp_path / "reused"
    output.mkdir()
    (output / "report.json").write_text(
        '{"matched":23,"complete":23,"completeness_ratio":1,'
        '"token_accuracy":1,"token_correct":23,"expected_total_tokens":460,'
        '"captured_total_tokens":460}\n',
        encoding="utf-8",
    )
    (output / "metrics.csv").write_text(
        "timestamp,input_qps,rss_mb,process_alive\n1,23,120,1\n",
        encoding="utf-8",
    )

    result, args = _run_runner(tmp_path, output)

    assert result.returncode == 0, result.stderr
    assert not (output / "report.json").exists()
    assert not (output / "metrics.csv").exists()
    assert "render_report.py" in args
    assert "--metrics" not in args
    assert "--validation-report" not in args


def test_runner_passes_artifacts_created_by_the_current_run(tmp_path: Path) -> None:
    output = tmp_path / "fresh"
    output.mkdir()
    curl_body = (
        'printf "timestamp,input_qps,rss_mb,process_alive\\n1,1,1,1\\n" '
        '> "$OUTPUT_DIR/metrics.csv"\n'
        'printf \'{"matched":1}\\n\' > "$OUTPUT_DIR/report.json"\n'
        "exit 0"
    )

    result, args = _run_runner(tmp_path, output, curl_body=curl_body)

    assert result.returncode == 0, result.stderr
    assert "--metrics" in args
    assert "--validation-report" in args
    assert str(output / "metrics.csv") in args
    assert str(output / "report.json") in args
