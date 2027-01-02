"""Filtering and scan tests for unrepresentable task directory names."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "list_tasks.py"
BAD = "M002_\udcd6\udcd0"
BAD_T = "T002_\udcd6\udcd0"


class _FakeDir:
    def __init__(self, name: str, manifest: Path):
        self.name = name
        self._manifest = manifest

    def is_symlink(self) -> bool:
        return False

    def is_dir(self) -> bool:
        return True

    def __truediv__(self, name: str) -> Path:
        return self._manifest if name == "task.yaml" else self._manifest.parent / name

    def __lt__(self, other: "_FakeDir") -> bool:
        return self.name < other.name


def _load():
    spec = importlib.util.spec_from_file_location("list_tasks_unrepresentable_filter", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _install(monkeypatch, tmp_path: Path, specs):
    manifests = tmp_path / "manifests"
    manifests.mkdir()
    entries = []
    for index, (name, metadata) in enumerate(specs):
        manifest = manifests / f"task-{index}.yaml"
        manifest.write_text(metadata, encoding="utf-8")
        entries.append(_FakeDir(name, manifest))
    root = tmp_path / "tasks"
    root.mkdir()
    original = Path.iterdir

    def fake_iterdir(self):
        if self == root:
            return iter(entries)
        return original(self)

    monkeypatch.setattr(Path, "iterdir", fake_iterdir)
    return root, entries


def _main(monkeypatch, capsys, argv):
    module = _load()
    monkeypatch.setattr(sys, "argv", ["list_tasks.py", *argv])
    with pytest.raises(SystemExit) as error:
        module.main()
    return error.value.code, capsys.readouterr()


def _ok(monkeypatch, capsys, argv):
    module = _load()
    monkeypatch.setattr(sys, "argv", ["list_tasks.py", *argv])
    module.main()
    return capsys.readouterr()


def test_scan_tasks_preserves_unrepresentable_directory_name(tmp_path, monkeypatch):
    module = _load()
    root, _ = _install(monkeypatch, tmp_path, [(BAD, "task_id: M002\ndifficulty: easy\n")])
    rows = module.scan_tasks(tasks_dir=root)
    assert rows[0]["directory_name"] == BAD


def test_scan_tasks_reads_metadata_for_unrepresentable_directory(tmp_path, monkeypatch):
    module = _load()
    metadata = "task_id: T002\ntask_name: Demo\ndifficulty: hard\n"
    root, _ = _install(monkeypatch, tmp_path, [(BAD_T, metadata)])
    row = module.scan_tasks(tasks_dir=root)[0]
    assert (row["directory_name"], row["task_id"], row["difficulty"]) == (BAD_T, "T002", "hard")


def test_prefix_filter_excludes_unrepresentable_directory(tmp_path, monkeypatch, capsys):
    specs = [("T001", "task_id: T001\ndifficulty: easy\n"), (BAD, "task_id: M002\ndifficulty: easy\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    captured = _ok(monkeypatch, capsys, ["--tasks-dir", str(root), "--prefix", "T", "--format", "names"])
    assert captured.out.splitlines() == ["T001"]


def test_prefix_filter_excludes_bad_directory_sorted_before_valid(tmp_path, monkeypatch, capsys):
    specs = [(BAD, "task_id: M002\ndifficulty: easy\n"), ("T001", "task_id: T001\ndifficulty: easy\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    captured = _ok(monkeypatch, capsys, ["--tasks-dir", str(root), "--prefix", "T", "--format", "names"])
    assert captured.out.splitlines() == ["T001"]


def test_difficulty_filter_excludes_unrepresentable_directory(tmp_path, monkeypatch, capsys):
    specs = [("T001", "task_id: T001\ndifficulty: easy\n"), (BAD, "task_id: M002\ndifficulty: hard\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    captured = _ok(monkeypatch, capsys, ["--tasks-dir", str(root), "--difficulty", "easy", "--format", "names"])
    assert captured.out.splitlines() == ["T001"]


def test_tag_filter_excludes_unrepresentable_directory(tmp_path, monkeypatch, capsys):
    specs = [("T001", "task_id: T001\ntags: [general]\n"), (BAD, "task_id: M002\ntags: [other]\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    captured = _ok(monkeypatch, capsys, ["--tasks-dir", str(root), "--tag", "general", "--format", "names"])
    assert captured.out.splitlines() == ["T001"]


def test_prefix_filter_selecting_bad_directory_fails(tmp_path, monkeypatch, capsys):
    specs = [("T001", "task_id: T001\ndifficulty: easy\n"), (BAD_T, "task_id: T002\ndifficulty: easy\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    code, captured = _main(monkeypatch, capsys, ["--tasks-dir", str(root), "--prefix", "T", "--format", "names"])
    assert code == 2 and captured.out == ""


def test_difficulty_filter_selecting_bad_directory_fails(tmp_path, monkeypatch, capsys):
    specs = [("T001", "task_id: T001\ndifficulty: easy\n"), (BAD, "task_id: M002\ndifficulty: hard\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    code, captured = _main(monkeypatch, capsys, ["--tasks-dir", str(root), "--difficulty", "hard", "--format", "names"])
    assert code == 2 and captured.out == ""


def test_tag_filter_selecting_bad_directory_fails(tmp_path, monkeypatch, capsys):
    specs = [("T001", "task_id: T001\ntags: [general]\n"), (BAD, "task_id: M002\ntags: [other]\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    code, captured = _main(monkeypatch, capsys, ["--tasks-dir", str(root), "--tag", "other", "--format", "names"])
    assert code == 2 and captured.out == ""


def test_unfiltered_names_rejects_unrepresentable_directory(tmp_path, monkeypatch, capsys):
    specs = [("T001", "task_id: T001\ndifficulty: easy\n"), (BAD, "task_id: M002\ndifficulty: easy\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    code, captured = _main(monkeypatch, capsys, ["--tasks-dir", str(root), "--format", "names"])
    assert code == 2 and captured.out == ""


def test_unfiltered_json_rejects_unrepresentable_directory(tmp_path, monkeypatch, capsys):
    specs = [("T001", "task_id: T001\ndifficulty: easy\n"), (BAD, "task_id: M002\ndifficulty: easy\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    code, captured = _main(monkeypatch, capsys, ["--tasks-dir", str(root), "--format", "json"])
    assert code == 2 and captured.out == ""


def test_names_filter_error_identifies_surrogate_name(tmp_path, monkeypatch, capsys):
    specs = [("T001", "task_id: T001\ndifficulty: easy\n"), (BAD_T, "task_id: T002\ndifficulty: easy\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    _, captured = _main(monkeypatch, capsys, ["--tasks-dir", str(root), "--prefix", "T", "--format", "names"])
    assert repr(BAD_T) in captured.err and "UTF-8" in captured.err


def test_json_filter_error_identifies_surrogate_name(tmp_path, monkeypatch, capsys):
    specs = [("T001", "task_id: T001\ndifficulty: easy\n"), (BAD_T, "task_id: T002\ndifficulty: easy\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    _, captured = _main(monkeypatch, capsys, ["--tasks-dir", str(root), "--prefix", "T", "--format", "json"])
    assert repr(BAD_T) in captured.err and "UTF-8" in captured.err


def test_names_filter_error_recommends_rename_or_filters(tmp_path, monkeypatch, capsys):
    specs = [(BAD_T, "task_id: T002\ndifficulty: easy\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    _, captured = _main(monkeypatch, capsys, ["--tasks-dir", str(root), "--format", "names"])
    assert "rename" in captured.err and "--prefix" in captured.err
    assert "--difficulty" in captured.err and "--tag" in captured.err


def test_json_filter_error_recommends_rename_or_filters(tmp_path, monkeypatch, capsys):
    specs = [(BAD_T, "task_id: T002\ndifficulty: easy\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    _, captured = _main(monkeypatch, capsys, ["--tasks-dir", str(root), "--format", "json"])
    assert "rename" in captured.err and "--prefix" in captured.err
    assert "--difficulty" in captured.err and "--tag" in captured.err


def test_names_filtered_empty_selection_ignores_bad_directory(tmp_path, monkeypatch, capsys):
    specs = [("T001", "task_id: T001\ndifficulty: easy\n"), (BAD, "task_id: M002\ndifficulty: easy\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    captured = _ok(monkeypatch, capsys, ["--tasks-dir", str(root), "--prefix", "C", "--format", "names"])
    assert captured.out == ""


def test_json_filtered_empty_selection_ignores_bad_directory(tmp_path, monkeypatch, capsys):
    specs = [("T001", "task_id: T001\ndifficulty: easy\n"), (BAD, "task_id: M002\ndifficulty: easy\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    captured = _ok(monkeypatch, capsys, ["--tasks-dir", str(root), "--prefix", "C", "--format", "json"])
    assert captured.out == "[]\n"


def test_names_selected_bad_directory_suppresses_all_rows(tmp_path, monkeypatch, capsys):
    specs = [("T001", "task_id: T001\ndifficulty: easy\n"), (BAD_T, "task_id: T002\ndifficulty: easy\n"), ("T003", "task_id: T003\ndifficulty: easy\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    code, captured = _main(monkeypatch, capsys, ["--tasks-dir", str(root), "--prefix", "T", "--format", "names"])
    assert code == 2 and captured.out == ""


def test_json_selected_bad_directory_suppresses_all_rows(tmp_path, monkeypatch, capsys):
    specs = [("T001", "task_id: T001\ndifficulty: easy\n"), (BAD_T, "task_id: T002\ndifficulty: easy\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    code, captured = _main(monkeypatch, capsys, ["--tasks-dir", str(root), "--prefix", "T", "--format", "json"])
    assert code == 2 and captured.out == ""


def test_grouped_output_keeps_surrogate_fallback(tmp_path, monkeypatch, capsys):
    specs = [(BAD_T, "difficulty: easy\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    captured = _ok(monkeypatch, capsys, ["--tasks-dir", str(root), "--format", "grouped"])
    assert r"T002_\udcd6\udcd0" in captured.out


def test_grouped_output_ignores_machine_preflight(tmp_path, monkeypatch, capsys):
    specs = [(BAD, "task_id: M002\ndifficulty: easy\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    captured = _ok(monkeypatch, capsys, ["--tasks-dir", str(root), "--format", "grouped"])
    assert "M002" in captured.out and "Grand total: 1 tasks" in captured.out


def test_manifest_task_id_prefix_controls_bad_directory_selection(tmp_path, monkeypatch, capsys):
    specs = [("T001", "task_id: T001\ndifficulty: easy\n"), (BAD_T, "task_id: M002\ndifficulty: easy\n")]
    root, _ = _install(monkeypatch, tmp_path, specs)
    code, captured = _main(monkeypatch, capsys, ["--tasks-dir", str(root), "--prefix", "M", "--format", "names"])
    assert code == 2 and captured.out == ""
