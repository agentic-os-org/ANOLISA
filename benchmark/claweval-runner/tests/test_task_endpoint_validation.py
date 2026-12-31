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

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from ce_runner import batch_runner, session_trace_converter, tool_injector
from ce_runner.mcp_mock_services import MockServiceManager
from ce_runner.task_endpoints import validate_tool_endpoints


@pytest.mark.parametrize(
    "task", [None, {}, {"tool_endpoints": None}]
)
def test_validate_tool_endpoints_accepts_missing_and_null(task: object) -> None:
    assert validate_tool_endpoints(task) == []


def test_validate_tool_endpoints_returns_copied_entries() -> None:
    original = {
        "tool_name": "lookup",
        "url": "http://localhost:9100/lookup",
        "method": "post",
        "extra": True,
    }
    task = {"tool_endpoints": [original]}
    result = validate_tool_endpoints(task)
    assert result == [original]
    result[0]["method"] = "get"
    assert original["method"] == "post"


@pytest.mark.parametrize("endpoints", ["bad", {"tool_name": "x"}, 123, True])
def test_validate_tool_endpoints_rejects_non_list(endpoints: object) -> None:
    with pytest.raises(ValueError, match="task 'tool_endpoints' must be a list"):
        validate_tool_endpoints({"tool_endpoints": endpoints})


@pytest.mark.parametrize("entry", [None, "lookup", 5, ["lookup"]])
def test_validate_tool_endpoints_rejects_non_mapping_entries(entry: object) -> None:
    with pytest.raises(ValueError, match=r"tool_endpoints\[0\] must be a mapping"):
        validate_tool_endpoints({"tool_endpoints": [entry]})


@pytest.mark.parametrize(
    "entry",
    [{}, {"tool_name": ""}, {"tool_name": "   "},
     {"tool_name": 5}, {"tool_name": ["lookup"]}],
)
def test_validate_tool_endpoints_requires_string_name(entry: object) -> None:
    with pytest.raises(ValueError, match="must declare a non-empty string tool_name"):
        validate_tool_endpoints({"tool_endpoints": [entry]})


@pytest.mark.parametrize("url", [5, True, ["http://localhost/x"], {"href": "x"}])
def test_validate_tool_endpoints_requires_string_url(url: object) -> None:
    task = {"tool_endpoints": [{"tool_name": "lookup", "url": url}]}
    with pytest.raises(ValueError, match="url must be a string"):
        validate_tool_endpoints(task)


@pytest.mark.parametrize("method", [5, True, []])
def test_validate_tool_endpoints_requires_string_method(method: object) -> None:
    task = {"tool_endpoints": [{"tool_name": "lookup", "method": method}]}
    with pytest.raises(ValueError, match="method must be a string"):
        validate_tool_endpoints(task)


def _write_task(tmp_path: Path, payload: dict) -> Path:
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump({"task_id": "T1", **payload}), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("endpoints", "match"),
    [
        (5, "task 'tool_endpoints' must be a list"),
        ([None], r"tool_endpoints\[0\] must be a mapping"),
        ([{"tool_name": ["lookup"]}], "non-empty string tool_name"),
        ([{"tool_name": "lookup", "url": 5}], "url must be a string"),
    ],
)
def test_manager_rejects_malformed_tool_endpoints(
    tmp_path: Path, endpoints: object, match: str
) -> None:
    path = _write_task(tmp_path, {"tool_endpoints": endpoints})
    with pytest.raises(ValueError, match=match):
        MockServiceManager(str(path))


def test_manager_keeps_valid_tool_endpoints(tmp_path: Path) -> None:
    path = _write_task(
        tmp_path,
        {
            "tools": [{"name": "lookup"}],
            "tool_endpoints": [
                {
                    "tool_name": "lookup",
                    "url": "http://localhost:9100/lookup",
                    "method": "get",
                }
            ],
        },
    )
    manager = MockServiceManager(str(path), port_offset=3)
    assert manager.tool_endpoints[0]["endpoint_url"] == "http://localhost:9103/lookup"
    assert manager.tool_endpoints[0]["endpoint_method"] == "GET"


