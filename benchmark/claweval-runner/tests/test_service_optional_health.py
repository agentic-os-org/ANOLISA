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

"""A missing health URL does not mean a declared process already exists."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from ce_runner import parallel
from ce_runner.mcp_mock_services import MockServiceManager


def _task(tmp_path: Path, health: str | None) -> Path:
    service = {
        "name": "contacts",
        "port": 9103,
        "command": "python service.py",
        "ready_timeout": 0,
    }
    if health is not None:
        service["health_check"] = health
    path = tmp_path / "tasks" / "T001" / "task.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump({"services": [service]}), encoding="utf-8")
    return path


@pytest.mark.parametrize("launcher", ["parallel", "mcp"])
@pytest.mark.parametrize("health", [None, ""])
def test_services_without_health_urls_start_without_probing(
    tmp_path: Path, launcher: str, health: str | None
) -> None:
    path = _task(tmp_path, health)
    with (
        patch("subprocess.Popen") as popen,
        patch("httpx.post", side_effect=AssertionError("no empty URL probe")) as post,
        patch("httpx.get", side_effect=AssertionError("no empty URL probe")) as get,
        patch("time.sleep") as sleep,
    ):
        if launcher == "parallel":
            parallel.start_mock_services_with_offset(str(path), str(path.parent), 50)
        else:
            manager = MockServiceManager(path, port_offset=50)
            manager.start_all()
            assert manager.processes == [popen.return_value]

    popen.assert_called_once()
    assert popen.call_args.kwargs["env"]["PORT"] == "9153"
    post.assert_not_called()
    get.assert_not_called()
    sleep.assert_not_called()


@pytest.mark.parametrize("launcher", ["parallel", "mcp"])
@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://localhost:9103/health", "http://localhost:9153/health"),
        ("https://example.org/kb/search", "https://example.org/kb/search"),
    ],
)
def test_declared_healthy_services_are_reused(
    tmp_path: Path, launcher: str, url: str, expected: str
) -> None:
    path = _task(tmp_path, url)
    with (
        patch("subprocess.Popen") as popen,
        patch("httpx.post", return_value=SimpleNamespace(status_code=200)) as post,
    ):
        if launcher == "parallel":
            parallel.start_mock_services_with_offset(str(path), str(path.parent), 50)
        else:
            MockServiceManager(path, port_offset=50).start_all()

    popen.assert_not_called()
    expected_trust_env = not expected.startswith("http://localhost:")
    post.assert_called_once_with(
        expected, json={}, timeout=3, trust_env=expected_trust_env
    )


@pytest.mark.parametrize("launcher", ["parallel", "mcp"])
@pytest.mark.parametrize("status", [422, 503])
def test_unhealthy_declared_services_still_wait_for_readiness(
    tmp_path: Path, launcher: str, status: int
) -> None:
    path = _task(tmp_path, "http://localhost:9103/contacts/search")
    task = yaml.safe_load(path.read_text(encoding="utf-8"))
    task["services"][0]["ready_timeout"] = 1
    path.write_text(yaml.safe_dump(task), encoding="utf-8")
    with (
        patch("subprocess.Popen") as popen,
        patch(
            "httpx.post",
            side_effect=[
                SimpleNamespace(status_code=status),
                SimpleNamespace(status_code=200),
            ],
        ) as post,
        patch("time.sleep"),
    ):
        if launcher == "parallel":
            parallel.start_mock_services_with_offset(str(path), str(path.parent), 50)
        else:
            MockServiceManager(path, port_offset=50).start_all()

    popen.assert_called_once()
    assert post.call_count == 2
    assert all(
        call.args[0] == "http://localhost:9153/contacts/search"
        for call in post.call_args_list
    )


@pytest.mark.parametrize("launcher", ["parallel", "mcp"])
@pytest.mark.parametrize(
    ("host", "route"),
    [
        ("localhost", "/calendar/events"),
        ("127.0.0.1", "/contacts/search"),
        ("[::1]", "/kb/search?lang=en"),
    ],
)
def test_reuse_services_with_required_post_fields(
    tmp_path: Path, host: str, route: str, launcher: str
) -> None:
    # The pinned calendar accepts an absent body, but {} lacks a date.
    # Both search handlers require a query even when the body is absent.
    class Events(BaseModel):
        date: str

    class Search(BaseModel):
        query: str

    app = FastAPI()

    @app.post("/calendar/events")
    def events(body: Events | None = None):
        return []

    @app.post("/contacts/search")
    @app.post("/kb/search")
    def search(body: Search):
        return []

    path = _task(tmp_path, f"http://{host}:9103{route}")
    with TestClient(app) as client:

        def probe(url, *, timeout, trust_env=True, **kwargs):
            assert trust_env is False
            return client.post(route, **kwargs)

        with (
            patch("httpx.post", side_effect=probe) as post,
            patch("subprocess.Popen") as popen,
            patch("time.sleep"),
        ):
            if launcher == "parallel":
                parallel.start_mock_services_with_offset(
                    str(path), str(path.parent), 50
                )
            else:
                MockServiceManager(path, port_offset=50).start_all()

    popen.assert_not_called()
    post.assert_called_once()
    assert post.call_args.args[0] == f"http://{host}:9153{route}"
    assert post.call_args.kwargs["headers"]["X-Health-Check"] == "1"
