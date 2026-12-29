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

"""Unit tests for URL credential redaction in configure_model.print_summary()."""

from __future__ import annotations

import importlib.util
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "configure_model.py"


def _load_mod():
    spec = importlib.util.spec_from_file_location("configure_model_summary_mod", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def test_print_summary_redacts_embedded_credentials_and_fails_closed(capsys) -> None:
    mod = _load_mod()
    mod.print_summary(
        {"model_id": "m1", "base_url": "https://alice:pw1@api.example.com/v1"},
        {"model_id": "j1", "base_url": "https://bob:pw2@[bad/v1"},
        {"model_id": "u1", "base_url": "https://plain.example.com/v1"},
    )
    out = capsys.readouterr().out
    for secret in ("alice", "pw1", "bob", "pw2"):
        assert secret not in out
    assert "https://***@api.example.com/v1" in out
    assert "<invalid-url>" in out
    assert "https://plain.example.com/v1" in out
