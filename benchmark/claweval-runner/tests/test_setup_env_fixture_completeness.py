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

"""Regression tests for ClawEval fixture archive download completeness checks."""

from __future__ import annotations

import importlib.util
import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Callable, Self

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SETUP_ENV_SCRIPT = REPO_ROOT / "scripts" / "setup_env.py"


def _load_setup_env(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SETUP_ENV_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _ScriptedFixtureServer:
    """Local HTTP server dispatching each GET to a custom handler callback."""

    def __init__(
        self,
        responder: Callable[[BaseHTTPRequestHandler, int, str | None], None],
    ) -> None:
        self._responder = responder
        self.ranges: list[str | None] = []
        self.accept_encodings: list[str | None] = []
        self._lock = threading.Lock()
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                range_header = self.headers.get("Range")
                accept_encoding = self.headers.get("Accept-Encoding")
                with server._lock:
                    idx = len(server.ranges)
                    server.ranges.append(range_header)
                    server.accept_encodings.append(accept_encoding)
                server._responder(self, idx, range_header)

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


class _RawTcpServer:
    """Single-connection raw TCP server for exact wire-level truncation tests."""

    def __init__(self, raw_response: bytes) -> None:
        self._raw_response = raw_response
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(1)
        self._port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        try:
            conn, _ = self._sock.accept()
            with conn:
                conn.settimeout(5.0)
                try:
                    conn.recv(4096)
                except OSError:
                    pass
                conn.sendall(self._raw_response)
        except OSError:
            pass
        finally:
            self._sock.close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._port}/fixtures.tar.gz"

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._thread.join(timeout=5)
        try:
            self._sock.close()
        except OSError:
            pass


def _send_chunked(handler: BaseHTTPRequestHandler, chunks: list[bytes]) -> None:
    for chunk in chunks:
        if chunk:
            handler.wfile.write(f"{len(chunk):x}\r\n".encode("ascii"))
            handler.wfile.write(chunk)
            handler.wfile.write(b"\r\n")
    handler.wfile.write(b"0\r\n\r\n")
    handler.wfile.flush()


def _run_fixture_download(
    module: ModuleType,
    tmp_path: Path,
    url: str,
    *,
    script_transform: Callable[[str], str] | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    archive = tmp_path / "fixtures.tar.gz"
    part = archive.with_suffix(archive.suffix + ".part")
    script = module._FIXTURE_DOWNLOAD_SCRIPT.format(
        url=url, archive=str(archive), hf_dataset="claw-eval/Claw-Eval"
    )
    if script_transform is not None:
        script = script_transform(script)
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        env=env,
        check=False,
    )
    return result, archive, part


