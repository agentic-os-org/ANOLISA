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

import pytest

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


@pytest.mark.parametrize("name", [
    "key", "api_key", "apiKey", "ACCESS-TOKEN", "secret", "client_secret",
    "password", "auth", "Authorization", "sig", "X-Amz-Signature",
    "apiToken", "authToken", "AWSAccessKeyId", "X-Amz-Credential",
    "credentials", "to%6ben", "access%5Ftoken",
])
def test_redact_query_and_fragment_values(name):
    mod = _load_mod()
    prefix = "https://[::1]:8000/v1?tag=a%20b&tag=b+c&empty=&flag"
    url = f"{prefix}&{name}=one%3D&{name}=two#section?{name}=three&lang=en"
    assert mod._redact_url(url) == f"{prefix}&{name}=***&{name}=***#section?{name}=***&lang=en"


def test_summary_combines_userinfo_query_and_fragment(capsys):
    mod = _load_mod()
    plain = "https://api.example.org/v1?monkey=7&author=me&design=blue#help"
    mod.print_summary(
        {"model_id": "m", "base_url": "https://a:b@example.org/?token=hidden#password=private"},
        {"model_id": "j", "base_url": plain},
        {"model_id": "u", "base_url": "https://[bad/v1?key=malformed"},
    )
    out = capsys.readouterr().out
    assert "https://***@example.org/?token=***#password=***" in out
    assert plain in out
    assert "<invalid-url>" in out
    for value in ("hidden", "private", "malformed", "a:b"):
        assert value not in out
