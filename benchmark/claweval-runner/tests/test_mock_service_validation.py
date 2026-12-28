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

"""Regression tests for mock service validation, startup, and reset integrity."""

from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
import yaml

from ce_runner import parallel
from ce_runner.mcp_mock_services import AuditHTTPServer, MockServiceManager


def _write_task(tmp_path: Path, data: dict[str, object]) -> Path:
    path = tmp_path / "tasks" / "T001" / "task.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _base_service(**overrides: object) -> dict[str, object]:
    svc: dict[str, object] = {
        "name": "svc",
        "port": 9100,
        "command": "python server.py",
    }
    svc.update(overrides)
    return svc


# ── 1. Path traversal & symlink escape in MockServiceManager ─────────────────


def test_manager_start_rejects_tasks_dotdot_traversal_before_spawn(
    tmp_path: Path,
) -> None:
    path = _write_task(
        tmp_path,
        {"services": [_base_service(env={"SECRET": "tasks/../outside_secret.txt"})]},
    )
    mgr = MockServiceManager(path)
    with (
        patch("ce_runner.mcp_mock_services.subprocess.Popen") as popen,
        pytest.raises(ValueError, match="escapes tasks directory"),
    ):
        mgr.start_all()
    popen.assert_not_called()


def test_manager_start_rejects_tasks_symlink_escape_before_spawn(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    task_dir = tmp_path / "tasks" / "T001"
    task_dir.mkdir(parents=True, exist_ok=True)
    link = task_dir / "escape.txt"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable on this filesystem")

    path = _write_task(
        tmp_path,
        {"services": [_base_service(env={"SECRET": "tasks/T001/escape.txt"})]},
    )
    mgr = MockServiceManager(path)
    with (
        patch("ce_runner.mcp_mock_services.subprocess.Popen") as popen,
        pytest.raises(ValueError, match="escapes tasks directory"),
    ):
        mgr.start_all()
    popen.assert_not_called()


@pytest.mark.parametrize("offset", [0, 100])
@pytest.mark.parametrize("case", ["moved", "shared", "escape"])
def test_ocr_uses_selected_fixtures(tmp_path: Path, offset: int, case: str) -> None:
    original = "tasks/T001/fixtures"
    value = "tasks/shared/fixtures" if case == "shared" else original
    svc = _base_service(env={"OCR_FIXTURES": value, "DATA": original})
    path = _write_task(tmp_path, {"task_id": "T001", "services": [svc]})
    moved = path.parent.rename(path.parent.with_name("renamed"))
    path = moved / path.name
    (tmp_path / original).mkdir(parents=True)  # Old location may still exist.
    if case == "escape":
        try:
            (moved / "fixtures").symlink_to(tmp_path, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks unavailable on this filesystem")
    else:
        (moved / "fixtures").mkdir()

    def launch():
        if offset:
            parallel.start_mock_services_with_offset(str(path), str(moved), offset)
        else:
            MockServiceManager(path).start_all()

    with patch("subprocess.Popen") as popen:
        popen.return_value.poll.return_value = None
        if case == "escape":
            with pytest.raises(ValueError, match="escapes tasks directory"):
                launch()
            popen.assert_not_called()
            return
        launch()
    env = popen.call_args.kwargs["env"]
    expected = tmp_path / value if case == "shared" else moved / "fixtures"
    assert env["OCR_FIXTURES"] == str(expected.resolve())
    assert env["DATA"] == str((tmp_path / original).resolve())


def test_manager_start_resolves_contained_tasks_env_path(tmp_path: Path) -> None:
    data_file = tmp_path / "tasks" / "T001" / "data.json"
    data_file.parent.mkdir(parents=True, exist_ok=True)
    data_file.write_text("{}", encoding="utf-8")
    path = _write_task(
        tmp_path,
        {"services": [_base_service(env={"DATA": "tasks/T001/data.json"})]},
    )
    mgr = MockServiceManager(path)
    proc = MagicMock()
    proc.poll.return_value = None
    with patch(
        "ce_runner.mcp_mock_services.subprocess.Popen", return_value=proc
    ) as popen:
        mgr.start_all()
    assert popen.call_args.kwargs["env"]["DATA"] == os.path.realpath(str(data_file))


# ── 2. Config validation before spawn in MockServiceManager ──────────────────


@pytest.mark.parametrize("bad_offset", [True, False, "50", 1.5, -1])
def test_manager_rejects_invalid_port_offset(
    tmp_path: Path, bad_offset: object
) -> None:
    path = _write_task(tmp_path, {"services": []})
    with pytest.raises(ValueError, match="port_offset"):
        MockServiceManager(path, port_offset=bad_offset)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_services", ["not-a-list", {"name": "svc"}, 123, False])
def test_manager_rejects_non_list_services(
    tmp_path: Path, bad_services: object
) -> None:
    path = _write_task(tmp_path, {"services": bad_services})
    with pytest.raises(ValueError, match="services"):
        MockServiceManager(path)


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"name": ""}, "non-empty string 'name'"),
        ({"name": 42}, "non-empty string 'name'"),
        ({"port": True}, "integer 'port'"),
        ({"port": False}, "integer 'port'"),
        ({"port": "9100"}, "integer 'port'"),
        ({"port": 65536}, "outside 1..65535"),
        ({"command": ""}, "command"),
        ({"command": "   "}, "command"),
        ({"command": []}, "command"),
        ({"command": 123}, "command"),
        ({"env": ["A=1"]}, "env must be a mapping"),
        ({"env": "A=1"}, "env must be a mapping"),
        ({"ready_timeout": "10"}, "ready_timeout"),
        ({"ready_timeout": True}, "ready_timeout"),
        ({"ready_timeout": -1}, "ready_timeout"),
        ({"ready_timeout": float("nan")}, "ready_timeout"),
        ({"ready_timeout": float("inf")}, "ready_timeout"),
        ({"health_check": 123}, "health_check"),
        ({"health_check": ["http://localhost:9100/health"]}, "health_check"),
        ({"reset_endpoint": 123}, "reset_endpoint"),
        ({"reset_endpoint": ["http://localhost:9100/reset"]}, "reset_endpoint"),
    ],
)
def test_manager_start_validates_service_config_before_spawn(
    tmp_path: Path, overrides: dict[str, object], match: str
) -> None:
    path = _write_task(tmp_path, {"services": [_base_service(**overrides)]})
    mgr = MockServiceManager(path)
    with (
        patch("ce_runner.mcp_mock_services.subprocess.Popen") as popen,
        pytest.raises(ValueError, match=match),
    ):
        mgr.start_all()
    popen.assert_not_called()