def _minimal_session(tmp_path: Path) -> Path:
    session = tmp_path / "session.jsonl"
    session.write_text(
        json.dumps(
            {"type": "session", "id": "s1", "timestamp": "2026-12-30T00:00:00Z"}
        )
        + "\n",
        encoding="utf-8",
    )
    return session


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("tool_endpoints", 5, "task 'tool_endpoints' must be a list"),
        ("tool_endpoints", [None], r"tool_endpoints\[0\] must be a mapping"),
        ("tool_endpoints", [{"tool_name": ["lookup"]}], "non-empty string tool_name"),
        ("tools", "bad", "task 'tools' must be a list"),
        ("tools", [None], r"tools\[0\] must be a mapping"),
        ("services", 5, "task 'services' must be a list"),
    ],
)
def test_converter_rejects_malformed_task_manifest(
    tmp_path: Path, field: str, value: object, match: str
) -> None:
    session = _minimal_session(tmp_path)
    task = {"task_id": "T1", field: value}
    with pytest.raises(ValueError, match=match):
        session_trace_converter.convert_session_to_trace(
            str(session), task, str(tmp_path / "trace.jsonl")
        )


def test_converter_accepts_valid_tool_endpoints(tmp_path: Path) -> None:
    session = _minimal_session(tmp_path)
    task = {
        "task_id": "T1",
        "tools": [
            {
                "name": "lookup",
                "input_schema": {
                    "type": "object",
                    "properties": {"q": {"type": "string"}},
                },
            }
        ],
        "tool_endpoints": [
            {
                "tool_name": "lookup",
                "url": "http://localhost:9100/lookup",
                "method": "POST",
            }
        ],
        "services": [],
    }
    trace = tmp_path / "trace.jsonl"
    result = session_trace_converter.convert_session_to_trace(
        str(session), task, str(trace)
    )
    assert trace.is_file()
    assert isinstance(result, dict)


@pytest.mark.parametrize("endpoints", [5, [None], [{"tool_name": ["lookup"]}]])
def test_tool_injector_rejects_malformed_tool_endpoints(endpoints: object) -> None:
    task = {"task_id": "T1", "tool_endpoints": endpoints}
    with pytest.raises(ValueError):
        tool_injector._collect_shifted_mock_ports(task, "task.yaml", 0)


def test_tool_injector_configure_rejects_before_config_read(tmp_path: Path) -> None:
    task_yaml = _write_task(tmp_path, {"tool_endpoints": 5})
    injector = tool_injector.ToolInjector(tmp_path / "missing-openclaw.json")
    with pytest.raises(ValueError, match="task 'tool_endpoints' must be a list"):
        injector.configure(str(task_yaml))


def test_batch_collect_task_inputs_rejects_malformed_endpoints(tmp_path: Path) -> None:
    task_dir = tmp_path / "t1"
    task_dir.mkdir()
    _write_task(task_dir, {"tool_endpoints": 5})
    with pytest.raises(ValueError, match="task 'tool_endpoints' must be a list"):
        batch_runner._collect_task_inputs([str(task_dir)], include_graders=False)


def test_debug_task_rejects_malformed_endpoints_before_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import debug_task

    task_yaml = _write_task(tmp_path, {"tool_endpoints": 5})
    logs: list[str] = []
    monkeypatch.setattr(
        debug_task, "_resolve_debug_task", lambda _path: (str(task_yaml), str(tmp_path))
    )
    monkeypatch.setattr(debug_task, "log", logs.append)
    monkeypatch.setattr(
        debug_task,
        "resolve_config_file_path",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("config resolution reached")
        ),
    )
    args = SimpleNamespace(task="T1", config=None, sandbox_image=None)
    with pytest.raises(SystemExit) as exc:
        debug_task.run_debug(args)
    assert exc.value.code == 1
    assert any("tool_endpoints" in line for line in logs)


def test_prompt_task_rejects_malformed_endpoints_before_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import prompt_task

    task_yaml = _write_task(tmp_path, {"tool_endpoints": 5})
    logs: list[str] = []
    monkeypatch.setattr(prompt_task, "_configure_stdio_safe", lambda: None)
    monkeypatch.setattr(
        prompt_task,
        "resolve_openclaw_config_path",
        lambda _config=None: tmp_path / "openclaw.json",
    )
    monkeypatch.setattr(prompt_task, "_validate_config_target", lambda *_a, **_k: None)
    monkeypatch.setattr(
        prompt_task,
        "_resolve_prompt_task_yaml",
        lambda _path: (str(task_yaml), str(tmp_path)),
    )
    monkeypatch.setattr(prompt_task, "log", logs.append)
    monkeypatch.setattr(
        prompt_task,
        "check_gateway",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("gateway reached")),
    )
    monkeypatch.setattr(sys, "argv", ["prompt_task.py", str(task_yaml)])
    with pytest.raises(SystemExit) as exc:
        prompt_task.main()
    assert exc.value.code == 1
    assert any("tool_endpoints" in line for line in logs)
