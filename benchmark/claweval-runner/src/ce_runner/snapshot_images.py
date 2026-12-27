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
import binascii
import struct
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


def _complete_png(data: bytes) -> bool:
    """Check the captured chunks without decompressing the image."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False

    view = memoryview(data)
    offset = 8
    has_image_data = False
    # Each chunk has a length, a type, its payload and a CRC of type + payload.
    while offset + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, offset)
        if offset == 8 and (kind != b"IHDR" or size != 13):
            return False
        if offset != 8 and kind == b"IHDR":
            return False
        end = offset + 8 + size
        if end + 4 > len(data):
            return False
        (expected,) = struct.unpack_from(">I", data, end)
        if binascii.crc32(view[offset + 4 : end]) != expected:
            return False
        if kind == b"IDAT" and size:
            has_image_data = True
        if kind == b"IEND":
            return has_image_data and size == 0 and end + 4 == len(data)
        offset = end + 4
    return False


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
        return _complete_png(base64.b64decode(data, validate=True))
    except ValueError:
        return False