def test_manager_start_rejects_shifted_port_overflow_before_spawn(
    tmp_path: Path,
) -> None:
    path = _write_task(tmp_path, {"services": [_base_service(port=65530)]})
    mgr = MockServiceManager(path, port_offset=50)
    with (
        patch("ce_runner.mcp_mock_services.subprocess.Popen") as popen,
        pytest.raises(ValueError, match="outside 1..65535"),
    ):
        mgr.start_all()
    popen.assert_not_called()


# ── 3. Startup failure & zombie cleanup in MockServiceManager ────────────────


def test_manager_start_raises_and_cleans_up_when_no_health_process_exits(
    tmp_path: Path,
) -> None:
    path = _write_task(
        tmp_path,
        {
            "services": [
                _base_service(name="first", port=9100),
                _base_service(name="second", port=9101),
            ]
        },
    )
    mgr = MockServiceManager(path)
    proc_first = MagicMock()
    proc_first.poll.return_value = None
    proc_second = MagicMock()
    proc_second.poll.return_value = 7

    with (
        patch(
            "ce_runner.mcp_mock_services.subprocess.Popen",
            side_effect=[proc_first, proc_second],
        ),
        pytest.raises(RuntimeError, match="second.*code 7"),
    ):
        mgr.start_all()

    proc_second.terminate.assert_called_once()
    proc_first.terminate.assert_called_once()
    assert mgr.processes == []


