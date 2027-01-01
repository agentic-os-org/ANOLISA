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

"""Tests for scripts/task_index_map.py.

Covers:
- Normal path: 1-based index assigned over name-sorted task dirs
- Index ordering matches discover_tasks (name-sorted)
- --prefix filtering re-indexes the filtered list and round-trips with --range
- Backward-compat default tasks-dir resolves
- Edge cases: empty dir, dirs without task.yaml, non-existent dir
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "src"))

from task_index_map import scan_task_index  # noqa: E402


def _make_tasks(base: Path, names: list[str], with_yaml: bool = True) -> None:
    for name in names:
        d = base / name
        d.mkdir()
        if with_yaml:
            (d / "task.yaml").write_text(f"task_id: {name}\n")


def test_index_cli_writes_utf8_even_on_ascii_stdout(tmp_path: Path) -> None:
    _make_tasks(tmp_path, ["T001", "T002_翻译"])
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts/task_index_map.py"), "--tasks-dir", str(tmp_path)],
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "ascii"},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.decode("utf-8").splitlines() == ["1\tT001", "2\tT002_翻译"]


@pytest.mark.parametrize("separator", ["\t", "\r", "\n", "\udcff"])
def test_index_cli_rejects_ambiguous_tsv_before_output(
    separator: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import task_index_map

    name = f"T002{separator}extra"
    mapping = [(1, "T001"), (2, name)]
    monkeypatch.setattr(task_index_map, "scan_task_index", lambda *a, **kw: mapping)
    monkeypatch.setattr(sys, "argv", ["task_index_map.py"])
    with pytest.raises(SystemExit) as error:
        task_index_map.main()
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert repr(name) in captured.err


class TestScanTaskIndex:

    def test_manifest_directory_does_not_shift_ranges(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import list_tasks
        import run_integration_test
        import run_task_compare
        from ce_runner.run_task import discover_tasks

        root = tmp_path / "tasks"
        (root / "T001_bad" / "task.yaml").mkdir(parents=True)
        _make_tasks(root, ["T002_ok"])
        monkeypatch.setattr(run_integration_test, "CLAW_EVAL_DIR", tmp_path)
        monkeypatch.setattr(run_task_compare, "TASKS_DIR", root)

        assert scan_task_index(root) == [(1, "T002_ok")]
        assert discover_tasks(str(root), range_str="1-1") == [str(root / "T002_ok")]
        assert [t["task_id"] for t in list_tasks.scan_tasks(tasks_dir=root)] == [
            "T002_ok"
        ]
        assert run_integration_test._discover_tasks("T") == ["T002_ok"]
        assert run_task_compare.find_task_dir("T001_bad") is None
        assert run_task_compare.find_task_dir("t002_OK") == root / "T002_ok"

    def test_non_prefix_manifest_directory_does_not_shift_native_range(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import run_task_compare

        root = tmp_path / "tasks"
        (root / "C001_bad" / "task.yaml").mkdir(parents=True)
        _make_tasks(root, ["C002_ok", "T001_ok", "T002_ok"])
        monkeypatch.setattr(run_task_compare, "TASKS_DIR", root)

        assert run_task_compare._native_prefix_range("T", "1-2") == "2-3"
        assert run_task_compare._native_prefix_range("T", "2-2") == "3-3"

    def test_basic_indexing(self, tmp_path):
        _make_tasks(tmp_path, ["T002_b", "T001_a", "C01_c"])
        result = scan_task_index(tmp_path)
        # Sorted by name -> C01_c, T001_a, T002_b
        assert result == [(1, "C01_c"), (2, "T001_a"), (3, "T002_b")]

    def test_index_is_one_based(self, tmp_path):
        _make_tasks(tmp_path, ["A", "B", "C"])
        result = scan_task_index(tmp_path)
        assert result[0][0] == 1
        assert result[-1][0] == len(result)

    def test_dirs_without_yaml_ignored(self, tmp_path):
        _make_tasks(tmp_path, ["T001_ok"], with_yaml=True)
        _make_tasks(tmp_path, ["misc_no_yaml"], with_yaml=False)
        result = scan_task_index(tmp_path)
        assert result == [(1, "T001_ok")]

    def test_files_ignored(self, tmp_path):
        _make_tasks(tmp_path, ["T001_ok"])
        (tmp_path / "README.md").write_text("hello")
        result = scan_task_index(tmp_path)
        assert result == [(1, "T001_ok")]

    def test_prefix_filter_reindexes_filtered_list(self, tmp_path):
        _make_tasks(tmp_path, ["C01_a", "M01_b", "T01_c", "T02_d"])
        result = scan_task_index(tmp_path, prefix="T")
        # discover_tasks applies --prefix *before* --range slicing, so the index
        # is the 1-based position within the prefix-filtered list, not global.
        assert result == [(1, "T01_c"), (2, "T02_d")]

    def test_prefix_index_round_trips_with_range(self, tmp_path):
        """A printed index fed back into --range N-N selects the same task."""
        from ce_runner.run_task import discover_tasks

        _make_tasks(tmp_path, ["C01_a", "C02_b", "M01_c", "T001_d",
                               "T002_e", "T003_f", "T004_g", "T005_h"])
        mapping = scan_task_index(tmp_path, prefix="T")
        assert mapping == [(1, "T001_d"), (2, "T002_e"), (3, "T003_f"),
                           (4, "T004_g"), (5, "T005_h")]
        index, task_id = mapping[3]
        selected = discover_tasks(str(tmp_path), prefix="T", range_str=f"{index}-{index}")
        assert [Path(p).name for p in selected] == [task_id]

    def test_no_prefix_index_round_trips_with_range(self, tmp_path):
        """Without --prefix the index is unchanged and still round-trips."""
        from ce_runner.run_task import discover_tasks

        _make_tasks(tmp_path, ["C01_a", "M01_b", "T01_c", "T02_d"])
        mapping = scan_task_index(tmp_path)
        assert mapping == [(1, "C01_a"), (2, "M01_b"), (3, "T01_c"), (4, "T02_d")]
        for index, task_id in mapping:
            selected = discover_tasks(str(tmp_path), range_str=f"{index}-{index}")
            assert [Path(p).name for p in selected] == [task_id]

    @pytest.mark.parametrize("prefix", [None, "T"])
    @pytest.mark.parametrize("link_manifest", [False, True])
    def test_linked_tasks_keep_batch_positions(
        self, tmp_path: Path, prefix: str | None, link_manifest: bool
    ) -> None:
        from ce_runner.run_task import discover_tasks

        tasks = tmp_path / "tasks"
        tasks.mkdir()
        _make_tasks(tasks, ["C01", "T02", "T04"])
        # One shared task lives outside the tree, another under a nested folder.
        nested = tasks / "fixtures"
        nested.mkdir()
        for source, name in [(tmp_path, "T01"), (nested, "T03")]:
            _make_tasks(source, [name])
            target = source / name
            link = tasks / name
            if link_manifest:
                link.mkdir()
                target, link = target / "task.yaml", link / "task.yaml"
            try:
                link.symlink_to(target, target_is_directory=not link_manifest)
            except OSError as exc:
                pytest.skip(f"symlinks unavailable: {exc}")

        mapping = scan_task_index(tasks, prefix=prefix)
        expected = ["T02", "T03", "T04"]
        if prefix is None:
            expected.insert(0, "C01")
        assert mapping == list(enumerate(expected, start=1))
        for index, name in mapping:
            selected = discover_tasks(
                str(tasks), prefix=prefix, range_str=f"{index}-{index}"
            )
            assert selected == [str(tasks / name)]

    def test_prefix_no_match(self, tmp_path):
        _make_tasks(tmp_path, ["T001_a"])
        assert scan_task_index(tmp_path, prefix="Z") == []

    def test_empty_dir(self, tmp_path):
        assert scan_task_index(tmp_path) == []

    def test_missing_dir_exits(self, tmp_path):
        with pytest.raises(SystemExit):
            scan_task_index(tmp_path / "does_not_exist")

    @pytest.mark.parametrize("bad_dir", ["", "   ", "\t\n", "tasks\x00bad"])
    def test_cli_rejects_blank_or_nul_tasks_dir_without_scanning_cwd(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        bad_dir: str,
    ) -> None:
        import task_index_map

        _make_tasks(tmp_path, ["T001_cwd"])
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(
            sys, "argv", ["task_index_map.py", "--tasks-dir", bad_dir]
        )
        with pytest.raises(SystemExit) as error:
            task_index_map.main()
        assert error.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "--tasks-dir" in captured.err
        assert "Traceback" not in captured.err

    @pytest.mark.parametrize("bad_prefix", ["", "   ", "\t", "T\t", "T\x85"])
    def test_cli_rejects_invalid_prefix_before_printing_index(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        bad_prefix: str,
    ) -> None:
        import task_index_map

        _make_tasks(tmp_path, ["C01_a", "T001_b"])
        monkeypatch.setattr(
            sys,
            "argv",
            ["task_index_map.py", "--tasks-dir", str(tmp_path), "--prefix", bad_prefix],
        )
        with pytest.raises(SystemExit) as error:
            task_index_map.main()
        assert error.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "prefix" in captured.err

    def test_cli_expands_tilde_tasks_dir_and_preserves_spaces(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        import task_index_map

        home_tasks = tmp_path / "my tasks"
        home_tasks.mkdir()
        _make_tasks(home_tasks, ["C01_a", "T001_b"])
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.setattr(
            sys,
            "argv",
            ["task_index_map.py", "--tasks-dir", "~/my tasks", "--prefix", "T"],
        )
        task_index_map.main()
        assert capsys.readouterr().out.splitlines() == ["1\tT001_b"]

    def test_scan_task_index_validates_direct_args_and_expands_tilde(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home_tasks = tmp_path / "tasks"
        home_tasks.mkdir()
        _make_tasks(home_tasks, ["T001_a", "M001_b"])
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))

        assert scan_task_index("~/tasks", prefix="T") == [(1, "T001_a")]

        for bad_dir in ("", "   ", "bad\x00dir"):
            with pytest.raises(ValueError, match="--tasks-dir"):
                scan_task_index(bad_dir)
        for bad_prefix in ("", "   ", "T\x00", "T\t", "T\x85"):
            with pytest.raises(ValueError, match="--prefix"):
                scan_task_index(home_tasks, prefix=bad_prefix)

    def test_cli_unexpandable_home_fails_cleanly(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import task_index_map

        monkeypatch.delenv("HOME", raising=False)
        monkeypatch.setattr(os.path, "expanduser", lambda path: path)
        monkeypatch.setattr(sys, "argv", ["task_index_map.py", "--tasks-dir", "~/tasks"])
        with pytest.raises(SystemExit) as error:
            task_index_map.main()
        assert error.value.code == 2
        assert "cannot expand home directory" in capsys.readouterr().err

    @pytest.mark.parametrize("blank_home", ["", "   "])
    @pytest.mark.parametrize("tilde_path", ["~", "~/tasks"])
    def test_blank_home_rejects_tilde_tasks_dir_without_root_expansion(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        blank_home: str,
        tilde_path: str,
    ) -> None:
        import task_index_map

        _make_tasks(tmp_path, ["T001_root_guard"])
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HOME", blank_home)
        monkeypatch.setenv("USERPROFILE", blank_home)
        monkeypatch.delenv("HOMEDRIVE", raising=False)
        monkeypatch.delenv("HOMEPATH", raising=False)

        with pytest.raises(ValueError, match="cannot expand home directory"):
            scan_task_index(tilde_path)

        monkeypatch.setattr(
            sys, "argv", ["task_index_map.py", "--tasks-dir", tilde_path]
        )
        with pytest.raises(SystemExit) as error:
            task_index_map.main()
        assert error.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "cannot expand home directory" in captured.err

        # Also reject blank HOME when Windows profile vars are absent.
        monkeypatch.delenv("USERPROFILE", raising=False)
        with pytest.raises(ValueError, match="cannot expand home directory"):
            scan_task_index(tilde_path)

    @pytest.mark.parametrize("home_mode", ["valid", "", "   "])
    @pytest.mark.parametrize(
        ("rel_path", "expected_task"),
        [("./~/tasks", "T001_cwd_nested"), ("./~", "T002_cwd_tilde")],
    )
    def test_relative_dot_tilde_tasks_dir_stays_in_cwd(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        home_mode: str,
        rel_path: str,
        expected_task: str,
    ) -> None:
        import task_index_map

        home_dir = tmp_path / "home"
        home_nested = home_dir / "tasks"
        home_nested.mkdir(parents=True)
        _make_tasks(home_dir, ["T998_home_root"])
        _make_tasks(home_nested, ["T999_home_nested"])

        work_dir = tmp_path / "work"
        cwd_tilde = work_dir / "~"
        cwd_nested = cwd_tilde / "tasks"
        cwd_nested.mkdir(parents=True)
        _make_tasks(cwd_tilde, ["T002_cwd_tilde"])
        _make_tasks(cwd_nested, ["T001_cwd_nested"])

        home_value = str(home_dir) if home_mode == "valid" else home_mode
        monkeypatch.chdir(work_dir)
        monkeypatch.setenv("HOME", home_value)
        monkeypatch.setenv("USERPROFILE", home_value)
        monkeypatch.delenv("HOMEDRIVE", raising=False)
        monkeypatch.delenv("HOMEPATH", raising=False)

        assert scan_task_index(rel_path) == [(1, expected_task)]

        monkeypatch.setattr(
            sys, "argv", ["task_index_map.py", "--tasks-dir", rel_path]
        )
        task_index_map.main()
        assert capsys.readouterr().out.splitlines() == [f"1\t{expected_task}"]
