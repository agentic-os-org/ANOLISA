import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("script", "code", "diagnostic"),
    [
        ("check_api_key.py", 2, "no model/judge/user_agent_model entries"),
        ("check_judge_multimodal.py", 1, "API key not specified"),
    ],
)
def test_utf8_config_with_ascii_locale(tmp_path, script, code, diagnostic):
    config = tmp_path / "config.yaml"
    config.write_text("# 模型配置\njudge: {model_id: fixture}\n", encoding="utf-8")
    script_path = Path(__file__).resolve().parents[1] / "scripts" / script
    result = subprocess.run(
        [sys.executable, str(script_path), "--config", config.name],
        cwd=tmp_path,
        env={**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"},
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == code
    assert diagnostic.encode("ascii") in result.stdout + result.stderr
