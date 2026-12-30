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

"""Unit tests for PNG chunk validation in snapshot_images."""

from __future__ import annotations

import base64
import binascii
import struct

from ce_runner import snapshot_images

SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _chunk(kind: bytes, payload: bytes = b"") -> bytes:
    body = kind + payload
    return struct.pack(">I", len(payload)) + body + struct.pack(">I", binascii.crc32(body) & 0xFFFFFFFF)


def _ihdr(
    width: int = 1,
    height: int = 1,
    depth: int = 8,
    color_type: int = 2,
    compression: int = 0,
    filtering: int = 0,
    interlace: int = 0,
) -> bytes:
    return struct.pack(">IIBBBBB", width, height, depth, color_type, compression, filtering, interlace)


def _png(*chunks: bytes) -> bytes:
    return SIGNATURE + b"".join(chunks)


def _rgb_png() -> bytes:
    return _png(_chunk(b"IHDR", _ihdr()), _chunk(b"IDAT", b"\x00"), _chunk(b"IEND"))


def _indexed_png(palette: bytes = b"\x00\x00\x00") -> bytes:
    return _png(
        _chunk(b"IHDR", _ihdr(depth=8, color_type=3)),
        _chunk(b"PLTE", palette),
        _chunk(b"IDAT", b"\x00"),
        _chunk(b"IEND"),
    )


def test_valid_chunk_type_accepts_ascii_letters_only() -> None:
    valid = [b"IHDR", b"IDAT", b"IEND", b"PLTE", b"tEXt", b"iTXt"]
    invalid = [b"", b"ID", b"IDATX", b"ID1T", b"ID T", b"\x00DAT", b"ID\x7fT"]
    for kind in valid:
        assert snapshot_images._valid_chunk_type(kind) is True, kind
    for kind in invalid:
        assert snapshot_images._valid_chunk_type(kind) is False, kind


def test_valid_ihdr_accepts_legal_depth_and_color_pairs() -> None:
    legal = {
        0: (1, 2, 4, 8, 16),
        2: (8, 16),
        3: (1, 2, 4, 8),
        4: (8, 16),
        6: (8, 16),
    }
    for color_type, depths in legal.items():
        for depth in depths:
            assert snapshot_images._valid_ihdr(_ihdr(depth=depth, color_type=color_type)) is True
            if depth not in depths:
                continue


def test_valid_ihdr_rejects_zero_and_oversized_dimensions() -> None:
    cases = [
        _ihdr(width=0),
        _ihdr(height=0),
        _ihdr(width=0x80000000),
        _ihdr(height=0x80000000),
    ]
    for payload in cases:
        assert snapshot_images._valid_ihdr(payload) is False
    assert snapshot_images._valid_ihdr(_ihdr(width=0x7FFFFFFF, height=0x7FFFFFFF)) is True


def test_valid_ihdr_rejects_illegal_depth_color_and_methods() -> None:
    cases = [
        _ihdr(depth=3, color_type=2),
        _ihdr(depth=16, color_type=3),
        _ihdr(depth=4, color_type=6),
        _ihdr(color_type=1),
        _ihdr(color_type=5),
        _ihdr(color_type=7),
        _ihdr(compression=1),
        _ihdr(filtering=1),
        _ihdr(interlace=2),
    ]
    for payload in cases:
        assert snapshot_images._valid_ihdr(payload) is False
    assert snapshot_images._valid_ihdr(b"\x00" * 12) is False
    assert snapshot_images._valid_ihdr(b"\x00" * 14) is False


def test_valid_palette_checks_size_color_type_and_depth_limit() -> None:
    assert snapshot_images._valid_palette(b"\x00\x00\x00", 3, 8) is True
    assert snapshot_images._valid_palette(b"\x00" * 6, 3, 1) is True
    assert snapshot_images._valid_palette(b"\x00" * 9, 3, 1) is False
    assert snapshot_images._valid_palette(b"\x00" * 6, 2, 8) is True
    assert snapshot_images._valid_palette(b"\x00" * 6, 6, 16) is True
    invalid = [
        (b"", 3, 8),
        (b"\x00\x00", 3, 8),
        (b"\x00\x00\x00", 0, 8),
        (b"\x00\x00\x00", 4, 8),
        (b"\x00\x00\x00", 1, 8),
        (b"\x00" * 771, 2, 8),
    ]
    for payload, color_type, depth in invalid:
        assert snapshot_images._valid_palette(payload, color_type, depth) is False


def test_complete_png_accepts_rgb_and_indexed_images() -> None:
    samples = [_rgb_png(), _indexed_png(), _png(_chunk(b"IHDR", _ihdr()), _chunk(b"IDAT", b"\x00"), _chunk(b"IDAT", b"\x01"), _chunk(b"IEND"))]
    for sample in samples:
        assert snapshot_images._complete_png(sample) is True


def test_complete_png_accepts_ancillary_chunks_around_image_data() -> None:
    sample = _png(
        _chunk(b"IHDR", _ihdr()),
        _chunk(b"tEXt", b"k\x00v"),
        _chunk(b"IDAT", b"\x00"),
        _chunk(b"tEXt", b"k\x00v"),
        _chunk(b"IEND"),
    )
    assert snapshot_images._complete_png(sample) is True


