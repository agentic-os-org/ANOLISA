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

from swe_runner.trace_extraction.openclaw_jsonl import _strip_literal_cat_heredocs


def test_strip_literal_cat_heredocs_handles_subshell_prefix() -> None:
    cmd = "(cat <<'EOF'\npytest -q\ngit diff\nEOF\n)"
    stripped = _strip_literal_cat_heredocs(cmd)
    assert "pytest -q" not in stripped
    assert "git diff" not in stripped
