# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import json
import sys

import pytest

from reportgen import ReportError
from reportgen.l4 import read_predictions
from reportgen.model import read_json

DEEP_NESTING_DEPTH = sys.getrecursionlimit() * 50


def _deep_document_recurses() -> bool:
    try:
        json.loads("[" * DEEP_NESTING_DEPTH + "]" * DEEP_NESTING_DEPTH)
    except RecursionError:
        return True
    return False


DEEP_DOCUMENT_RECURSES = _deep_document_recurses()


def _deep_object() -> str:
    return '{"a": ' + "[" * DEEP_NESTING_DEPTH + "]" * DEEP_NESTING_DEPTH + "}"


def _huge_object() -> str:
    return '{"a": ' + "9" * 5000 + "}"


@pytest.mark.skipif(not DEEP_DOCUMENT_RECURSES, reason="interpreter decodes deep nesting")
@pytest.mark.parametrize("reader", [read_json, read_predictions])
def test_deep_document_is_rejected(tmp_path, reader):
    path = tmp_path / "deep.json"
    path.write_text(_deep_object(), encoding="utf-8")
    match = "无法读取或解析" if reader is read_predictions else "输入内容不可解析"
    with pytest.raises(ReportError, match=match):
        reader(path)


@pytest.mark.parametrize("reader", [read_json, read_predictions])
def test_huge_integer_document_is_rejected(tmp_path, reader):
    path = tmp_path / "huge.json"
    path.write_text(_huge_object(), encoding="utf-8")
    match = "无法读取或解析" if reader is read_predictions else "输入内容不可解析"
    with pytest.raises(ReportError, match=match):
        reader(path)
