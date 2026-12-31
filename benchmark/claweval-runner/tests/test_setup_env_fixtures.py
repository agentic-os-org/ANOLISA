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

"""Regression tests for ClawEval fixture download, scanning, and extraction."""

from __future__ import annotations

import importlib.util
import io
import subprocess
import sys
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Self

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SETUP_ENV_SCRIPT = REPO_ROOT / "scripts" / "setup_env.py"


def _load_setup_env(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SETUP_ENV_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FixtureServer:
    """Small local HTTP server with configurable Range support."""

    def __init__(self, body: bytes, *, range_mode: str) -> None:
        self.body = body
        self.range_mode = range_mode
        self.ranges: list[str | None] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                range_header = self.headers.get("Range")
                server.ranges.append(range_header)
                if range_header and server.range_mode == "range":
                    assert range_header.startswith("bytes=")
                    start = int(range_header[len("bytes="):].split("-", 1)[0])
                    if start >= len(server.body):
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{len(server.body)}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    payload = server.body[start:]
                    self.send_response(206)
                    self.send_header(
                        "Content-Range",
                        f"bytes {start}-{len(server.body) - 1}/{len(server.body)}",
                    )
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(server.body)))
                self.end_headers()
                self.wfile.write(server.body)

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_address[1]}/fixtures.tar.gz"

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def _run_fixture_download(
    module: ModuleType, tmp_path: Path, url: str
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    archive = tmp_path / "fixtures.tar.gz"
    part = archive.with_suffix(archive.suffix + ".part")
    script = module._FIXTURE_DOWNLOAD_SCRIPT.format(
        url=url, archive=str(archive), hf_dataset="claw-eval/Claw-Eval"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    return result, archive, part


def test_resume_http_200_restarts_instead_of_appending(tmp_path: Path) -> None:
    module = _load_setup_env("setup_env_resume_200")
    body = b"NEW-COMPLETE-ARCHIVE-CONTENT"
    archive = tmp_path / "fixtures.tar.gz"
    part = archive.with_suffix(archive.suffix + ".part")
    part.write_bytes(b"OLD-PARTIAL")
    with _FixtureServer(body, range_mode="ignore") as server:
        result, archive, part = _run_fixture_download(module, tmp_path, server.url)
        assert result.returncode == 0, result.stdout + result.stderr
        assert server.ranges and server.ranges[0].startswith("bytes=")
    assert archive.read_bytes() == body
    assert not part.exists()


def test_resume_http_206_appends_matching_range(tmp_path: Path) -> None:
    module = _load_setup_env("setup_env_resume_206")
    body = b"0123456789abcdefghij"
    with _FixtureServer(body, range_mode="range") as server:
        archive = tmp_path / "fixtures.tar.gz"
        part = archive.with_suffix(archive.suffix + ".part")
        part.write_bytes(body[:7])
        result, archive, part = _run_fixture_download(module, tmp_path, server.url)
        assert result.returncode == 0, result.stdout + result.stderr
        assert server.ranges == ["bytes=7-"]
    assert archive.read_bytes() == body
    assert not part.exists()


def test_resume_http_416_matching_size_keeps_complete_partial(tmp_path: Path) -> None:
    module = _load_setup_env("setup_env_resume_416_complete")
    body = b"already-downloaded-complete"
    with _FixtureServer(body, range_mode="range") as server:
        archive = tmp_path / "fixtures.tar.gz"
        part = archive.with_suffix(archive.suffix + ".part")
        part.write_bytes(body)
        result, archive, part = _run_fixture_download(module, tmp_path, server.url)
        assert result.returncode == 0, result.stdout + result.stderr
        assert server.ranges == [f"bytes={len(body)}-"]
    assert archive.read_bytes() == body
    assert not part.exists()


def test_resume_http_416_stale_partial_restarts_from_zero(tmp_path: Path) -> None:
    module = _load_setup_env("setup_env_resume_416_stale")
    body = b"fresh-archive"
    archive = tmp_path / "fixtures.tar.gz"
    part = archive.with_suffix(archive.suffix + ".part")
    part.write_bytes(b"stale-partial-that-is-too-long")
    with _FixtureServer(body, range_mode="range") as server:
        result, archive, part = _run_fixture_download(module, tmp_path, server.url)
        assert result.returncode == 0, result.stdout + result.stderr
        assert isinstance(server.ranges[0], str)
        assert server.ranges[1] is None
    assert archive.read_bytes() == body
    assert not part.exists()


def test_download_timeout_returns_false_instead_of_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_setup_env("setup_env_download_timeout")
    monkeypatch.setattr(module, "FIXTURES_ARCHIVE", tmp_path / "fixtures.tar.gz")
    monkeypatch.setattr(module, "_venv_python", lambda: Path(sys.executable))

    def timeout_run(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd=["python"], timeout=7200)

    monkeypatch.setattr(module.subprocess, "run", timeout_run)
    assert module._download_fixtures_archive() is False
    assert "timed out" in capsys.readouterr().out


def test_scan_missing_fixtures_matches_runtime_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claw_eval = tmp_path / "claw-eval"
    tasks = claw_eval / "tasks"
    cases = {
        "T_BARE": "task_id: T_BARE\nsandbox_files: fixtures/demo.csv\n",
        "T_LIST": (
            "task_id: T_LIST\n"
            "environment:\n"
            "  fixtures:\n"
            "    - fixtures/missing.mp4\n"
        ),
        "T_EXISTING": "task_id: T_EXISTING\nsandbox_files:\n  - fixtures/present.txt\n",
        "T_SPACE": (
            "task_id: T_SPACE\n"
            "environment:\n"
            "  fixtures:\n"
            "    - '  fixtures/space.png  '\n"
        ),
        "T_ESCAPE": "task_id: T_ESCAPE\nsandbox_files:\n  - ../../../secret.mp4\n",
        "T_SCALAR": "task_id: T_SCALAR\nenvironment: invalid-scalar\n",
        "T_LIST_ROOT": "- not-a-mapping\n",
    }
    for task_id, content in cases.items():
        task_dir = tasks / task_id
        task_dir.mkdir(parents=True)
        (task_dir / "task.yaml").write_text(content, encoding="utf-8")
    (tasks / "T_EXISTING" / "fixtures").mkdir()
    (tasks / "T_EXISTING" / "fixtures" / "present.txt").write_text("ok", encoding="utf-8")
    (tmp_path / "secret.mp4").write_text("outside", encoding="utf-8")

    module = _load_setup_env("setup_env_scan_parity")
    monkeypatch.setattr(module, "CLAW_EVAL_TASKS_DIR", tasks)
    monkeypatch.setattr(module, "_venv_python", lambda: Path(sys.executable))
    sys.path.insert(0, str(REPO_ROOT / "src"))
    try:
        from ce_runner.preflight import find_missing_fixtures_in_tasks_dir
    finally:
        sys.path.pop(0)

    expected = find_missing_fixtures_in_tasks_dir(tasks)
    actual = module._scan_missing_fixtures()

    assert actual == expected
    assert str(tasks / "T_BARE" / "task.yaml") in actual
    assert actual[str(tasks / "T_BARE" / "task.yaml")] == ["fixtures/demo.csv"]
    assert str(tasks / "T_SPACE" / "task.yaml") in actual
    assert str(tasks / "T_ESCAPE" / "task.yaml") in actual
    assert str(tasks / "T_EXISTING" / "task.yaml") not in actual
    assert str(tasks / "T_SCALAR" / "task.yaml") not in actual
    assert str(tasks / "T_LIST_ROOT" / "task.yaml") not in actual


def test_extract_fixtures_archive_rejects_links_special_and_escape_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_setup_env("setup_env_extract_safe")
    archive = tmp_path / "fixtures.tar.gz"
    tasks = tmp_path / "claw-eval" / "tasks"
    with tarfile.open(archive, "w:gz") as tar:
        ok = tarfile.TarInfo("T001/fixtures/ok.txt")
        ok.size = 4
        tar.addfile(ok, io.BytesIO(b"data"))
        symlink = tarfile.TarInfo("T001/fixtures/link")
        symlink.type = tarfile.SYMTYPE
        symlink.linkname = str(tmp_path / "outside-target")
        tar.addfile(symlink)
        hardlink = tarfile.TarInfo("T001/fixtures/hard")
        hardlink.type = tarfile.LNKTYPE
        hardlink.linkname = "../../../outside.txt"
        tar.addfile(hardlink)
        fifo = tarfile.TarInfo("T001/fixtures/fifo")
        fifo.type = tarfile.FIFOTYPE
        tar.addfile(fifo)
        escape = tarfile.TarInfo("../escape.txt")
        escape.size = 3
        tar.addfile(escape, io.BytesIO(b"bad"))

    monkeypatch.setattr(module, "FIXTURES_ARCHIVE", archive)
    monkeypatch.setattr(module, "CLAW_EVAL_TASKS_DIR", tasks)

    assert module._extract_fixtures_archive() is True
    assert (tasks / "T001" / "fixtures" / "ok.txt").read_text(encoding="utf-8") == "data"
    assert not (tasks / "T001" / "fixtures" / "link").exists()
    assert not (tasks / "T001" / "fixtures" / "link").is_symlink()
    assert not (tasks / "T001" / "fixtures" / "hard").exists()
    assert not (tasks / "T001" / "fixtures" / "fifo").exists()
    assert not (tasks / "escape.txt").exists()
    assert not (tmp_path / "claw-eval" / "escape.txt").exists()
