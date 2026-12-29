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

"""Unit tests for request timeout handling in scripts/check_judge_multimodal.py."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "check_judge_multimodal.py"


def _load_mod():
    spec = importlib.util.spec_from_file_location("check_judge_multimodal_timeout_mod", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def test_check_multimodal_passes_timeout_to_openai_client() -> None:
    mod = _load_mod()
    captured: dict[str, object] = {}

    class FakeOpenAI:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            resp = MagicMock()
            resp.choices = [MagicMock(message=MagicMock(content="red"))]
            self.chat = MagicMock()
            self.chat.completions.create.return_value = resp

    fake_openai_mod = types.ModuleType("openai")
    fake_openai_mod.OpenAI = FakeOpenAI  # type: ignore[attr-defined]
    with patch.dict(sys.modules, {"openai": fake_openai_mod}):
        assert mod.check_multimodal("m", "https://api.example.com/v1", "k", timeout=12.5) is True
    assert captured["timeout"] == 12.5


@pytest.mark.parametrize("bad", ["0", "-5", "nan", "inf"])
def test_main_rejects_invalid_timeout(bad: str) -> None:
    mod = _load_mod()
    with pytest.raises(SystemExit) as exc_info:
        mod.main(["--model", "m", "--api-key", "k", "--timeout", bad])
    assert exc_info.value.code == 1
