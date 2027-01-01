"""Regression tests for post-edit-format's stdin path extraction.

Run locally only: the AgentSight CI workflows collect pytest scripts/tests,
not this develop-skills test file.
"""

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).with_name("post-edit-format.py")
_spec = importlib.util.spec_from_file_location("post_edit_format", SCRIPT)
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)
extract_paths = _module.extract_paths


def test_hook_payload_with_null_edits_keeps_tool_input_path():
    # An optional "edits" serialized as null must not discard the path that
    # was already parsed from tool_input.
    raw = '{"tool_name":"Edit","tool_input":{"file_path":"/repo/a.py"},"edits":null}'
    assert extract_paths(raw) == ["/repo/a.py"]


def test_hook_payload_with_scalar_edits_keeps_tool_input_path():
    raw = '{"tool_input":{"file_path":"/repo/a.py"},"edits":5}'
    assert extract_paths(raw) == ["/repo/a.py"]


def test_multiedit_payload_collects_all_paths():
    raw = (
        '{"tool_input":{"file_path":"/repo/a.py"},'
        '"edits":[{"file_path":"/repo/b.py"}]}'
    )
    assert extract_paths(raw) == ["/repo/a.py", "/repo/b.py"]


def test_top_level_file_path():
    assert extract_paths('{"file_path":"/repo/a.py"}') == ["/repo/a.py"]


def test_plain_text_still_falls_back_to_lines():
    assert extract_paths("/repo/a.py\n\n/repo/b.py\n") == ["/repo/a.py", "/repo/b.py"]


def test_hook_payload_with_non_string_paths_is_ignored():
    assert extract_paths('{"tool_input":{"file_path":["/repo/a.py"]}}') == []
    assert extract_paths('{"tool_input":{"file_path":123}}') == []
    assert extract_paths('{"tool_input":{"file_path":""}}') == []


def test_oversized_integer_payload_falls_back_to_lines(monkeypatch):
    raw = '{"tool_input":{"file_path":"/repo/a.py"},"n":' + "9" * 5000 + "}"

    def raise_value_error(_raw):
        raise ValueError("Exceeds the limit for integer string conversion")

    monkeypatch.setattr(_module.json, "loads", raise_value_error)
    assert extract_paths(raw) == [raw]


def test_deeply_nested_payload_falls_back_to_lines(monkeypatch):
    raw = "[" * 20000 + "]" * 20000

    def raise_recursion_error(_raw):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(_module.json, "loads", raise_recursion_error)
    assert extract_paths(raw) == [raw]
