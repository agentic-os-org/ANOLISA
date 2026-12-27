# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""An incomplete OpenClaw profile scan must not replace a complete CSV report."""

import csv
import json
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from swe_runner.cli import app

runner = CliRunner()


def record(root: Path, name: str, count: int) -> Path:
    sessions = root / name / "agents" / name / "sessions"
    sessions.mkdir(parents=True)
    rows = [
        {"type": "session", "id": name},
        {
            "type": "message",
            "timestamp": 1700000000000,
            "message": {"role": "assistant", "content": "answer", "usage": {"input": count, "output": 1}},
        },
    ]
    path = sessions / f"{name}.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return sessions


def published(output: Path) -> dict[Path, bytes]:
    return {
        path.relative_to(output): path.read_bytes()
        for pattern in ("*.csv", "trace*.json")
        for path in output.rglob(pattern)
    }


@pytest.mark.parametrize("metadata", [True, False])
@pytest.mark.parametrize("operation", ["lstat", "open", "read"])
def test_session_access_error_preserves_last_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metadata: bool, operation: str
) -> None:
    profiles = tmp_path / "profiles"
    output = tmp_path / "output"
    record(profiles, "case-a", 11)
    session = record(profiles, "case-b", 37) / "case-b.jsonl"
    args = ["analyze-traces", "--output", str(output)]
    if metadata:
        path = tmp_path / "run_metadata.json"
        path.write_text(
            json.dumps(
                {
                    "started_at_ns": 1,
                    "ended_at_ns": 2,
                    "session_ids": {"case-a": "case-a", "case-b": "case-b"},
                    "openclaw_profile_dirs": {case: str(profiles / case) for case in ("case-a", "case-b")},
                }
            ),
            encoding="utf-8",
        )
        args.extend(["--run-metadata", str(path)])
    else:
        args.extend(["--start", "1699999999", "--end", "1700000001", "--openclaw-profiles-dir", str(profiles)])

    success = runner.invoke(app, args)
    assert success.exit_code == 0, success.output
    report = output / "analyze-traces"
    with (report / "trace_summary.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert {row["用例ID"] for row in rows} == {"case-a", "case-b"}
    before = published(output)
    assert len(list((report / "trace_details").glob("*.csv"))) == 2

    @contextmanager
    def interrupted_read():
        def rows_then_error():
            yield '{"type":"session","id":"case-b"}\n'
            raise OSError("read interrupted")

        yield rows_then_error()

    method = "lstat" if operation == "lstat" else "open"
    original = getattr(Path, method)

    def access(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self != session:
            return original(self, *args, **kwargs)
        if operation == "read":
            return interrupted_read()
        raise PermissionError("access denied")

    with monkeypatch.context() as patch:
        patch.setattr(Path, method, access)
        failed = runner.invoke(app, args)
    assert failed.exit_code == 1, failed.output
    assert session.name in failed.output
    assert ("read interrupted" if operation == "read" else "access denied") in failed.output
    assert published(output) == before

    recovered = runner.invoke(app, args)
    assert recovered.exit_code == 0, recovered.output
    assert len(list((report / "trace_details").glob("*.csv"))) == 2
