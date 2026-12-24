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

"""Select batch artifacts without mistaking single-task runs for batches."""

from pathlib import Path


def find_latest_batch_dir(trace_root: Path) -> Path | None:
    """Accept a batch directory or find the child with the newest batch results."""
    try:
        if (trace_root / "batch_results.json").is_file():
            return trace_root
        if not trace_root.is_dir():
            return None
        entries = list(trace_root.iterdir())
    except OSError:
        return None

    candidates: list[tuple[int, int, str, Path]] = []
    for child in entries:
        try:
            results = child / "batch_results.json"
            if child.is_dir() and results.is_file():
                candidates.append(
                    (results.stat().st_mtime_ns, child.stat().st_mtime_ns, child.name, child)
                )
        except OSError:
            continue
    newest = max(candidates, key=lambda item: item[:3], default=None)
    return newest[3] if newest is not None else None
