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

"""Exercise config redaction and profile provenance at the manifest boundary."""

import errno
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.agents.lifecycle import PreparedAgentRun
from swe_runner.common.models import AgentConfig, Settings, SWEInstance
from swe_runner.run.io import manifest_records as records
from swe_runner.run.io.input_manifest import write_input_manifest


@pytest.mark.parametrize(
    "name",
    [
        "secret_key",
        "provider.secret-key",
        "AWS_SECRET_ACCESS_KEY",
        "accessKey",
        "cloud_access_key",
        "privateKey",
        "TLS_PRIVATE_KEY",
        "jwtSigningKey",
        "vault_encryption_key",
        "gitSSHKey",
        "mTLS.client-key",
        "db_credential",
        "basic_auth",
        "proxyAuth",
        "authHeader",
        "x-auth-header",
        "http_bearer",
        "passphrase",
        "keyPassphrase",
        "passwd",
        "db_passwd",
    ],
)
def test_credential_subtrees_are_redacted(tmp_path: Path, name: str) -> None:
    config = tmp_path / "openclaw.json"
    config.write_text(json.dumps({"providers": [{name: {"value": "fixture"}}]}), encoding="utf-8")
    assert records.redacted_json_file(config) == {"providers": [{name: "<redacted>"}]}


def test_bom_json_preserves_escaped_supplementary_characters(tmp_path: Path) -> None:
    config = tmp_path / "openclaw.json"
    # Standard JSON combines the two escapes into one UTF-8 encodable character.
    config.write_text(json.dumps({"model": "\U0001f680"}), encoding="utf-8-sig")
    assert records.redacted_json_file(config) == {"model": "\U0001f680"}


def test_redacted_json_file_rejects_duplicate_json_fields(tmp_path: Path) -> None:
    config = tmp_path / "openclaw.json"
    config.write_text('{"model": "first", "model": "second"}', encoding="utf-8")
    assert records.redacted_json_file(config) is None


def test_redacted_json_file_rejects_duplicate_json5_fields(tmp_path: Path) -> None:
    config = tmp_path / "openclaw.json5"
    config.write_text("{model: 'first', model: 'second'}", encoding="utf-8")
    assert records.redacted_json_file(config) is None


def test_credential_suffixes_respect_word_boundaries() -> None:
    metadata = {
        "auth_mode": "basic",
        "oauth_enabled": True,
        "oauth": "enabled",
        "reauth": False,
        "private_key_path": "/path",
        "publicKey": "public",
        "ssh_key_count": 2,
        "client_key_id": 1,
        "notprivate_key": 4,
        "max_tokens": 12,
        "input_tokens": 7,
        "total_tokens": 9,
        "api_version": "v1",
    }
    assert records._redact_sensitive(metadata) == metadata


@pytest.mark.parametrize(
    "text",
    [
        '\ufeff{"model":"模型","token":"fixture"}',
        """// OpenClaw profile
        {model: '模型', token: 'fixture',}""",
        "\ufeff{/* note */ model:'模型', token:'fixture',}",
    ],
)
def test_bom_and_json5_keep_safe_fields(tmp_path: Path, text: str) -> None:
    config = tmp_path / "openclaw.json"
    config.write_text(text, encoding="utf-8")
    assert records.redacted_json_file(config) == {"model": "模型", "token": "<redacted>"}


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999"])
@pytest.mark.parametrize("template", ['{"params":[%s]}', "{params: [%s,],}", '{"secret":{"value":%s}}'])
def test_reject_non_finite_numbers_even_inside_credentials(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, number: str, template: str
) -> None:
    config = tmp_path / "openclaw.json"
    config.write_text(template % number, encoding="utf-8")
    assert records.redacted_json_file(config) is None
    assert "INPUT_MANIFEST_JSON_REDACTION_FAILED" in caplog.text


