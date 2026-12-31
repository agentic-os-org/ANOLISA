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

"""Unit tests for temp directory cleanup in scripts/run_integration_test.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import patch

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "run_integration_test.py"


def _load_mod():
    spec = importlib.util.spec_from_file_location("run_integration_test_mod", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def test_create_temp_tasks_dir_cleans_up_on_symlink_error(tmp_path: Path) -> None:
    mod = _load_mod()
    fake_ce = tmp_path / "claw-eval"
    (fake_ce / "mock_services").mkdir(parents=True)
    (fake_ce / "tasks" / "T001").mkdir(parents=True)

    created_dirs: list[Path] = []
    real_mkdtemp = mod.tempfile.mkdtemp

    def tracking_mkdtemp(**kwargs):
        d = real_mkdtemp(dir=tmp_path, **kwargs)
        created_dirs.append(Path(d))
        return d

    with (
        patch.object(mod, "CLAW_EVAL_DIR", fake_ce),
        patch.object(mod.tempfile, "mkdtemp", side_effect=tracking_mkdtemp),
        patch.object(Path, "symlink_to", side_effect=OSError("symlink denied")),
        pytest.raises(OSError, match="symlink denied"),
    ):
        mod._create_temp_tasks_dir(["T001"])

    assert len(created_dirs) == 1
    assert not created_dirs[0].exists()
