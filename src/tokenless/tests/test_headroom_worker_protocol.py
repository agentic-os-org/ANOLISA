"""Protocol tests for the resident L2 headroom worker.

Spawns ``benchmark/l2-module/assets/worker/headroom_worker.py`` as a subprocess
with a minimal stub ``headroom`` package on PYTHONPATH (the worker normally
runs inside the headroom venv, which this test environment does not have) and
drives the documented line-delimited JSON protocol.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

WORKER = (
    Path(__file__).resolve().parents[1]
    / "benchmark"
    / "l2-module"
    / "assets"
    / "worker"
    / "headroom_worker.py"
)

_ROUTER_STUB = '''\
from types import SimpleNamespace


class ContentRouter:
    def __init__(self, config=None, observer=None):
        pass

    def compress(self, content, context=""):
        return SimpleNamespace(
            compressed=content,
            strategy_used="stub",
            total_original_tokens=len(content),
            total_compressed_tokens=len(content),
        )
'''


@pytest.fixture()
def worker_env(tmp_path: Path) -> dict[str, str]:
    stub_root = tmp_path / "stubs"
    transforms = stub_root / "headroom" / "transforms"
    transforms.mkdir(parents=True)
    (transforms / "content_router.py").write_text(_ROUTER_STUB, encoding="utf-8")
    (stub_root / "headroom" / "__init__.py").touch()
    (transforms / "__init__.py").touch()
    return dict(os.environ, PYTHONPATH=str(stub_root))


@pytest.fixture()
def worker(worker_env: dict[str, str]):
    proc = subprocess.Popen(
        [sys.executable, str(WORKER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=worker_env,
    )
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.stdin.close()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


def _read(proc: subprocess.Popen) -> dict:
    line = proc.stdout.readline()
    assert line, "worker produced no response line (died or hung)"
    return json.loads(line)


def _send(proc: subprocess.Popen, obj) -> None:
    proc.stdin.write(json.dumps(obj) + "\n")
    proc.stdin.flush()


def test_handshake_ready(worker):
    handshake = _read(worker)
    assert handshake["ready"] is True


def test_unparseable_request_gets_error_response_and_worker_survives(worker):
    _read(worker)  # handshake

    proc_stdin = worker.stdin
    proc_stdin.write("{not json\n")
    proc_stdin.flush()
    resp = _read(worker)
    assert resp.get("error")

    _send(worker, {"id": "ok3", "content": "x", "context": ""})
    resp = _read(worker)
    assert resp["id"] == "ok3"
    assert "error" not in resp


def test_decoder_limits_preserve_next_request(worker_env: dict[str, str]) -> None:
    # Decoder limits vary by Python build. Exercise both failures in one process.
    bootstrap = """\
import json
import runpy
import sys
from unittest.mock import patch

decode = json.loads

def limited(line):
    if line == "deep":
        raise RecursionError("depth")
    if line == "large":
        raise ValueError("digits")
    return decode(line)

with patch.object(json, "loads", side_effect=limited):
    runpy.run_path(sys.argv[1], run_name="__main__")
"""
    valid = json.dumps({"id": "next", "content": "hello"})
    result = subprocess.run(
        [sys.executable, "-c", bootstrap, str(WORKER)],
        input=f"deep\nlarge\n{valid}\n",
        env=worker_env,
        text=True,
        capture_output=True,
        timeout=10,
        check=True,
    )
    ready, deep, large, followup = map(json.loads, result.stdout.splitlines())
    assert ready["ready"] is True
    for response in (deep, large):
        assert response["id"] is None
        assert response["error"].startswith("bad request:")
    assert followup["id"] == "next"
    assert "error" not in followup


def test_non_object_request_gets_error_response_and_worker_survives(worker):
    _read(worker)  # handshake

    _send(worker, {"id": "ok1", "content": "hello", "context": ""})
    resp = _read(worker)
    assert resp["id"] == "ok1"
    assert "error" not in resp

    # Valid JSON, but not an object: the protocol must answer with an error
    # line, not kill the resident worker.
    worker.stdin.write("[1, 2, 3]\n")
    worker.stdin.flush()
    resp = _read(worker)
    assert resp.get("error")

    # A top-level JSON string takes the same non-object path.
    worker.stdin.write('"just a string"\n')
    worker.stdin.flush()
    resp = _read(worker)
    assert resp.get("error")

    # The worker must still be alive and answering subsequent requests.
    _send(worker, {"id": "ok2", "content": "again", "context": ""})
    resp = _read(worker)
    assert resp["id"] == "ok2"
    assert "error" not in resp