def _make_payload(size: int) -> bytes:
    chunk = b"0123456789abcdef"
    return (chunk * (size // len(chunk) + 1))[:size]


def test_partial_206_subrange_completes_via_multirange_resume(tmp_path: Path) -> None:
    module = _load_setup_env("setup_env_206_multirange_ok")
    body = _make_payload(1000)
    archive = tmp_path / "fixtures.tar.gz"
    part = archive.with_suffix(archive.suffix + ".part")
    part.write_bytes(body[:100])

    def responder(
        handler: BaseHTTPRequestHandler, _idx: int, range_header: str | None
    ) -> None:
        assert range_header and range_header.startswith("bytes=")
        start = int(range_header[len("bytes=") :].split("-", 1)[0])
        end = min(start + 99, len(body) - 1)
        payload = body[start : end + 1]
        handler.send_response(206)
        handler.send_header("Content-Range", f"bytes {start}-{end}/{len(body)}")
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(payload)

    with _ScriptedFixtureServer(responder) as server:
        result, archive, part = _run_fixture_download(module, tmp_path, server.url)
        assert result.returncode == 0, result.stdout + result.stderr
        assert server.ranges == [f"bytes={offset}-" for offset in range(100, 1000, 100)]
    assert archive.exists()
    assert archive.read_bytes() == body
    assert not part.exists()


@pytest.mark.parametrize(
    "followup_mode",
    [
        "followup_503",
        "followup_same_range_stall",
        "followup_size_changed",
        "followup_416_shrunk",
    ],
)
def test_partial_206_subrange_stalled_or_failing_keeps_part_without_promoting(
    tmp_path: Path, followup_mode: str
) -> None:
    module = _load_setup_env(f"setup_env_206_stall_{followup_mode}")
    body = _make_payload(1000)
    archive = tmp_path / "fixtures.tar.gz"
    part = archive.with_suffix(archive.suffix + ".part")
    part.write_bytes(body[:100])

    def responder(
        handler: BaseHTTPRequestHandler, idx: int, range_header: str | None
    ) -> None:
        if idx == 0:
            payload = body[100:200]
            handler.send_response(206)
            handler.send_header("Content-Range", f"bytes 100-199/{len(body)}")
            handler.send_header("Content-Length", str(len(payload)))
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(payload)
            return
        if followup_mode == "followup_503":
            handler.send_response(503)
            handler.send_header("Content-Length", "0")
            handler.send_header("Connection", "close")
            handler.end_headers()
        elif followup_mode == "followup_same_range_stall":
            payload = body[100:200]
            handler.send_response(206)
            handler.send_header("Content-Range", f"bytes 100-199/{len(body)}")
            handler.send_header("Content-Length", str(len(payload)))
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(payload)
        elif followup_mode == "followup_size_changed":
            payload = body[200:300]
            handler.send_response(206)
            handler.send_header("Content-Range", "bytes 200-299/1500")
            handler.send_header("Content-Length", str(len(payload)))
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(payload)
        elif followup_mode == "followup_416_shrunk":
            handler.send_response(416)
            handler.send_header("Content-Range", "bytes */200")
            handler.send_header("Content-Length", "0")
            handler.send_header("Connection", "close")
            handler.end_headers()

    with _ScriptedFixtureServer(responder) as server:
        result, archive, part = _run_fixture_download(module, tmp_path, server.url)
        assert result.returncode != 0, result.stdout + result.stderr
        assert len(server.ranges) == 2
        assert server.ranges == ["bytes=100-", "bytes=200-"]
    assert not archive.exists()
    assert part.exists()
    assert part.read_bytes() == body[:200]


def test_partial_206_chunk_cap_prevents_unbounded_resume_loop(tmp_path: Path) -> None:
    module = _load_setup_env("setup_env_206_cap")
    body = _make_payload(1000)
    archive = tmp_path / "fixtures.tar.gz"
    part = archive.with_suffix(archive.suffix + ".part")
    part.write_bytes(body[:100])

    def responder(
        handler: BaseHTTPRequestHandler, _idx: int, range_header: str | None
    ) -> None:
        assert range_header and range_header.startswith("bytes=")
        start = int(range_header[len("bytes=") :].split("-", 1)[0])
        end = min(start + 9, len(body) - 1)
        payload = body[start : end + 1]
        handler.send_response(206)
        handler.send_header("Content-Range", f"bytes {start}-{end}/{len(body)}")
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(payload)

    with _ScriptedFixtureServer(responder) as server:
        result, archive, part = _run_fixture_download(
            module,
            tmp_path,
            server.url,
            script_transform=lambda s: s.replace(
                "MAX_RANGE_REQUESTS = 4096", "MAX_RANGE_REQUESTS = 3"
            ),
        )
        assert result.returncode != 0, result.stdout + result.stderr
        assert len(server.ranges) == 3
    assert not archive.exists()
    assert part.exists()
    assert part.read_bytes() == body[:130]


@pytest.mark.parametrize("empty_mode", ["content_length_zero", "chunked_zero"])
def test_empty_http_200_rejected_and_cleans_empty_part(
    tmp_path: Path, empty_mode: str
) -> None:
    module = _load_setup_env(f"setup_env_empty_200_{empty_mode}")

    def responder(
        handler: BaseHTTPRequestHandler, _idx: int, _range_header: str | None
    ) -> None:
        handler.send_response(200)
        if empty_mode == "content_length_zero":
            handler.send_header("Content-Length", "0")
            handler.send_header("Connection", "close")
            handler.end_headers()
        else:
            handler.send_header("Transfer-Encoding", "chunked")
            handler.send_header("Connection", "close")
            handler.end_headers()
            _send_chunked(handler, [])

    with _ScriptedFixtureServer(responder) as server:
        result, archive, part = _run_fixture_download(module, tmp_path, server.url)
        assert result.returncode != 0, result.stdout + result.stderr
    assert not archive.exists()
    assert not part.exists()


@pytest.mark.parametrize("drop_at", [0, (1 << 20) + 128])
def test_truncated_http_200_raw_tcp_drop_does_not_promote(
    tmp_path: Path, drop_at: int
) -> None:
    module = _load_setup_env(f"setup_env_trunc_200_tcp_{drop_at}")
    total_len = (2 << 20) if drop_at else 1000
    body = _make_payload(drop_at)
    raw_resp = (
        f"HTTP/1.1 200 OK\r\n"
        f"Content-Length: {total_len}\r\n"
        f"Connection: close\r\n"
        f"\r\n"
    ).encode("ascii") + body
    with _RawTcpServer(raw_resp) as server:
        result, archive, part = _run_fixture_download(module, tmp_path, server.url)
        assert result.returncode != 0, result.stdout + result.stderr
    assert not archive.exists()
    if drop_at == 0:
        assert not part.exists()
    else:
        assert part.exists()
        assert part.stat().st_size > 0
        assert body.startswith(part.read_bytes())


def test_truncated_http_200_nonraising_stream_rejected_by_length_check(
    tmp_path: Path,
) -> None:
    module = _load_setup_env("setup_env_trunc_200_nonraising")
    body = _make_payload(500)
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    (shim_dir / "sitecustomize.py").write_text(
        "import contextlib, httpx\n"
        "_orig_stream = httpx.stream\n"
        "@contextlib.contextmanager\n"
        "def _trunc_stream(*args, **kwargs):\n"
        "    with _orig_stream(*args, **kwargs) as resp:\n"
        "        orig_iter = resp.iter_bytes\n"
        "        def _short_iter(chunk_size=None):\n"
        "            sent = 0\n"
        "            for c in orig_iter(chunk_size=chunk_size):\n"
        "                take = min(len(c), 200 - sent)\n"
        "                if take > 0:\n"
        "                    sent += take\n"
        "                    yield c[:take]\n"
        "                if sent >= 200:\n"
        "                    break\n"
        "        resp.iter_bytes = _short_iter\n"
        "        yield resp\n"
        "httpx.stream = _trunc_stream\n",
        encoding="utf-8",
    )

    def responder(
        handler: BaseHTTPRequestHandler, _idx: int, _range_header: str | None
    ) -> None:
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(body)

    with _ScriptedFixtureServer(responder) as server:
        existing_py = os.environ.get("PYTHONPATH", "")
        py_path = f"{shim_dir}{os.pathsep}{existing_py}" if existing_py else str(shim_dir)
        result, archive, part = _run_fixture_download(
            module, tmp_path, server.url, extra_env={"PYTHONPATH": py_path}
        )
        assert result.returncode != 0, result.stdout + result.stderr
    assert not archive.exists()
    assert part.exists()
    assert part.read_bytes() == body[:200]


def test_truncated_http_206_chunked_body_rejected_without_promoting(
    tmp_path: Path,
) -> None:
    module = _load_setup_env("setup_env_trunc_206_chunked")
    body = _make_payload(200)
    archive = tmp_path / "fixtures.tar.gz"
    part = archive.with_suffix(archive.suffix + ".part")
    part.write_bytes(body[:100])

    def responder(
        handler: BaseHTTPRequestHandler, _idx: int, _range_header: str | None
    ) -> None:
        handler.send_response(206)
        handler.send_header("Content-Range", "bytes 100-199/200")
        handler.send_header("Transfer-Encoding", "chunked")
        handler.send_header("Connection", "close")
        handler.end_headers()
        _send_chunked(handler, [body[100:140]])

    with _ScriptedFixtureServer(responder) as server:
        result, archive, part = _run_fixture_download(module, tmp_path, server.url)
        assert result.returncode != 0, result.stdout + result.stderr
    assert not archive.exists()
    assert part.exists()
    assert part.read_bytes() == body[:140]


def test_overlong_http_206_chunked_body_rejected_without_promoting(
    tmp_path: Path,
) -> None:
    module = _load_setup_env("setup_env_overlong_206_chunked")
    body = _make_payload(250)
    archive = tmp_path / "fixtures.tar.gz"
    part = archive.with_suffix(archive.suffix + ".part")
    part.write_bytes(body[:100])

    def responder(
        handler: BaseHTTPRequestHandler, _idx: int, _range_header: str | None
    ) -> None:
        handler.send_response(206)
        handler.send_header("Content-Range", "bytes 100-199/200")
        handler.send_header("Transfer-Encoding", "chunked")
        handler.send_header("Connection", "close")
        handler.end_headers()
        _send_chunked(handler, [body[100:160], body[160:220]])

    with _ScriptedFixtureServer(responder) as server:
        result, archive, part = _run_fixture_download(module, tmp_path, server.url)
        assert result.returncode != 0, result.stdout + result.stderr
    assert not archive.exists()
    assert part.exists()
    assert part.stat().st_size <= 200


@pytest.mark.parametrize(
    ("case_name", "content_range"),
    [
        ("unknown_total", "bytes 100-199/*"),
        ("reversed_bounds", "bytes 100-50/1000"),
        ("end_equals_total", "bytes 100-1000/1000"),
        ("end_exceeds_total", "bytes 100-1050/1000"),
        ("missing_total", "bytes 100-199"),
        ("non_numeric_end", "bytes 100-xyz/1000"),
        ("zero_total", "bytes 0-0/0"),
        ("malformed_header", "invalid-range"),
        ("wrong_unit", "items 100-199/1000"),
        ("non_ascii_digits", "bytes 100-199/100\xb2"),
    ],
)
def test_invalid_206_content_range_rejected_without_promoting(
    tmp_path: Path, case_name: str, content_range: str
) -> None:
    module = _load_setup_env(f"setup_env_bad_cr_{case_name}")
    body = _make_payload(1000)
    archive = tmp_path / "fixtures.tar.gz"
    part = archive.with_suffix(archive.suffix + ".part")
    part.write_bytes(body[:100])

    def responder(
        handler: BaseHTTPRequestHandler, _idx: int, range_header: str | None
    ) -> None:
        if range_header:
            payload = body[100:200]
            handler.send_response(206)
            handler.send_header("Content-Range", content_range)
            handler.send_header("Content-Length", str(len(payload)))
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(payload)
            return
        # Ensure invalid 206 Content-Range does NOT silently fall back to 200
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(body)

    with _ScriptedFixtureServer(responder) as server:
        result, archive, part = _run_fixture_download(module, tmp_path, server.url)
        assert result.returncode != 0, result.stdout + result.stderr
        assert len(server.ranges) == 1
    assert not archive.exists()
    assert part.read_bytes() == body[:100]


@pytest.mark.parametrize(
    ("case_name", "payload_len"),
    [
        ("shorter_than_range", 50),
        ("longer_than_range", 120),
    ],
)
def test_206_content_length_mismatch_rejected_without_promoting(
    tmp_path: Path, case_name: str, payload_len: int
) -> None:
    module = _load_setup_env(f"setup_env_cl_mismatch_{case_name}")
    body = _make_payload(300)
    archive = tmp_path / "fixtures.tar.gz"
    part = archive.with_suffix(archive.suffix + ".part")
    part.write_bytes(body[:100])

    def responder(
        handler: BaseHTTPRequestHandler, _idx: int, _range_header: str | None
    ) -> None:
        payload = body[100 : 100 + payload_len]
        handler.send_response(206)
        handler.send_header("Content-Range", "bytes 100-199/200")
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(payload)

    with _ScriptedFixtureServer(responder) as server:
        result, archive, part = _run_fixture_download(module, tmp_path, server.url)
        assert result.returncode != 0, result.stdout + result.stderr
    assert not archive.exists()
    assert part.read_bytes() == body[:100]


@pytest.mark.parametrize(
    "bad_cl",
    ["-5", "abc", "", "100, 200", "10\xb2"],
)
def test_invalid_http_200_content_length_rejected(
    tmp_path: Path, bad_cl: str
) -> None:
    module = _load_setup_env(f"setup_env_bad_cl_{abs(hash(bad_cl))}")
    body = _make_payload(100)
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    (shim_dir / "sitecustomize.py").write_text(
        "import contextlib, httpx\n"
        f"_BAD_CL = {bad_cl!r}\n"
        "class _FakeResp:\n"
        "    status_code = 200\n"
        "    def __init__(self):\n"
        "        self.headers = httpx.Headers([('content-length', _BAD_CL)], encoding='latin-1')\n"
        "    def iter_bytes(self, chunk_size=None):\n"
        f"        yield {body!r}\n"
        "@contextlib.contextmanager\n"
        "def _fake_stream(*args, **kwargs):\n"
        "    yield _FakeResp()\n"
        "httpx.stream = _fake_stream\n",
        encoding="utf-8",
    )
    existing_py = os.environ.get("PYTHONPATH", "")
    py_path = f"{shim_dir}{os.pathsep}{existing_py}" if existing_py else str(shim_dir)
    result, archive, part = _run_fixture_download(
        module,
        tmp_path,
        "http://127.0.0.1:9/fixtures.tar.gz",
        extra_env={"PYTHONPATH": py_path},
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "Content-Length" in result.stdout, result.stdout + result.stderr
    assert not archive.exists()
    assert not part.exists()


@pytest.mark.parametrize("completion_mode", ["http_200", "http_416_complete"])
def test_fsync_precedes_atomic_replace_before_publishing(
    tmp_path: Path, completion_mode: str
) -> None:
    module = _load_setup_env(f"setup_env_fsync_{completion_mode}")
    body = _make_payload(256)
    archive = tmp_path / "fixtures.tar.gz"
    part = archive.with_suffix(archive.suffix + ".part")
    if completion_mode == "http_416_complete":
        part.write_bytes(body)

    events_file = tmp_path / "events.log"
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    (shim_dir / "sitecustomize.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        f"_LOG = Path({str(events_file)!r})\n"
        "_orig_fsync = os.fsync\n"
        "_orig_replace = Path.replace\n"
        "def _rec(evt):\n"
        "    with open(_LOG, 'a', encoding='utf-8') as f:\n"
        "        f.write(evt + '\\n')\n"
        "def _wrapped_fsync(fd):\n"
        "    _rec('fsync')\n"
        "    return _orig_fsync(fd)\n"
        "def _wrapped_replace(self, target):\n"
        "    _rec(f'replace:{self.name}->{Path(target).name}')\n"
        "    return _orig_replace(self, target)\n"
        "os.fsync = _wrapped_fsync\n"
        "Path.replace = _wrapped_replace\n",
        encoding="utf-8",
    )

    def responder(
        handler: BaseHTTPRequestHandler, _idx: int, range_header: str | None
    ) -> None:
        if completion_mode == "http_416_complete" and range_header:
            handler.send_response(416)
            handler.send_header("Content-Range", f"bytes */{len(body)}")
            handler.send_header("Content-Length", "0")
            handler.send_header("Connection", "close")
            handler.end_headers()
            return
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(body)

    with _ScriptedFixtureServer(responder) as server:
        existing_py = os.environ.get("PYTHONPATH", "")
        py_path = f"{shim_dir}{os.pathsep}{existing_py}" if existing_py else str(shim_dir)
        result, archive, part = _run_fixture_download(
            module, tmp_path, server.url, extra_env={"PYTHONPATH": py_path}
        )
        assert result.returncode == 0, result.stdout + result.stderr

    events = events_file.read_text(encoding="utf-8").splitlines()
    assert "fsync" in events
    replace_idx = events.index("replace:fixtures.tar.gz.part->fixtures.tar.gz")
    assert events.index("fsync") < replace_idx
    assert archive.read_bytes() == body
    assert not part.exists()


def test_ondisk_size_mismatch_before_replace_aborts_publish(tmp_path: Path) -> None:
    module = _load_setup_env("setup_env_ondisk_mismatch")
    body = _make_payload(256)
    archive = tmp_path / "fixtures.tar.gz"
    part = archive.with_suffix(archive.suffix + ".part")

    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    (shim_dir / "sitecustomize.py").write_text(
        "import os\n"
        f"from pathlib import Path\n"
        f"_PART = Path({str(part)!r})\n"
        "_orig_fsync = os.fsync\n"
        "def _tamper_fsync(fd):\n"
        "    res = _orig_fsync(fd)\n"
        "    os.ftruncate(fd, 100)\n"
        "    return res\n"
        "os.fsync = _tamper_fsync\n",
        encoding="utf-8",
    )

    def responder(
        handler: BaseHTTPRequestHandler, _idx: int, _range_header: str | None
    ) -> None:
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(body)

    with _ScriptedFixtureServer(responder) as server:
        existing_py = os.environ.get("PYTHONPATH", "")
        py_path = f"{shim_dir}{os.pathsep}{existing_py}" if existing_py else str(shim_dir)
        result, archive, part = _run_fixture_download(
            module, tmp_path, server.url, extra_env={"PYTHONPATH": py_path}
        )
        assert result.returncode != 0, result.stdout + result.stderr
    assert not archive.exists()
    assert part.exists()
    assert part.stat().st_size == 100


def test_206_wrong_start_on_first_attempt_restarts_from_zero(tmp_path: Path) -> None:
    module = _load_setup_env("setup_env_206_restart_from_zero")
    body = _make_payload(400)
    archive = tmp_path / "fixtures.tar.gz"
    part = archive.with_suffix(archive.suffix + ".part")
    part.write_bytes(body[:100])

    def responder(
        handler: BaseHTTPRequestHandler, _idx: int, range_header: str | None
    ) -> None:
        if range_header:
            payload = body[50:200]
            handler.send_response(206)
            handler.send_header("Content-Range", f"bytes 50-199/{len(body)}")
            handler.send_header("Content-Length", str(len(payload)))
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(payload)
            return
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(body)

    with _ScriptedFixtureServer(responder) as server:
        result, archive, part = _run_fixture_download(module, tmp_path, server.url)
        assert result.returncode == 0, result.stdout + result.stderr
        assert server.ranges == ["bytes=100-", None]
    assert archive.read_bytes() == body
    assert not part.exists()


@pytest.mark.parametrize("mode", ["full_200_cl", "full_200_chunked", "full_206_resume"])
def test_happy_paths_publish_verified_archive(tmp_path: Path, mode: str) -> None:
    module = _load_setup_env(f"setup_env_happy_{mode}")
    body = _make_payload(512)
    archive = tmp_path / "fixtures.tar.gz"
    part = archive.with_suffix(archive.suffix + ".part")
    if mode == "full_206_resume":
        part.write_bytes(body[:128])

    def responder(
        handler: BaseHTTPRequestHandler, _idx: int, range_header: str | None
    ) -> None:
        if mode == "full_206_resume":
            assert range_header == "bytes=128-"
            payload = body[128:]
            handler.send_response(206)
            handler.send_header(
                "Content-Range", f"bytes 128-{len(body) - 1}/{len(body)}"
            )
            handler.send_header("Content-Length", str(len(payload)))
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(payload)
            return
        handler.send_response(200)
        if mode == "full_200_cl":
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(body)
        else:
            handler.send_header("Transfer-Encoding", "chunked")
            handler.send_header("Connection", "close")
            handler.end_headers()
            _send_chunked(handler, [body[:200], body[200:]])

    with _ScriptedFixtureServer(responder) as server:
        result, archive, part = _run_fixture_download(module, tmp_path, server.url)
        assert result.returncode == 0, result.stdout + result.stderr
    assert archive.read_bytes() == body
    assert not part.exists()