def test_manager_start_raises_and_cleans_up_on_health_exit_and_timeout(
    tmp_path: Path,
) -> None:
    path = _write_task(
        tmp_path,
        {
            "services": [
                _base_service(
                    name="api",
                    port=9100,
                    health_check="http://127.0.0.1:9100/health",
                    ready_timeout=0,
                )
            ]
        },
    )
    mgr = MockServiceManager(path)

    dead_proc = MagicMock()
    dead_proc.poll.return_value = 2
    with (
        patch.object(mgr, "_is_healthy", return_value=False),
        patch.object(mgr, "_wait_health", return_value=False),
        patch("ce_runner.mcp_mock_services.subprocess.Popen", return_value=dead_proc),
        patch("ce_runner.mcp_mock_services.time.sleep"),
        pytest.raises(RuntimeError, match="api.*code 2"),
    ):
        mgr.start_all()
    dead_proc.terminate.assert_called_once()
    assert mgr.processes == []

    hung_proc = MagicMock()
    hung_proc.poll.return_value = None
    with (
        patch.object(mgr, "_is_healthy", return_value=False),
        patch.object(mgr, "_wait_health", return_value=False),
        patch("ce_runner.mcp_mock_services.subprocess.Popen", return_value=hung_proc),
        patch("ce_runner.mcp_mock_services.time.sleep"),
        pytest.raises(RuntimeError, match="api.*healthy"),
    ):
        mgr.start_all()
    hung_proc.terminate.assert_called_once()
    assert mgr.processes == []


# ── 4. Failed /reset preserves audit state and returns 502 ───────────────────


@pytest.mark.parametrize(
    "effect",
    [
        SimpleNamespace(status_code=500),
        httpx.ConnectError("connection refused"),
    ],
)
def test_reset_service_failure_preserves_audit_and_uses_trust_env_false(
    tmp_path: Path, effect: object
) -> None:
    path = _write_task(
        tmp_path,
        {
            "services": [
                _base_service(
                    name="rss",
                    port=9109,
                    reset_endpoint="http://127.0.0.1:9109/rss/reset",
                )
            ]
        },
    )
    mgr = MockServiceManager(path, port_offset=50)
    mgr._audit_log = [
        {
            "tool": "rss_list",
            "url": "http://127.0.0.1:9159/rss/list",
            "request": {},
            "response": {},
            "timestamp": time.time(),
        }
    ]
    kwargs = (
        {"side_effect": effect}
        if isinstance(effect, Exception)
        else {"return_value": effect}
    )
    with (
        patch("ce_runner.mcp_mock_services.httpx.post", **kwargs) as post,
        pytest.raises(RuntimeError, match="rss"),
    ):
        mgr.reset_service("rss")

    assert post.call_args.args[0] == "http://127.0.0.1:9159/rss/reset"
    assert post.call_args.kwargs["trust_env"] is False
    assert len(mgr.audit_log) == 1


def test_reset_all_partial_failure_prunes_only_succeeded_and_raises(
    tmp_path: Path,
) -> None:
    path = _write_task(
        tmp_path,
        {
            "services": [
                _base_service(
                    name="ok_svc",
                    port=9100,
                    reset_endpoint="http://127.0.0.1:9100/ok/reset",
                ),
                _base_service(
                    name="bad_svc",
                    port=9101,
                    reset_endpoint="http://127.0.0.1:9101/bad/reset",
                ),
            ]
        },
    )
    mgr = MockServiceManager(path, port_offset=50)
    now = time.time()
    mgr._audit_log = [
        {
            "tool": "ok_call",
            "url": "http://127.0.0.1:9150/ok",
            "request": {},
            "response": {},
            "timestamp": now,
        },
        {
            "tool": "bad_call",
            "url": "http://127.0.0.1:9151/bad",
            "request": {},
            "response": {},
            "timestamp": now,
        },
        {
            "tool": "other_call",
            "url": "http://127.0.0.1:9199/other",
            "request": {},
            "response": {},
            "timestamp": now,
        },
    ]

    def fake_post(url: str, **kwargs: object) -> SimpleNamespace:
        assert kwargs["trust_env"] is False
        if ":9150/" in url:
            return SimpleNamespace(status_code=200)
        return SimpleNamespace(status_code=500)

    with (
        patch("ce_runner.mcp_mock_services.httpx.post", side_effect=fake_post),
        pytest.raises(RuntimeError, match="bad_svc.*500"),
    ):
        mgr.reset_all()

    assert [e["tool"] for e in mgr.audit_log] == ["bad_call", "other_call"]


