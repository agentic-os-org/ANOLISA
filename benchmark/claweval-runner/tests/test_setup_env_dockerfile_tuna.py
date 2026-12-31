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

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import patch


def test_patch_dockerfile_remove_tuna_mirror_strips_dangling_backslash(
    tmp_path: Path,
) -> None:
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    spec = importlib.util.spec_from_file_location("setup_env_tuna", scripts / "setup_env.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    claw_eval_dir = tmp_path / "claw-eval"
    claw_eval_dir.mkdir(parents=True)
    dockerfile = claw_eval_dir / "Dockerfile.agent"
    dockerfile.write_text(
        "FROM python:3.11-slim\n"
        "RUN pip install --no-cache-dir \\\n"
        "  -r requirements.txt \\\n"
        "  -i https://pypi.tuna.tsinghua.edu.cn/simple \\\n"
        "  --trusted-host pypi.tuna.tsinghua.edu.cn\n"
        "COPY . /app\n",
        encoding="utf-8",
    )

    with patch.object(mod, "CLAW_EVAL_DIR", claw_eval_dir):
        mod.patch_dockerfile_remove_tuna_mirror()

    assert dockerfile.read_text(encoding="utf-8") == (
        "FROM python:3.11-slim\n"
        "RUN pip install --no-cache-dir \\\n"
        "  -r requirements.txt\n"
        "COPY . /app\n"
    )
