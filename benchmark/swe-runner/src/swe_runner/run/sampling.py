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

"""Create reproducible, repository-balanced case lists for small SWE runs."""

import hashlib
from collections import defaultdict, deque
from contextlib import suppress

from swe_runner.common.models import DatasetConfig
from swe_runner.common.path_validation import resolve_file_path
from swe_runner.run.dataset import load_dataset
from swe_runner.run.prompting.prompt_resources import validate_instance_id


def sample_cases(config: DatasetConfig, count: int, seed: int, output: str) -> None:
    """Select one case per active repository per round and write a new ID file."""
    if count < 1:
        raise ValueError("--count must be positive")
    path = resolve_file_path(output, label="--output")
    if path.exists():
        raise ValueError(f"--output already exists: {path}")

    groups: dict[str, list[str]] = defaultdict(list)
    seen: set[str] = set()
    for case in load_dataset(config):
        case_id = validate_instance_id(case.instance_id)
        if case_id.startswith(("#", "\ufeff")) or "\u2028" in case_id or "\u2029" in case_id:
            raise ValueError(f"Cannot represent {case_id!r} in --instances-file")
        if case_id in seen:
            raise ValueError(f"Duplicate instance_id: {case_id!r}")
        if not case.repo.strip():
            raise ValueError(f"Missing repo for {case_id!r}")
        seen.add(case_id)
        groups[case.repo].append(case_id)
    if count > len(seen):
        raise ValueError(f"Requested {count} cases but only {len(seen)} are available")

    def rank(value: str) -> tuple[bytes, str]:
        # Give both repositories and IDs a stable order independent of row order.
        return hashlib.sha256(f"{seed}:{value}".encode()).digest(), value

    active = deque(sorted(groups[repo], key=rank, reverse=True) for repo in sorted(groups, key=rank))
    selected = []
    for _ in range(count):
        cases = active.popleft()
        selected.append(cases.pop())
        if cases:
            active.append(cases)

    payload = ("\n".join(selected) + "\n").encode("utf-8")
    # A concurrent sampler may have created the destination while we loaded the split.
    handle = path.open("xb")
    try:
        with handle:
            handle.write(payload)
    except BaseException:
        with suppress(OSError):
            path.unlink()
        raise