def test_audit_http_server_returns_502_when_reset_fails(tmp_path: Path) -> None:
    path = _write_task(
        tmp_path,
        {
            "services": [
                _base_service(
                    name="rss",
                    port=9109,
                    reset_endpoint="http://127.0.0.1:9109/rss/reset",
                )
            ]
        },
    )
    mgr = MockServiceManager(path)
    mgr._audit_log = [
        {
            "tool": "rss_list",
            "url": "http://127.0.0.1:9109/rss/list",
            "request": {},
            "response": {},
            "timestamp": time.time(),
        }
    ]
    server = AuditHTTPServer(mgr, port=0)
    server.start()
    try:
        base = f"http://127.0.0.1:{server.server.server_address[1]}"
        with (
            patch(
                "ce_runner.mcp_mock_services.httpx.post",
                return_value=SimpleNamespace(status_code=500),
            ),
            httpx.Client(timeout=5, trust_env=False) as client,
        ):
            r_all = client.post(f"{base}/reset")
            assert r_all.status_code == 502
            assert "error" in r_all.json()

            r_svc = client.post(f"{base}/rss/reset")
            assert r_svc.status_code == 502
            assert "error" in r_svc.json()

        assert len(mgr.audit_log) == 1
    finally:
        server.stop()


def test_reset_endpoint_rejects_non_string_before_http(tmp_path: Path) -> None:
    path = _write_task(
        tmp_path,
        {"services": [_base_service(name="rss", port=9109, reset_endpoint=123)]},
    )
    mgr = MockServiceManager(path)
    with patch("ce_runner.mcp_mock_services.httpx.post") as post:
        with pytest.raises(ValueError, match="reset_endpoint"):
            mgr.reset_service("rss")
        with pytest.raises(ValueError, match="reset_endpoint"):
            mgr.reset_all()
    post.assert_not_called()


# ── 5. parallel.py port_offset, services, and URL field validation ───────────


