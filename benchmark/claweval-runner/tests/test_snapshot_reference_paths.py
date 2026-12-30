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

"""Unit tests for sandbox_reference_paths() path filtering."""

from __future__ import annotations

from ce_runner.snapshot_images import sandbox_reference_paths


def test_sandbox_reference_paths_rejects_backslashes_and_windows_drives() -> None:
    files = [
        "good.png",
        "subdir/ref.PNG",
        "..\\secret.png",
        "sub\\..\\secret.png",
        "C:\\secret.png",
        "C:secret.png",
        "/etc/passwd.png",
        "../escape.png",
        "bad\x00.png",
        "helper.py",
    ]
    assert sandbox_reference_paths(files) == [
        "/workspace/good.png",
        "/workspace/subdir/ref.PNG",
    ]
