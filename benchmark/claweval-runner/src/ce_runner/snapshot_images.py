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

"""Reference PNGs injected into the sandbox for post-trial comparisons."""

import base64
from pathlib import PurePosixPath, PureWindowsPath


def sandbox_reference_paths(files: object) -> list[str]:
    """Match the pinned injector's destination, excluding helper scripts."""
    if not isinstance(files, (list, tuple)):
        return []
    result: list[str] = []
    for name in files:
        if not isinstance(name, str) or not name.lower().endswith(".png"):
            continue
        if "\\" in name or "\x00" in name:
            continue
        if PurePosixPath(name).is_absolute() or PureWindowsPath(name).is_absolute() or PureWindowsPath(name).drive:
            continue
        if ".." in PurePosixPath(name).parts:
            continue
        result.append(f"/workspace/{name}")
    return result


def has_reference_image(record: object) -> bool:
    """A missing grader input, unlike a missing answer, invalidates the trial."""
    if (
        not isinstance(record, dict)
        or record.get("error")
        or record.get("capture_failed")
    ):
        return False
    data = record.get("content")
    if record.get("encoding") != "base64" or not isinstance(data, str):
        return False
    try:
        return base64.b64decode(data, validate=True).startswith(b"\x89PNG\r\n\x1a\n")
    except ValueError:
        return False
