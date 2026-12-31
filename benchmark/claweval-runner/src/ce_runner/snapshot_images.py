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


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_IHDR_DEPTHS = {
    0: frozenset((1, 2, 4, 8, 16)),
    2: frozenset((8, 16)),
    3: frozenset((1, 2, 4, 8)),
    4: frozenset((8, 16)),
    6: frozenset((8, 16)),
}


def _valid_reference_name(name: str) -> bool:
    """Reject names whose destination would escape or alias the workspace."""
    if not name or name.endswith("/"):
        return False
    if any(ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F or 0xD800 <= ord(char) <= 0xDFFF for char in name):
        return False
    if "\\" in name:
        return False
    if PurePosixPath(name).is_absolute() or PureWindowsPath(name).is_absolute() or PureWindowsPath(name).drive:
        return False
    for part in name.split("/"):
        if part in ("", ".", ".."):
            return False
    return True


def sandbox_reference_paths(files: object) -> list[str]:
    """Match the pinned injector's destination, excluding helper scripts."""
    if not isinstance(files, (list, tuple)):
        return []
    result: list[str] = []
    for name in files:
        if not isinstance(name, str) or not name.lower().endswith(".png"):
            continue
        if not _valid_reference_name(name):
            continue
        result.append(f"/workspace/{name}")
    return result


def _valid_chunk_type(kind: bytes) -> bool:
    """PNG chunk types consist of four ASCII letters."""
    if len(kind) != 4:
        return False
    for byte in kind:
        if not (65 <= byte <= 90 or 97 <= byte <= 122):
            return False
    return True


def _valid_ihdr(payload: bytes) -> bool:
    """Validate the header fields that constrain the remaining chunks."""
    if len(payload) != 13:
        return False
    width, height, depth, color_type, compression, filtering, interlace = struct.unpack(">IIBBBBB", payload)
    if not width or not height or width > 0x7FFFFFFF or height > 0x7FFFFFFF:
        return False
    if depth not in _IHDR_DEPTHS.get(color_type, ()):
        return False
    if compression != 0 or filtering != 0 or interlace not in (0, 1):
        return False
    return True


def _valid_palette(payload: bytes, color_type: int, bit_depth: int) -> bool:
    """Validate palette length, placement constraints, and indexed limits."""
    if len(payload) % 3 or not 3 <= len(payload) <= 768:
        return False
    if color_type not in (2, 3, 6):
        return False
    if color_type == 3:
        entries = len(payload) // 3
        if entries > 1 << bit_depth:
            return False
    return True


def _complete_png(data: bytes) -> bool:
    """Check the captured chunks without decompressing the image."""
    if not data.startswith(_PNG_SIGNATURE):
        return False

    view = memoryview(data)
    offset = 8
    has_image_data = False
    has_palette = False
    color_type = 0
    bit_depth = 0
    idat_finished = False
    # Each chunk has a length, a type, its payload and a CRC of type + payload.
    while offset + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, offset)
        if not _valid_chunk_type(kind):
            return False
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
        if kind == b"IHDR":
            payload = data[offset + 8 : end]
            if not _valid_ihdr(payload):
                return False
            bit_depth = payload[8]
            color_type = payload[9]
        elif kind == b"PLTE":
            if has_palette or has_image_data or not _valid_palette(data[offset + 8 : end], color_type, bit_depth):
                return False
            has_palette = True
        elif kind == b"IDAT":
            if idat_finished:
                return False
            if size:
                has_image_data = True
        elif has_image_data:
            idat_finished = True
        if kind == b"IEND":
            if size or end + 4 != len(data) or not has_image_data:
                return False
            if color_type == 3 and not has_palette:
                return False
            return True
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