def test_deep_input_is_a_logged_redaction_failure(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    config = tmp_path / "openclaw.json"
    depth = sys.getrecursionlimit() + 1
    config.write_text("[" * depth + "]" * depth, encoding="utf-8")
    assert records.redacted_json_file(config) is None
    assert "INPUT_MANIFEST_JSON_REDACTION_FAILED" in caplog.text


def test_redaction_recursion_is_also_caught(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    config = tmp_path / "openclaw.json"
    config.write_text('{"token":"fixture"}', encoding="utf-8")
    with patch.object(records, "_redact_sensitive", side_effect=RecursionError):
        assert records.redacted_json_file(config) is None
    assert "INPUT_MANIFEST_JSON_REDACTION_FAILED" in caplog.text
    assert "fixture" not in caplog.text


@pytest.mark.parametrize("text", ["{broken: 'fixture'", '{"token": "fixture", "bad": Infinity}'])
def test_unusable_config_still_writes_manifest(tmp_path: Path, text: str, caplog: pytest.LogCaptureFixture) -> None:
    config = tmp_path / "openclaw.json"
    config.write_text(text, encoding="utf-8")
    prepared = PreparedAgentRun(
        instance=SWEInstance(
            instance_id="org__repo-1",
            repo="org/repo",
            version="1",
            base_commit="abc123",
            problem_statement="Test input",
            patch="",
            test_patch="",
        ),
        settings=Settings(agent=AgentConfig(name="openclaw")),
        work_dir=tmp_path / "repo",
        prompt="Test prompt",
        timeout=1200,
        max_turns=0,
        base_revision="abc123",
        metadata={"openclaw_config_path": str(config)},
    )
    with patch("swe_runner.run.io.input_manifest._runner_git_info", return_value={}):
        manifest = write_input_manifest(tmp_path / "run", agent_name="openclaw", prepared=prepared)
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert payload["openclaw"]["config_redacted"] is None
    assert payload["files"]["openclaw_config"]["exists"]
    assert "INPUT_MANIFEST_JSON_REDACTION_FAILED" in caplog.text
    assert "fixture" not in caplog.text


def test_tree_ignores_file_and_directory_links_before_hashing(tmp_path: Path) -> None:
    root = tmp_path / "profile"
    nested = root / "a"
    nested.mkdir(parents=True)
    regular = nested / "config"
    regular.write_bytes(b"local")
    outside = tmp_path / "outside"
    outside.mkdir()
    external = outside / "value"
    external.write_bytes(b"external")
    expected = records.directory_tree_record(root)
    assert expected["file_count"] == 1
    (root / "file").symlink_to(external)
    (root / "internal").symlink_to(regular)
    (root / "directory").symlink_to(outside, target_is_directory=True)
    (nested / "loop").symlink_to(root, target_is_directory=True)
    (nested / "missing").symlink_to(tmp_path / "missing")
    with patch.object(records, "_file_digest_and_size", wraps=records._file_digest_and_size) as digest:
        assert records.directory_tree_record(root) == expected
    digest.assert_called_once_with(regular)


def test_symlinked_tree_root_does_not_expose_target(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "config").write_bytes(b"external")
    link = tmp_path / "profile"
    link.symlink_to(outside, target_is_directory=True)
    with patch.object(records, "_file_digest_and_size", wraps=records._file_digest_and_size) as digest:
        assert records.directory_tree_record(link) == {"path": str(link), "exists": False}
    digest.assert_not_called()


def test_tree_rejects_disappearing_entries(tmp_path: Path) -> None:
    child = tmp_path / "input"
    child.write_bytes(b"content")
    original_lstat = Path.lstat

    def lose_entry(path):
        if path == child:
            raise FileNotFoundError(errno.ENOENT, "input disappeared", path)
        return original_lstat(path)

    with patch.object(Path, "lstat", lose_entry), pytest.raises(FileNotFoundError, match="input disappeared"):
        records.directory_tree_record(tmp_path)


def test_tree_distinguishes_a_missing_root_from_an_empty_directory(tmp_path: Path) -> None:
    root = tmp_path / "profile"
    assert records.directory_tree_record(root) == {"path": str(root), "exists": False}
    root.mkdir()
    record = records.directory_tree_record(root)
    assert record["exists"] is True
    assert record["file_count"] == 0
    assert record["files"] == []
