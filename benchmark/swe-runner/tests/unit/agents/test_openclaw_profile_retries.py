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

import hashlib
from pathlib import Path

from swe_runner.agents.openclaw.profile import _profile_candidates


def test_profile_candidates_sort_retries_numerically_and_ignore_non_ascii(
    tmp_path: Path,
) -> None:
    instance_id = "repo__pkg-1"
    digest = hashlib.sha256(instance_id.encode("utf-8")).hexdigest()[:12]
    fallback = f"{instance_id}--{digest}"
    owned = {fallback, f"{fallback}-10", f"{fallback}-2", f"{fallback}-1", f"{fallback}-²"}
    for name in owned:
        (tmp_path / name).mkdir()

    candidates = [
        p.name
        for p in _profile_candidates(tmp_path, instance_id, owned=owned)
        if p.name.startswith(fallback)
    ]
    assert candidates == [fallback, f"{fallback}-1", f"{fallback}-2", f"{fallback}-10"]
