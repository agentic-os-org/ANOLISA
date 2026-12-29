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

"""Unit tests for mock service name control-char validation and zero ready_timeout."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from ce_runner.mcp_mock_services import MockServiceManager, _validate_service_name


@pytest.mark.parametrize("bad_name", ["svc\nforged", "svc\r\nline", "svc\x1b[31m", "svc\x00", "svc\x7f"])
def test_validate_service_name_rejects_control_chars(bad_name: str) -> None:
    with pytest.raises(ValueError, match="control characters"):
        _validate_service_name({"name": bad_name})


def test_wait_health_probes_once_when_timeout_is_zero() -> None:
    mgr = MockServiceManager.__new__(MockServiceManager)
    with patch.object(mgr, "_is_healthy", return_value=True) as probe:
        assert mgr._wait_health("http://127.0.0.1:9999/health", "GET", timeout=0) is True
    probe.assert_called_once_with("http://127.0.0.1:9999/health", "GET")

    with patch.object(mgr, "_is_healthy", return_value=False) as probe:
        assert mgr._wait_health("http://127.0.0.1:9999/health", "GET", timeout=0) is False
    probe.assert_called_once_with("http://127.0.0.1:9999/health", "GET")
