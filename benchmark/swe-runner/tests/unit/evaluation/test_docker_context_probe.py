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

"""Docker-context probe tests for ``_ensure_docker_host_for_rootless_context``.

Evaluation setup probes the active Docker context to detect a rootless daemon.
The probe read the file with the locale encoding and assumed the JSON held an
object: a config holding ``null`` raised ``AttributeError`` on ``.get`` and a
config that is not UTF-8 raised ``UnicodeDecodeError``, neither of which was
caught. Both aborted evaluation before any instance ran.
"""

import json
import os
from pathlib import Path

import pytest

from swe_runner.evaluation import service
from swe_runner.evaluation.service import _ensure_docker_host_for_rootless_context


@pytest.fixture(autouse=True)
def _clear_docker_settings(monkeypatch):
    monkeypatch.delenv("DOCKER_CONFIG", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    # Track removal on teardown even if the probe sets a previously absent key.
    monkeypatch.setenv("DOCKER_HOST", "")
    monkeypatch.delenv("DOCKER_HOST")


def _config(tmp_path, payload):
    path = tmp_path / "config.json"
    path.write_text(payload, encoding="utf-8")
    return path


@pytest.fixture
def predictions(tmp_path):
    preds = tmp_path / "preds.json"
    row = {"instance_id": "i1", "model_name_or_path": "demo", "model_patch": "diff"}
    preds.write_text(json.dumps({"i1": row}), encoding="utf-8")
    return preds


@pytest.mark.parametrize("fail", [False, True])
def test_docker_context_is_scoped_to_evaluation(tmp_path, monkeypatch, predictions, fail):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "client"
    config.mkdir()
    _config(config, '\ufeff{"currentContext":"rootless"}')
    sock = tmp_path / "docker.sock"
    sock.touch()
    monkeypatch.setenv("DOCKER_CONFIG", config.name)
    monkeypatch.setattr(
        service,
        "_ensure_docker_host_for_rootless_context",
        lambda: _ensure_docker_host_for_rootless_context(rootless_socket=sock),
    )

    def evaluate(**kwargs):
        assert Path(os.environ["DOCKER_CONFIG"]) == config
        assert os.environ["DOCKER_HOST"] == f"unix://{sock}"
        if fail:
            raise RuntimeError("harness failed")

    monkeypatch.setattr("swebench.run_evaluation", evaluate)
    if fail:
        with pytest.raises(RuntimeError, match="harness failed"):
            service.run_evaluation(predictions, tmp_path / "output")
    else:
        service.run_evaluation(predictions, tmp_path / "output")
    assert "DOCKER_HOST" not in os.environ
    assert os.environ["DOCKER_CONFIG"] == config.name


class TestDockerContextProbe:
    @pytest.mark.parametrize(
        ("home_context", "config_context", "override", "expected"),
        [
            ("rootless", "default", "", False),
            ("default", "rootless", "", True),
            ("rootless", None, "", False),
            ("rootless", "rootless", "default", False),
            ("default", "default", "rootless", True),
        ],
    )
    def test_active_context_controls_detection(
        self, tmp_path, monkeypatch, home_context, config_context, override, expected
    ):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        (tmp_path / ".docker").mkdir()
        _config(tmp_path / ".docker", json.dumps({"currentContext": home_context}))
        other = tmp_path / "other config"
        if config_context is not None:
            other.mkdir()
            _config(other, json.dumps({"currentContext": config_context}))
        monkeypatch.setenv("DOCKER_CONFIG", other.name)
        monkeypatch.setenv("DOCKER_CONTEXT", override)
        sock = tmp_path / "docker.sock"
        sock.touch()

        _ensure_docker_host_for_rootless_context(rootless_socket=sock)

        assert os.environ.get("DOCKER_HOST") == (f"unix://{sock}" if expected else None)

    def test_missing_client_config_does_not_revive_home_context_in_sdk(self, tmp_path, monkeypatch, predictions):
        monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path / "missing"))
        monkeypatch.setenv("DOCKER_HOST", "")

        def evaluate(**kwargs):
            assert os.environ["DOCKER_CONTEXT"] == "default"
            assert os.environ["DOCKER_HOST"] == ""

        monkeypatch.setattr("swebench.run_evaluation", evaluate)
        service.run_evaluation(predictions, tmp_path / "output")
        assert "DOCKER_CONTEXT" not in os.environ
        assert os.environ["DOCKER_HOST"] == ""

    @pytest.mark.parametrize("payload", ["null", "[]", '"rootless"', "42"])
    def test_non_object_config_is_ignored(self, tmp_path, payload):
        _ensure_docker_host_for_rootless_context(
            docker_config=_config(tmp_path, payload),
            rootless_socket=tmp_path / "absent.sock",
        )

        assert "DOCKER_HOST" not in os.environ

    def test_non_utf8_config_is_ignored(self, tmp_path):
        path = tmp_path / "config.json"
        path.write_bytes(b'{"currentContext": "\xb8\xf9"}')

        _ensure_docker_host_for_rootless_context(
            docker_config=path,
            rootless_socket=tmp_path / "absent.sock",
        )

        assert "DOCKER_HOST" not in os.environ

    def test_missing_config_is_ignored(self, tmp_path):
        _ensure_docker_host_for_rootless_context(
            docker_config=tmp_path / "absent.json",
            rootless_socket=tmp_path / "absent.sock",
        )

        assert "DOCKER_HOST" not in os.environ

    def test_existing_docker_host_is_never_replaced(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DOCKER_HOST", "unix:///custom.sock")
        socket = tmp_path / "rootless.sock"
        socket.touch()

        _ensure_docker_host_for_rootless_context(
            docker_config=_config(tmp_path, json.dumps({"currentContext": "rootless"})),
            rootless_socket=socket,
        )

        assert os.environ["DOCKER_HOST"] == "unix:///custom.sock"

    def test_rootless_context_selects_the_socket(self, tmp_path):
        socket = tmp_path / "rootless.sock"
        socket.touch()

        _ensure_docker_host_for_rootless_context(
            docker_config=_config(tmp_path, json.dumps({"currentContext": "rootless"})),
            rootless_socket=socket,
        )

        assert os.environ["DOCKER_HOST"] == f"unix://{socket}"

    def test_non_rootless_context_is_ignored(self, tmp_path):
        socket = tmp_path / "rootless.sock"
        socket.touch()

        _ensure_docker_host_for_rootless_context(
            docker_config=_config(tmp_path, json.dumps({"currentContext": "default"})),
            rootless_socket=socket,
        )

        assert "DOCKER_HOST" not in os.environ
