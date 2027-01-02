"""UTF-8 preflight tests for list_tasks machine output."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "list_tasks.py"
BAD = "T002_\udcd6\udcd0"
HIGH = "T002_\ud800"


def _load():
    spec = importlib.util.spec_from_file_location("list_tasks_utf8_preflight", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _rows(*names):
    return [{"directory_name": name} for name in names]


def _reject(monkeypatch, capsys, rows, fmt):
    module = _load()
    monkeypatch.setattr(module, "scan_tasks", lambda **kwargs: rows)
    monkeypatch.setattr(sys, "argv", ["list_tasks.py", "--format", fmt])
    with pytest.raises(SystemExit) as error:
        module.main()
    return error.value.code, capsys.readouterr()


def _run(monkeypatch, capsys, rows, fmt):
    module = _load()
    monkeypatch.setattr(module, "scan_tasks", lambda **kwargs: rows)
    monkeypatch.setattr(sys, "argv", ["list_tasks.py", "--format", fmt])
    module.main()
    return capsys.readouterr()


def test_names_rejects_low_surrogate_before_output(monkeypatch, capsys):
    code, captured = _reject(monkeypatch, capsys, _rows(BAD), "names")
    assert code == 2
    assert captured.out == ""


def test_json_rejects_low_surrogate_before_output(monkeypatch, capsys):
    code, captured = _reject(monkeypatch, capsys, _rows(BAD), "json")
    assert code == 2
    assert captured.out == ""


def test_names_rejects_high_surrogate_before_output(monkeypatch, capsys):
    code, captured = _reject(monkeypatch, capsys, _rows(HIGH), "names")
    assert code == 2
    assert captured.out == ""


def test_json_rejects_high_surrogate_before_output(monkeypatch, capsys):
    code, captured = _reject(monkeypatch, capsys, _rows(HIGH), "json")
    assert code == 2
    assert captured.out == ""


def test_names_error_names_offending_directory(monkeypatch, capsys):
    _, captured = _reject(monkeypatch, capsys, _rows(BAD), "names")
    assert repr(BAD) in captured.err


def test_json_error_names_offending_directory(monkeypatch, capsys):
    _, captured = _reject(monkeypatch, capsys, _rows(BAD), "json")
    assert repr(BAD) in captured.err


def test_names_error_reports_utf8_surrogate_reason(monkeypatch, capsys):
    _, captured = _reject(monkeypatch, capsys, _rows(BAD), "names")
    assert "UTF-8" in captured.err
    assert "surrogate" in captured.err.lower()


def test_json_error_reports_utf8_surrogate_reason(monkeypatch, capsys):
    _, captured = _reject(monkeypatch, capsys, _rows(BAD), "json")
    assert "UTF-8" in captured.err
    assert "surrogate" in captured.err.lower()


def test_names_error_suggests_rename_and_filters(monkeypatch, capsys):
    _, captured = _reject(monkeypatch, capsys, _rows(BAD), "names")
    assert "rename" in captured.err and "--prefix" in captured.err
    assert "--difficulty" in captured.err and "--tag" in captured.err


def test_json_error_suggests_rename_and_filters(monkeypatch, capsys):
    _, captured = _reject(monkeypatch, capsys, _rows(BAD), "json")
    assert "rename" in captured.err and "--prefix" in captured.err
    assert "--difficulty" in captured.err and "--tag" in captured.err


def test_names_emits_nothing_after_valid_entries(monkeypatch, capsys):
    code, captured = _reject(monkeypatch, capsys, _rows("T001", "T002", BAD), "names")
    assert code == 2
    assert captured.out == ""


def test_json_emits_nothing_after_valid_entries(monkeypatch, capsys):
    code, captured = _reject(monkeypatch, capsys, _rows("T001", "T002", BAD), "json")
    assert code == 2
    assert captured.out == ""


def test_names_emits_nothing_when_bad_entry_first(monkeypatch, capsys):
    code, captured = _reject(monkeypatch, capsys, _rows(BAD, "T001"), "names")
    assert code == 2
    assert captured.out == ""


def test_json_emits_nothing_when_bad_entry_first(monkeypatch, capsys):
    code, captured = _reject(monkeypatch, capsys, _rows(BAD, "T001"), "json")
    assert code == 2
    assert captured.out == ""


def test_names_checks_utf8_before_batch_selector_rules(monkeypatch, capsys):
    _, captured = _reject(monkeypatch, capsys, _rows(" T002", BAD), "names")
    assert "UTF-8" in captured.err
    assert "--tasks-file" not in captured.err


def test_names_accepts_valid_utf8_directories(monkeypatch, capsys):
    captured = _run(monkeypatch, capsys, _rows("T001", "T002_翻译"), "names")
    assert captured.out.splitlines() == ["T001", "T002_翻译"]


def test_json_accepts_valid_utf8_directories(monkeypatch, capsys):
    rows = _rows("T001", "T002_翻译")
    captured = _run(monkeypatch, capsys, rows, "json")
    assert json.loads(captured.out) == rows


def test_names_accepts_empty_selection(monkeypatch, capsys):
    captured = _run(monkeypatch, capsys, [], "names")
    assert captured.out == ""


def test_json_accepts_empty_selection(monkeypatch, capsys):
    captured = _run(monkeypatch, capsys, [], "json")
    assert captured.out == "[]\n"


def test_names_keeps_batch_selector_rejection(monkeypatch, capsys):
    code, captured = _reject(monkeypatch, capsys, _rows("T001", " T002"), "names")
    assert code == 2
    assert "--tasks-file" in captured.err and captured.out == ""


def test_names_high_surrogate_error_includes_repr(monkeypatch, capsys):
    code, captured = _reject(monkeypatch, capsys, _rows(HIGH), "names")
    assert code == 2 and repr(HIGH) in captured.err


def test_json_high_surrogate_error_includes_repr(monkeypatch, capsys):
    code, captured = _reject(monkeypatch, capsys, _rows(HIGH), "json")
    assert code == 2 and repr(HIGH) in captured.err


def test_utf8_helper_reports_reason_and_accepts_valid_name():
    module = _load()
    assert "surrogate" in (module._utf8_name_error(BAD) or "").lower()
    assert module._utf8_name_error("T002_翻译") is None