@pytest.mark.parametrize("bad_offset", [True, False, "50", 1.5])
def test_parallel_start_rejects_non_int_port_offset(
    tmp_path: Path, bad_offset: object
) -> None:
    path = _write_task(tmp_path, {"services": [_base_service()]})
    with pytest.raises(ValueError, match="port_offset"):
        parallel.start_mock_services_with_offset(
            str(path), str(path.parent), bad_offset  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("bad_offset", [True, False, "50", 1.5, -1])
def test_parallel_reset_rejects_invalid_port_offset(
    tmp_path: Path, bad_offset: object
) -> None:
    path = _write_task(
        tmp_path,
        {"services": [{"name": "svc", "reset_endpoint": "http://127.0.0.1:9100/reset"}]},
    )
    with pytest.raises(ValueError, match="port_offset"):
        parallel.reset_services_with_offset(str(path), bad_offset)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_services", ["bad", {}, 123])
def test_parallel_rejects_non_list_services(
    tmp_path: Path, bad_services: object
) -> None:
    path = _write_task(tmp_path, {"services": bad_services})
    with pytest.raises(ValueError, match="services"):
        parallel.start_mock_services_with_offset(str(path), str(path.parent), 0)
    with pytest.raises(ValueError, match="services"):
        parallel.reset_services_with_offset(str(path), 0)


@pytest.mark.parametrize("field", ["health_check", "reset_endpoint"])
@pytest.mark.parametrize("bad_url", [123, ["http://127.0.0.1:9100/x"], True])
def test_parallel_rejects_non_string_url_fields(
    tmp_path: Path, field: str, bad_url: object
) -> None:
    path = _write_task(tmp_path, {"services": [_base_service(**{field: bad_url})]})
    with patch("ce_runner.parallel.subprocess.Popen") as popen:
        with pytest.raises(ValueError, match=field):
            parallel.start_mock_services_with_offset(str(path), str(path.parent), 0)
        with pytest.raises(ValueError, match=field):
            parallel.reset_services_with_offset(str(path), 0)
    popen.assert_not_called()


# ── 6. Fixup regressions: atomic reset shift, 400 on ValueError, NO_PROXY ────


def test_reset_overflowing_shifted_endpoint_fails_atomically_before_http(
    tmp_path: Path,
) -> None:
    path = _write_task(
        tmp_path,
        {
            "services": [
                _base_service(
                    name="s1",
                    port=9100,
                    reset_endpoint="http://127.0.0.1:9100/reset",
                ),
                _base_service(
                    name="s2",
                    port=9101,
                    reset_endpoint="http://127.0.0.1:65530/reset",
                ),
            ]
        },
    )
    mgr = MockServiceManager(path, port_offset=50)
    with (
        patch("ce_runner.mcp_mock_services.httpx.post") as post,
        pytest.raises(ValueError, match="outside 1..65535"),
    ):
        mgr.reset_all()
    post.assert_not_called()

    with (
        patch("ce_runner.parallel.httpx.post") as post,
        pytest.raises(ValueError, match="outside 1..65535"),
    ):
        parallel.reset_services_with_offset(str(path), 50)
    post.assert_not_called()


def test_manager_start_validates_config_even_when_already_healthy(
    tmp_path: Path,
) -> None:
    path = _write_task(
        tmp_path,
        {
            "services": [
                _base_service(
                    name="api",
                    port=9100,
                    health_check="http://127.0.0.1:9100/health",
                    reset_endpoint="http://127.0.0.1:65530/reset",
                )
            ]
        },
    )
    mgr = MockServiceManager(path, port_offset=50)
    with (
        patch.object(mgr, "_is_healthy", return_value=True) as healthy,
        patch("ce_runner.mcp_mock_services.subprocess.Popen") as popen,
        pytest.raises(ValueError, match="outside 1..65535"),
    ):
        mgr.start_all()
    healthy.assert_not_called()
    popen.assert_not_called()


def test_audit_http_server_returns_400_on_reset_value_error(tmp_path: Path) -> None:
    path = _write_task(
        tmp_path,
        {
            "services": [
                _base_service(
                    name="rss",
                    port=9109,
                    reset_endpoint=123,
                )
            ]
        },
    )
    mgr = MockServiceManager(path)
    server = AuditHTTPServer(mgr, port=0)
    server.start()
    try:
        base = f"http://127.0.0.1:{server.server.server_address[1]}"
        with httpx.Client(timeout=5, trust_env=False) as client:
            r_all = client.post(f"{base}/reset")
            assert r_all.status_code == 400
            assert "reset_endpoint" in r_all.json()["error"]

            r_svc = client.post(f"{base}/rss/reset")
            assert r_svc.status_code == 400
            assert "reset_endpoint" in r_svc.json()["error"]
    finally:
        server.stop()


def test_stateless_service_reset_clears_audit_entries(tmp_path: Path) -> None:
    path = _write_task(
        tmp_path,
        {
            "services": [
                _base_service(name="stateless", port=9100, reset_endpoint=None),
                _base_service(name="other", port=9101, reset_endpoint=None),
            ]
        },
    )
    mgr = MockServiceManager(path, port_offset=50)
    now = time.time()
    mgr._audit_log = [
        {
            "tool": "s_call",
            "url": "http://127.0.0.1:9150/stateless",
            "request": {},
            "response": {},
            "timestamp": now,
        },
        {
            "tool": "o_call",
            "url": "http://127.0.0.1:9151/other",
            "request": {},
            "response": {},
            "timestamp": now,
        },
    ]
    with patch("ce_runner.mcp_mock_services.httpx.post") as post:
        assert mgr.reset_service("stateless") is True
        assert [e["tool"] for e in mgr.audit_log] == ["o_call"]
        mgr.reset_all()
        assert mgr.audit_log == []
    post.assert_not_called()


@pytest.mark.parametrize("launcher", ["mcp", "parallel"])
def test_no_proxy_cannot_be_blanked_by_task_env(
    tmp_path: Path, launcher: str
) -> None:
    path = _write_task(
        tmp_path,
        {
            "services": [
                _base_service(
                    env={"NO_PROXY": "", "no_proxy": "", "CUSTOM": "ok"},
                )
            ]
        },
    )
    proc = MagicMock()
    proc.poll.return_value = None
    if launcher == "mcp":
        mgr = MockServiceManager(path)
        with patch(
            "ce_runner.mcp_mock_services.subprocess.Popen", return_value=proc
        ) as popen:
            mgr.start_all()
    else:
        with patch(
            "ce_runner.parallel.subprocess.Popen", return_value=proc
        ) as popen:
            parallel.start_mock_services_with_offset(str(path), str(path.parent), 0)

    env = popen.call_args.kwargs["env"]
    assert env["NO_PROXY"] == "localhost,127.0.0.1,::1"
    assert env["no_proxy"] == "localhost,127.0.0.1,::1"
    assert env["CUSTOM"] == "ok"