def test_complete_png_rejects_bad_ihdr_fields() -> None:
    payloads = [
        _ihdr(width=0),
        _ihdr(height=0),
        _ihdr(depth=3, color_type=2),
        _ihdr(compression=1),
        _ihdr(filtering=1),
        _ihdr(interlace=2),
    ]
    for payload in payloads:
        sample = _png(_chunk(b"IHDR", payload), _chunk(b"IDAT", b"\x00"), _chunk(b"IEND"))
        assert snapshot_images._complete_png(sample) is False


def test_complete_png_rejects_invalid_chunk_type_bytes() -> None:
    for kind in (b"ID1T", b"ID T", b"\x00DAT", b"id\x7ft"):
        sample = _png(_chunk(b"IHDR", _ihdr()), _chunk(kind, b"\x00"), _chunk(b"IEND"))
        assert snapshot_images._complete_png(sample) is False


def test_complete_png_requires_palette_for_indexed_images() -> None:
    missing = _png(_chunk(b"IHDR", _ihdr(color_type=3)), _chunk(b"IDAT", b"\x00"), _chunk(b"IEND"))
    assert snapshot_images._complete_png(missing) is False
    too_large = _png(
        _chunk(b"IHDR", _ihdr(depth=1, color_type=3)),
        _chunk(b"PLTE", b"\x00" * 9),
        _chunk(b"IDAT", b"\x00"),
        _chunk(b"IEND"),
    )
    assert snapshot_images._complete_png(too_large) is False
    assert snapshot_images._complete_png(_indexed_png()) is True


def test_complete_png_rejects_duplicate_or_late_palette() -> None:
    duplicate = _png(
        _chunk(b"IHDR", _ihdr(color_type=3)),
        _chunk(b"PLTE", b"\x00\x00\x00"),
        _chunk(b"PLTE", b"\x00\x00\x00"),
        _chunk(b"IDAT", b"\x00"),
        _chunk(b"IEND"),
    )
    assert snapshot_images._complete_png(duplicate) is False
    late = _png(
        _chunk(b"IHDR", _ihdr(color_type=3)),
        _chunk(b"IDAT", b"\x00"),
        _chunk(b"PLTE", b"\x00\x00\x00"),
        _chunk(b"IEND"),
    )
    assert snapshot_images._complete_png(late) is False
    suggested = _png(
        _chunk(b"IHDR", _ihdr(color_type=2)),
        _chunk(b"PLTE", b"\x00\x00\x00"),
        _chunk(b"IDAT", b"\x00"),
        _chunk(b"IEND"),
    )
    assert snapshot_images._complete_png(suggested) is True


def test_complete_png_rejects_non_consecutive_idat_chunks() -> None:
    split = _png(
        _chunk(b"IHDR", _ihdr()),
        _chunk(b"IDAT", b"\x00"),
        _chunk(b"tEXt", b"k\x00v"),
        _chunk(b"IDAT", b"\x01"),
        _chunk(b"IEND"),
    )
    assert snapshot_images._complete_png(split) is False
    consecutive = _png(_chunk(b"IHDR", _ihdr()), _chunk(b"IDAT", b"\x00"), _chunk(b"IDAT", b"\x01"), _chunk(b"IEND"))
    assert snapshot_images._complete_png(consecutive) is True


def test_complete_png_rejects_bad_signature_crc_and_iend_shapes() -> None:
    valid = _rgb_png()
    broken_crc = bytearray(valid)
    broken_crc[-1] ^= 0xFF
    cases = [
        b"\x88PNG\r\n\x1a\n" + valid[8:],
        bytes(broken_crc),
        valid[:-4],
        valid + b"\x00",
        _png(_chunk(b"IHDR", _ihdr()), _chunk(b"IDAT", b"\x00"), _chunk(b"IEND", b"x")),
        _png(_chunk(b"IHDR", _ihdr()), _chunk(b"IEND")),
        _png(_chunk(b"IHDR", _ihdr()), _chunk(b"IDAT")),
    ]
    for sample in cases:
        assert snapshot_images._complete_png(sample) is False


def test_has_reference_image_validates_png_payload() -> None:
    good = {"encoding": "base64", "content": base64.b64encode(_rgb_png()).decode()}
    assert snapshot_images.has_reference_image(good) is True
    bad_png = _png(_chunk(b"IHDR", _ihdr(width=0)), _chunk(b"IDAT", b"\x00"), _chunk(b"IEND"))
    bad = {"encoding": "base64", "content": base64.b64encode(bad_png).decode()}
    assert snapshot_images.has_reference_image(bad) is False
    records = [
        None,
        {"encoding": "base64", "content": "not-base64"},
        {"encoding": "base64", "content": good["content"], "error": "boom"},
        {"encoding": "base64", "content": good["content"], "capture_failed": True},
        {"encoding": "hex", "content": good["content"]},
    ]
    for record in records:
        assert snapshot_images.has_reference_image(record) is False
