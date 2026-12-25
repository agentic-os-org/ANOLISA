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

"""Tests for scripts/check_judge_multimodal.py.

Covers:
- check_multimodal returns True when model responds with a color name
- check_multimodal returns False on NO_IMAGE / empty / None responses
- Embedded probe PNG is valid and 1x1
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import check_judge_multimodal as cjm  # noqa: E402
from check_judge_multimodal import TINY_RED_PNG_B64, check_multimodal  # noqa: E402


class TestCheckMultimodal:
    """Unit tests for check_multimodal using mocked OpenAI client."""

    @staticmethod
    def _mock_client(response_text: str):
        """Build a mock client factory that returns *response_text*."""
        mock_resp = MagicMock()
        mock_resp.choices = [MagicMock()]
        mock_resp.choices[0].message.content = response_text

        mock_client = MagicMock()
        mock_client.chat.completions.create.return_value = mock_resp

        def factory(model, base_url, api_key):
            return mock_client

        return factory, mock_client

    # ── Success cases ──────────────────────────────────────────────

    @pytest.mark.parametrize("response_text", [
        "red",
        "Red",
        "RED",
        "  red  ",
        "the color is red",
        "I see red",
    ])
    def test_model_sees_image(self, response_text):
        """Model returns a color name -> vision capable."""
        factory, mock_client = self._mock_client(response_text)
        assert check_multimodal("test-model", "http://x", "k", factory) is True

    # ── Failure cases ──────────────────────────────────────────────

    @pytest.mark.parametrize("value", [False, 0, [], {}])
    def test_non_text_part_is_not_a_vision_answer(self, value):
        factory, _ = self._mock_client([{"type": "text", "text": value}])
        assert check_multimodal("test-model", "http://x", "k", factory) is False

    def test_ignore_malformed_part_beside_real_text(self):
        factory, _ = self._mock_client([{"text": {"error": "NO_IMAGE"}}, {"text": "red"}])
        assert check_multimodal("test-model", "http://x", "k", factory) is True

    def test_model_reports_no_image(self):
        """Model explicitly reports NO_IMAGE -> not vision capable."""
        factory, _ = self._mock_client("NO_IMAGE")
        assert check_multimodal("test-model", "http://x", "k", factory) is False

    def test_model_reports_no_image_lowercase(self):
        """Case-insensitive NO_IMAGE detection."""
        factory, _ = self._mock_client("no_image because I'm text-only")
        assert check_multimodal("test-model", "http://x", "k", factory) is False

    def test_empty_response(self):
        """Empty response -> not vision capable."""
        factory, _ = self._mock_client("")
        assert check_multimodal("test-model", "http://x", "k", factory) is False

    def test_none_response(self):
        """None response (content is None) -> not vision capable."""
        factory, _ = self._mock_client(None)
        assert check_multimodal("test-model", "http://x", "k", factory) is False

    # ── Edge cases ─────────────────────────────────────────────────

    def test_whitespace_only_response(self):
        """Whitespace-only response -> not vision capable."""
        factory, _ = self._mock_client("   \n  ")
        assert check_multimodal("test-model", "http://x", "k", factory) is False


class TestProbeImage:
    """Verify the embedded test image is valid."""

    def test_image_is_valid_base64(self):
        import base64
        data = base64.b64decode(TINY_RED_PNG_B64)
        # PNG magic bytes
        assert data[:8] == b'\x89PNG\r\n\x1a\n', "Embedded probe image is not a valid PNG"

    def test_image_is_1x1(self):
        import base64
        import struct
        data = base64.b64decode(TINY_RED_PNG_B64)
        # IHDR starts at byte 16 (8-byte signature + 4-byte length + 4-byte 'IHDR')
        width, height = struct.unpack('>II', data[16:24])
        assert width == 1
        assert height == 1


class TestCliFlagValidation:
    """Reject blank/NUL CLI overrides instead of silently falling back."""

    @pytest.mark.parametrize("flag", ["--model", "--base-url", "--api-key"])
    @pytest.mark.parametrize("blank", ["", "   "])
    def test_blank_override_does_not_fallback_to_config_or_env(
        self, tmp_path, monkeypatch, capsys, flag, blank
    ):
        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            "judge:\n  model_id: qwen-vl\n  base_url: https://cfg/v1\n  api_key: sk-cfg\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("JUDGE_MODEL_ID", "env-vl")
        monkeypatch.setenv("JUDGE_BASE_URL", "https://env/v1")
        monkeypatch.setenv("JUDGE_API_KEY", "sk-env")
        for argv in (["--config", str(cfg), flag, blank], [flag, blank]):
            with patch.object(cjm, "check_multimodal") as mock_probe:
                with pytest.raises(SystemExit) as exc:
                    cjm.main(argv)
            assert exc.value.code == 1
            assert f"{flag} must not be empty" in capsys.readouterr().out
            mock_probe.assert_not_called()

    def test_nul_config_exits_cleanly_without_traceback(self, capsys):
        with patch.object(cjm, "check_multimodal") as mock_probe:
            with pytest.raises(SystemExit) as exc:
                cjm.main(["--config", "bad\x00cfg.yaml"])
        assert exc.value.code == 1
        assert "NUL" in capsys.readouterr().out
        mock_probe.assert_not_called()

    def test_deeply_nested_yaml_exits_cleanly_without_traceback(
        self, tmp_path, capsys
    ):
        cfg = tmp_path / "deep.yaml"
        cfg.write_text(
            "judge: " + "[" * 2000 + "0" + "]" * 2000, encoding="utf-8"
        )
        with patch.object(cjm, "check_multimodal") as mock_probe, pytest.raises(
            SystemExit
        ) as exc:
            cjm.main(["--config", str(cfg)])
        assert exc.value.code == 1
        out = capsys.readouterr().out
        assert "Failed to load config" in out
        assert "RecursionError" not in out
        mock_probe.assert_not_called()

    @pytest.mark.parametrize(
        "body",
        ["judge: [", "judge: 1\n", "judge:\n  model_id: 1\n"],
    )
    def test_invalid_yaml_config_exits_cleanly(self, tmp_path, capsys, body):
        cfg = tmp_path / "bad.yaml"
        cfg.write_text(body, encoding="utf-8")
        with patch.object(cjm, "check_multimodal") as mock_probe, pytest.raises(
            SystemExit
        ) as exc:
            cjm.main(["--config", str(cfg)])
        assert exc.value.code == 1
        assert capsys.readouterr().out
        mock_probe.assert_not_called()

    def test_config_expands_tilde_and_preserves_spaces(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        cfg = tmp_path / "judge configs" / "vl config.yaml"
        cfg.parent.mkdir()
        cfg.write_text(
            "judge:\n  model_id: qwen-vl-home\n  base_url: https://home/v1\n  api_key: sk-home\n",
            encoding="utf-8",
        )
        with patch.object(cjm, "check_multimodal", return_value=True) as mock_probe:
            with pytest.raises(SystemExit) as exc:
                cjm.main(["--config", "~/judge configs/vl config.yaml"])
        assert exc.value.code == 0
        assert mock_probe.call_args.args == ("qwen-vl-home", "https://home/v1", "sk-home")

    @pytest.mark.parametrize("blank_home", ["", "   ", "\x85bad", None])
    def test_rejects_tilde_config_when_home_unavailable_or_blank(
        self, tmp_path, monkeypatch, capsys, blank_home
    ):
        for var in ("HOME", "USERPROFILE", "HOMEPATH", "HOMEDRIVE"):
            if blank_home is None:
                monkeypatch.delenv(var, raising=False)
            else:
                monkeypatch.setenv(var, blank_home)
        if blank_home is None:
            monkeypatch.setattr(Path, "home", classmethod(lambda cls: (_ for _ in ()).throw(RuntimeError("no home"))))
        (tmp_path / "config.yaml").write_text(
            "judge:\n  model_id: qwen-cwd\n  base_url: https://cwd/v1\n  api_key: sk-cwd\n",
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        with patch.object(cjm, "check_multimodal") as mock_probe:
            with pytest.raises(SystemExit) as exc:
                cjm.main(["--config", "~/config.yaml"])
        assert exc.value.code == 1 and "home directory" in capsys.readouterr().out
        mock_probe.assert_not_called()

    def test_preserves_literal_dot_tilde_and_edge_spaces(self, tmp_path, monkeypatch):
        home_dir = tmp_path / "home"
        home_dir.mkdir()
        (home_dir / "config.yaml").write_text(
            "judge:\n  model_id: qwen-home\n  base_url: https://home/v1\n  api_key: sk-home\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("HOME", str(home_dir))
        monkeypatch.setenv("USERPROFILE", str(home_dir))
        work = tmp_path / "work"
        literal = work / "~" / "config.yaml"
        literal.parent.mkdir(parents=True)
        literal.write_text(
            "judge:\n  model_id: qwen-lit\n  base_url: https://lit/v1\n  api_key: sk-lit\n",
            encoding="utf-8",
        )
        monkeypatch.chdir(work)
        with patch.object(cjm, "check_multimodal", return_value=True) as mock_probe:
            with pytest.raises(SystemExit) as exc:
                cjm.main(["--config", "./~/config.yaml"])
        assert exc.value.code == 0 and mock_probe.call_args.args == ("qwen-lit", "https://lit/v1", "sk-lit")
        assert cjm._expand_config_path("./~/config.yaml").is_absolute()
        assert cjm._expand_config_path("  spaced.yaml  ") == Path("  spaced.yaml  ")

    @pytest.mark.parametrize("bad_cfg", ["bad\ncfg.yaml", "bad\x1bcfg.yaml", "bad\x7fcfg.yaml", "bad\x85cfg.yaml"])
    def test_rejects_control_chars_in_config_before_probing(self, capsys, bad_cfg):
        with patch.object(cjm, "check_multimodal") as mock_probe:
            with pytest.raises(SystemExit) as exc:
                cjm.main(["--config", bad_cfg])
        assert exc.value.code == 1 and "control characters" in capsys.readouterr().out
        mock_probe.assert_not_called()

    def test_rejects_trailing_sep_dir_and_nondir_ancestor_before_probing(
        self, tmp_path, capsys
    ):
        cfg = tmp_path / "config.yaml"
        cfg.write_text("judge:\n  model_id: qwen-vl\n  base_url: https://cfg/v1\n  api_key: sk-cfg\n", encoding="utf-8")
        for bad_cfg, expected in ((f"{cfg}/", "directory"), (str(tmp_path), "directory"), (str(cfg / "nested.yaml"), "non-directory ancestor")):
            with patch.object(cjm, "check_multimodal") as mock_probe:
                with pytest.raises(SystemExit) as exc:
                    cjm.main(["--config", bad_cfg])
            assert exc.value.code == 1 and expected in capsys.readouterr().out
            mock_probe.assert_not_called()

    def test_trailing_backslash_uses_platform_separators(
        self, tmp_path, monkeypatch, capsys
    ):
        yaml_body = (
            "judge:\n  model_id: qwen-vl-bs\n  base_url: https://bs/v1\n  api_key: sk-bs\n"
        )
        if os.name == "nt":
            posix_cfg = tmp_path / "config.json"
            raw_backslash = f"{posix_cfg}\\"
        else:
            posix_cfg = tmp_path / "config.json\\"
            raw_backslash = str(posix_cfg)
        posix_cfg.write_text(yaml_body, encoding="utf-8")
        win_cfg = tmp_path / "win_config.json"
        win_cfg.write_text(yaml_body, encoding="utf-8")

        monkeypatch.setattr(os, "sep", "/")
        monkeypatch.setattr(os, "altsep", None)
        with patch.object(cjm, "check_multimodal", return_value=True) as mock_probe:
            with pytest.raises(SystemExit) as exc:
                cjm.main(["--config", raw_backslash])
        assert exc.value.code == 0
        assert mock_probe.call_args.args == ("qwen-vl-bs", "https://bs/v1", "sk-bs")

        with patch.object(cjm, "check_multimodal") as mock_probe:
            with pytest.raises(SystemExit) as exc:
                cjm.main(["--config", f"{posix_cfg}/"])
        assert exc.value.code == 1 and "directory" in capsys.readouterr().out
        mock_probe.assert_not_called()

        monkeypatch.setattr(os, "sep", "\\")
        monkeypatch.setattr(os, "altsep", "/")
        for bad_cfg in (f"{win_cfg}/", f"{win_cfg}\\"):
            with patch.object(cjm, "check_multimodal") as mock_probe:
                with pytest.raises(SystemExit) as exc:
                    cjm.main(["--config", bad_cfg])
            assert exc.value.code == 1 and "directory" in capsys.readouterr().out
            mock_probe.assert_not_called()
