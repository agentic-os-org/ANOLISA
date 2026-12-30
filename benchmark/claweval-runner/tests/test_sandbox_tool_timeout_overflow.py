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

"""Sandbox Bash timeout translation ignores oversized integers without crashing."""

from __future__ import annotations

import json

import ce_runner.mcp_sandbox_tools as mst


def test_translate_bash_timeout_ignores_oversized_integer() -> None:
    payload = mst._translate_payload(
        "Bash", {"command": "echo ok", "timeout": 10**400}
    )
    assert payload == {"command": "echo ok"}


def test_call_container_handles_oversized_bash_timeout(monkeypatch) -> None:
    observed: list[tuple[float, dict]] = []

    class FakeResponse:
        status_code = 200
        text = '{"exit_code": 0}'

        def json(self):
            return {"exit_code": 0}

    class FakeClient:
        def __init__(self, timeout, **kwargs):
            self._timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, endpoint, json):
            observed.append((self._timeout, json))
            return FakeResponse()

    monkeypatch.setattr(mst.httpx, "Client", FakeClient)

    result = json.loads(
        mst._call_container(
            "http://localhost:32778",
            "Bash",
            {"command": "echo ok", "timeout": 10**400},
        )
    )
    assert result == {"exit_code": 0}
    assert observed == [(120.0, {"command": "echo ok"})]
