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

"""Offline regression tests for manifest credential key and inline value scrubbing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from swe_runner.run.io import manifest_records as records
from swe_runner.run.io.manifest_records import _is_sensitive_key, _redact_sensitive

REDACTED = "<redacted>"

EXPANDED_SENSITIVE_KEYS: tuple[str, ...] = (
    "jwt",
    "JWT",
    "jwts",
    "JWTS",
    "JWTs",
    "userJWTs",
    "auth_jwt",
    "serviceJwt",
    "X-Auth-JWT",
    "session_key",
    "sessionKey",
    "SESSION_KEY",
    "session-key",
    "session_keys",
    "app_session_key",
    "master_key",
    "masterKey",
    "MASTER_KEY",
    "master-key",
    "vault_master_key",
    "master_keys",
    "app_key",
    "appKey",
    "APP_KEY",
    "app-key",
    "app_keys",
    "consumer_key",
    "consumerKey",
    "CONSUMER_KEY",
    "oauth-consumer-key",
    "consumer_keys",
    "tls_key",
    "tlsKey",
    "TLSKey",
    "TLS_KEY",
    "server-tls-key",
    "tls_keys",
    "ssl_key",
    "sslKey",
    "SSLKey",
    "SSL_KEY",
    "proxy-ssl-key",
    "ssl_keys",
    "hmac_key",
    "hmacKey",
    "HMACKey",
    "HMAC_KEY",
    "webhook-hmac-key",
    "hmac_keys",
    "aws_access_key_id",
    "awsAccessKeyId",
    "AWSAccessKeyId",
    "AWS_ACCESS_KEY_ID",
    "aws-access-key-id",
    "access_key_id",
    "accessKeyId",
    "secret_access_key",
    "secretAccessKey",
    "SECRET_ACCESS_KEY",
    "secret-access-key",
    "secret_access_keys",
)

SAFE_KEYS: tuple[str, ...] = (
    "max_tokens",
    "total_tokens",
    "input_tokens",
    "prompt_tokens",
    "completion_tokens",
    "auth_mode",
    "oauth",
    "oauth_enabled",
    "reauth",
    "api_version",
    "sandbox_mode",
    "model",
    "base_url",
    "endpoint",
    "prompt",
    "temperature",
    "private_key_path",
    "publicKey",
    "ssh_key_count",
    "client_key_id",
    "notprivate_key",
    "tls_key_path",
    "ssl_key_path",
    "jwt_issuer",
    "session_key_ttl",
)


def test_expanded_credential_keys_are_redacted_across_spellings_while_safe_keys_remain() -> None:
    for key in EXPANDED_SENSITIVE_KEYS:
        assert _is_sensitive_key(key), f"expected sensitive key to match: {key}"
        assert _redact_sensitive({key: "secret-fixture"}) == {key: REDACTED}

    for safe_key in SAFE_KEYS:
        assert not _is_sensitive_key(safe_key), f"expected safe key to stay unredacted: {safe_key}"
        assert _redact_sensitive({safe_key: "safe-value"}) == {safe_key: "safe-value"}

    numeric_limits = {
        "max_tokens": 4096,
        "total_tokens": 8192,
        "input_tokens": 1024,
        "client_key_id": 7,
        "ssh_key_count": 2,
    }
    assert _redact_sensitive(numeric_limits) == numeric_limits


def test_embedded_url_credentials_are_scrubbed_under_non_sensitive_keys() -> None:
    payload = {
        "baseURL": "https://user:s3cr3t@api.example.com/v1",
        "proxyUrl": "http://alice:p%40ss@127.0.0.1:8787/proxy",
        "http_proxy": "socks5h://proxyuser:proxypass@[::1]:1080",
        "endpoint": "https://ghp_secret123@github.com/org/repo.git",
        "cache_url": "redis://:redispass@cache.internal:6379/0",
        "at_in_pass": "https://user:p@ss@api.example.com:8443/v1",
        "multi": "primary https://u1:p1@a.example.com/x fallback http://tok2@b.example.com:9000/y",
        "clean_https": "https://api.example.com/v1",
        "scoped_pkg": "https://registry.npmjs.org/@scope/pkg",
        "query_email": "https://api.example.com/v1?email=alice@example.com",
        "fragment_at": "https://example.com/#user@host",
        "mailto": "mailto:user@example.com",
        "email": "alice@example.com",
        "git_ssh": "git@github.com:org/repo.git",
        "file_uri": "file:///home/user@host/workspace",
    }
    redacted = _redact_sensitive(payload)

    assert redacted["baseURL"] == "https://<redacted>@api.example.com/v1"
    assert redacted["proxyUrl"] == "http://<redacted>@127.0.0.1:8787/proxy"
    assert redacted["http_proxy"] == "socks5h://<redacted>@[::1]:1080"
    assert redacted["endpoint"] == "https://<redacted>@github.com/org/repo.git"
    assert redacted["cache_url"] == "redis://<redacted>@cache.internal:6379/0"
    assert redacted["at_in_pass"] == "https://<redacted>@api.example.com:8443/v1"
    assert redacted["multi"] == (
        "primary https://<redacted>@a.example.com/x fallback http://<redacted>@b.example.com:9000/y"
    )
    assert redacted["clean_https"] == "https://api.example.com/v1"
    assert redacted["scoped_pkg"] == "https://registry.npmjs.org/@scope/pkg"
    assert redacted["query_email"] == "https://api.example.com/v1?email=alice@example.com"
    assert redacted["fragment_at"] == "https://example.com/#user@host"
    assert redacted["mailto"] == "mailto:user@example.com"
    assert redacted["email"] == "alice@example.com"
    assert redacted["git_ssh"] == "git@github.com:org/repo.git"
    assert redacted["file_uri"] == "file:///home/user@host/workspace"
    assert _redact_sensitive(redacted) == redacted


def test_inline_env_and_flag_key_value_credentials_are_scrubbed_selectively() -> None:
    payload = {
        "env": [
            "OPENAI_API_KEY=sk-live-12345",
            "GH_TOKEN=ghp_abc123",
            "AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE",
            "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCY==",
            "SESSION_KEY=sess-xyz",
            "HMAC_KEY=deadbeef==",
            "DB_PASSWORD=pass with spaces",
            "HTTP_PROXY=http://u:p@proxy.local:3128",
            "PATH=/usr/bin:/bin",
            "MAX_TOKENS=4096",
            "AUTH_MODE=basic",
            "API_VERSION=v1",
            "notprivate_key=4",
            "client_key_id=1",
            "API_KEY=",
        ],
        "args": [
            "--api-key=sk-flag-999",
            "--token=tok-flag-888",
            "--max-tokens=4096",
            "--endpoint=https://api.example.com/v1?api_key=sk-query&model=gpt-4",
            "OPENAI_API_KEY=sk-inline MODEL=gpt-4",
            "token=tok-inline&model=gpt-4",
            "session_key=s-inline; theme=dark",
            'OPENAI_API_KEY="sk-quoted-secret"',
        ],
    }
    redacted = _redact_sensitive(payload)

    assert redacted["env"] == [
        "OPENAI_API_KEY=<redacted>",
        "GH_TOKEN=<redacted>",
        "AWS_ACCESS_KEY_ID=<redacted>",
        "AWS_SECRET_ACCESS_KEY=<redacted>",
        "SESSION_KEY=<redacted>",
        "HMAC_KEY=<redacted>",
        "DB_PASSWORD=<redacted>",
        "HTTP_PROXY=http://<redacted>@proxy.local:3128",
        "PATH=/usr/bin:/bin",
        "MAX_TOKENS=4096",
        "AUTH_MODE=basic",
        "API_VERSION=v1",
        "notprivate_key=4",
        "client_key_id=1",
        "API_KEY=",
    ]
    assert redacted["args"] == [
        "--api-key=<redacted>",
        "--token=<redacted>",
        "--max-tokens=4096",
        "--endpoint=https://api.example.com/v1?api_key=<redacted>&model=gpt-4",
        "OPENAI_API_KEY=<redacted> MODEL=gpt-4",
        "token=<redacted>&model=gpt-4",
        "session_key=<redacted>; theme=dark",
        'OPENAI_API_KEY="<redacted>"',
    ]
    assert _redact_sensitive(redacted) == redacted


def test_inline_http_auth_headers_and_bearer_basic_tokens_preserve_scheme_prefix() -> None:
    payload = {
        "headers": [
            "Authorization: Bearer sk-secret-123",
            "authorization: bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.sig",
            "Authorization: Basic dXNlcjpwYXNz",
            "Proxy-Authorization: Basic QWxhZGRpbjpvcGVuIHNlc2FtZQ==",
            "X-API-Key: sk-header-secret",
            "Cookie: sid=cookie-secret; theme=dark",
            "Authorization: raw-unschemed-secret",
            "Content-Type: application/json",
            "Accept: */*",
        ],
        "tokens_in_strings": [
            "Bearer sk-standalone-456",
            "Basic dXNlcjpwYXNz==",
            "--header=Authorization: Bearer sk-cli-789",
            "AUTH_HEADER=Bearer sk-env-123",
            "X-Custom: Basic dXNlcjpwYXNz",
        ],
        "prose": [
            "Basic authentication mode",
            "Basic settings for runner",
            "auth_mode: basic",
            "model: gpt-4",
        ],
    }
    redacted = _redact_sensitive(payload)

    assert redacted["headers"] == [
        "Authorization: Bearer <redacted>",
        "authorization: bearer <redacted>",
        "Authorization: Basic <redacted>",
        "Proxy-Authorization: Basic <redacted>",
        "X-API-Key: <redacted>",
        "Cookie: <redacted>",
        "Authorization: <redacted>",
        "Content-Type: application/json",
        "Accept: */*",
    ]
    assert redacted["tokens_in_strings"] == [
        "Bearer <redacted>",
        "Basic <redacted>",
        "--header=Authorization: Bearer <redacted>",
        "AUTH_HEADER=Bearer <redacted>",
        "X-Custom: Basic <redacted>",
    ]
    assert redacted["prose"] == [
        "Basic authentication mode",
        "Basic settings for runner",
        "auth_mode: basic",
        "model: gpt-4",
    ]
    assert _redact_sensitive(redacted) == redacted


@pytest.mark.parametrize("use_json5", [False, True])
def test_redacted_json_file_end_to_end_scrubs_json_and_json5_configs(
    tmp_path: Path, use_json5: bool
) -> None:
    config = tmp_path / ("openclaw.json5" if use_json5 else "openclaw.json")
    secrets = (
        "jwt-secret-aaa",
        "sess-secret-bbb",
        "ak-secret-ccc",
        "proxy-pass-ddd",
        "sk-env-eee",
        "bearer-tok-fff",
        "dXNlcjpwYXNz",
    )
    if use_json5:
        config.write_text(
            """// OpenClaw JSON5 fixture
            {
              model: 'gpt-4o',
              max_tokens: 4096,
              auth_mode: 'basic',
              jwt: 'jwt-secret-aaa',
              sessionKey: 'sess-secret-bbb',
              awsAccessKeyId: 'ak-secret-ccc',
              providers: {
                main: {
                  baseURL: 'https://user:proxy-pass-ddd@api.example.com/v1',
                  headers: ['Authorization: Bearer bearer-tok-fff', 'Content-Type: application/json',],
                  env: ['OPENAI_API_KEY=sk-env-eee', 'PATH=/usr/bin',],
                  args: ['--header=Proxy-Authorization: Basic dXNlcjpwYXNz', '--max-tokens=4096',],
                },
              },
            }""",
            encoding="utf-8",
        )
    else:
        payload = {
            "model": "gpt-4o",
            "max_tokens": 4096,
            "auth_mode": "basic",
            "jwt": "jwt-secret-aaa",
            "sessionKey": "sess-secret-bbb",
            "awsAccessKeyId": "ak-secret-ccc",
            "providers": {
                "main": {
                    "baseURL": "https://user:proxy-pass-ddd@api.example.com/v1",
                    "headers": [
                        "Authorization: Bearer bearer-tok-fff",
                        "Content-Type: application/json",
                    ],
                    "env": ["OPENAI_API_KEY=sk-env-eee", "PATH=/usr/bin"],
                    "args": [
                        "--header=Proxy-Authorization: Basic dXNlcjpwYXNz",
                        "--max-tokens=4096",
                    ],
                }
            },
        }
        config.write_text(json.dumps(payload), encoding="utf-8-sig")

    redacted = records.redacted_json_file(config)
    assert redacted is not None
    serialized = json.dumps(redacted)
    for secret in secrets:
        assert secret not in serialized, f"leaked secret {secret!r}"

    assert redacted["model"] == "gpt-4o"
    assert redacted["max_tokens"] == 4096
    assert redacted["auth_mode"] == "basic"
    assert redacted["jwt"] == REDACTED
    assert redacted["sessionKey"] == REDACTED
    assert redacted["awsAccessKeyId"] == REDACTED
    main = redacted["providers"]["main"]
    assert main["baseURL"] == "https://<redacted>@api.example.com/v1"
    assert main["headers"] == [
        "Authorization: Bearer <redacted>",
        "Content-Type: application/json",
    ]
    assert main["env"] == ["OPENAI_API_KEY=<redacted>", "PATH=/usr/bin"]
    assert main["args"] == [
        "--header=Proxy-Authorization: Basic <redacted>",
        "--max-tokens=4096",
    ]


def test_redaction_nested_structures_and_scalars_remain_lossless() -> None:
    payload = {
        "enabled": True,
        "retries": 3,
        "temperature": 0.25,
        "optional": None,
        "empty": "",
        "unicode": "模型-中文",
        "nested": [
            {
                "master_key": "mk-1",
                "endpoint": "https://tok@nested.example.com:8443/api?token=t1&version=2",
                "items": ["Bearer nested-tok", 42, False, None],
            }
        ],
    }
    redacted = _redact_sensitive(payload)
    assert redacted == {
        "enabled": True,
        "retries": 3,
        "temperature": 0.25,
        "optional": None,
        "empty": "",
        "unicode": "模型-中文",
        "nested": [
            {
                "master_key": REDACTED,
                "endpoint": "https://<redacted>@nested.example.com:8443/api?token=<redacted>&version=2",
                "items": ["Bearer <redacted>", 42, False, None],
            }
        ],
    }
