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

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "list_tasks.py"
SPEC = importlib.util.spec_from_file_location("task_inventory_formats", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


@pytest.fixture
def tasks(tmp_path: Path) -> Path:
    root = tmp_path / "custom-tasks"
    for name, task_id, difficulty in (
        ("directory-alpha", "T002", "hard"),
        ("directory-beta", "T001", "easy"),
        ("directory-gamma", "M001", "hard"),
    ):
        directory = root / name
        directory.mkdir(parents=True)
        (directory / "task.yaml").write_text(
            f"task_id: {task_id}\ntask_name: 邮件整理\ndifficulty: {difficulty}\n",
            encoding="utf-8",
        )
    return root


@pytest.mark.parametrize("options", [[], ["--format", "grouped"]])
def test_grouped_inventory_completes_with_ascii_stdout(
    tasks: Path, tmp_path: Path, options: list[str]
) -> None:
    (tasks / "directory-alpha" / "task.yaml").write_text(
        "task_id: T_演示😀\ndifficulty: hard\n", encoding="utf-8"
    )
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--tasks-dir",
            str(tasks),
            "--prefix",
            "T",
            *options,
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONIOENCODING": "ascii"},
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode("ascii", errors="replace")
    output = result.stdout.decode("utf-8")
    assert "T_演示😀" in output and "T001" in output
    assert "M001" not in output
    assert "Grand total: 2 tasks" in output


@pytest.mark.skipif(os.name != "posix", reason="requires a byte-valued directory name")
def test_grouped_fallback_id_escapes_undecodable_bytes(tmp_path: Path) -> None:
    directory = tmp_path / os.fsdecode(b"T_\xff")
    if "\udcff" not in directory.name:
        pytest.skip("filesystem encoding decodes the test byte")
    directory.mkdir()
    (directory / "task.yaml").write_text("difficulty: easy\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--tasks-dir", str(tmp_path)],
        env={**os.environ, "PYTHONIOENCODING": "ascii"},
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    output = result.stdout.decode("utf-8")
    assert r"T_\udcff" in output
    assert "Grand total: 1 tasks" in output


def test_default_grouped_output_stays_available(
    tasks: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(MODULE, "TASKS_DIR", tasks)
    monkeypatch.setattr(sys, "argv", ["list_tasks.py"])
    MODULE.main()
    output = capsys.readouterr().out
    assert "Prefix: T" in output and "Prefix: M" in output
    assert "[hard]" in output and "[easy]" in output
    assert "Grand total: 3 tasks" in output


@pytest.mark.parametrize("quoted_keys", [False, True])
def test_json_inventory_uses_custom_root_and_metadata(
    tasks: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    quoted_keys: bool,
) -> None:
    if quoted_keys:
        (tasks / "directory-alpha" / "task.yaml").write_text(
            '"task_id": T002\n\'difficulty\': hard\n"task_name": 邮件整理\n',
            encoding="utf-8",
        )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "list_tasks.py",
            "--tasks-dir",
            str(tasks),
            "--format",
            "json",
            "--prefix",
            "T",
            "--difficulty",
            "hard",
        ],
    )
    MODULE.main()
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 1
    assert rows[0]["task_id"] == "T002"
    assert rows[0]["directory_name"] == "directory-alpha"
    assert rows[0]["task_name"] == "邮件整理"
    assert rows[0]["difficulty"] == "hard"


def test_names_inventory_selects_exact_directory_names(
    tasks: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "list_tasks.py",
            "--tasks-dir",
            str(tasks),
            "--format",
            "names",
            "--prefix",
            "T",
        ],
    )
    MODULE.main()
    assert capsys.readouterr().out.splitlines() == ["directory-alpha", "directory-beta"]


@pytest.mark.parametrize("format_name", ["json", "names"])
def test_machine_inventory_rejects_unrepresentable_directory_name_before_output(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    format_name: str,
) -> None:
    rows = [{"directory_name": "T001"}, {"directory_name": "T002_\udcd6\udcd0"}]
    monkeypatch.setattr(MODULE, "scan_tasks", lambda **kwargs: rows)
    monkeypatch.setattr(sys, "argv", ["list_tasks.py", "--format", format_name])

    with pytest.raises(SystemExit) as error:
        MODULE.main()

    assert error.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "cannot represent directory" in captured.err
    assert "UTF-8" in captured.err


@pytest.mark.parametrize(
    ("field", "scalar", "expected"),
    [
        ("task_name", '"Foo\'"', "Foo'"),
        ("category", "'\"bar\"'", '"bar"'),
        ("task_name", "Plain title'", "Plain title'"),
        ("category", "'Single quoted'", "Single quoted"),
        ("task_name", "'Alice''s inbox'", "Alice's inbox"),
        ("task_name", '"Double quoted"', "Double quoted"),
        ("task_name", r'"A\q"', r"A\q"),
        ("task_name", r'"\ud800"', r"\ud800"),
        ("task_name", r'"Say \"yes\""', 'Say "yes"'),
        ("task_name", '"Foo # one\'" # comment', "Foo # one'"),
    ],
)
def test_json_inventory_preserves_literal_quotes(
    tmp_path: Path, field: str, scalar: str, expected: str
) -> None:
    task = tmp_path / "T001"
    task.mkdir()
    (task / "task.yaml").write_text(f"{field}: {scalar}\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--tasks-dir", str(tmp_path), "--format", "json"],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    (row,) = json.loads(result.stdout)
    assert row[field] == expected


@pytest.mark.parametrize("padding", ["", "  ", "    "])
def test_inventory_uses_the_root_mapping_indent(tmp_path: Path, padding: str) -> None:
    task = tmp_path / "directory-alpha"
    task.mkdir()
    fields = [
        "prompt:",
        "  task_id: ignored",
        "  difficulty: easy",
        '"task_id": T002',
        "difficulty: hard",
        "task_name: Review",
        "details:",
        "  task_name: nested",
        "  difficulty: easy",
    ]
    text = "# header\n---\n\n  # task\n" + "".join(padding + field + "\n" for field in fields)
    (task / "task.yaml").write_text(text, encoding="utf-8-sig")

    rows = MODULE.scan_tasks(prefix_filter="T", difficulty_filter="hard", tasks_dir=tmp_path)
    assert len(rows) == 1
    assert rows[0]["directory_name"] == task.name
    assert rows[0]["task_id"] == "T002"
    assert rows[0]["task_name"] == "Review"


@pytest.mark.parametrize("first_key", ["task_id", "difficulty"])
def test_bom_does_not_hide_first_inventory_field(
    tmp_path: Path, first_key: str
) -> None:
    task = tmp_path / "directory-alpha"
    task.mkdir()
    fields = ["task_id: T002", "difficulty: hard"]
    if first_key == "difficulty":
        fields.reverse()
    metadata = "\n".join([*fields, "task_name: 邮件整理", ""])
    (task / "task.yaml").write_text(metadata, encoding="utf-8-sig")

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--tasks-dir",
            str(tmp_path),
            "--prefix",
            "T",
            "--difficulty",
            "hard",
            "--format",
            "json",
        ],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    (row,) = json.loads(result.stdout)
    assert row["directory_name"] == "directory-alpha"
    assert row["task_id"] == "T002"
    assert row["difficulty"] == "hard"
    assert row["task_name"] == "邮件整理"


@pytest.mark.parametrize("format_name, expected", [("json", "[]\n"), ("names", "")])
def test_empty_machine_inventory_has_no_human_message(
    tasks: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    format_name: str,
    expected: str,
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "list_tasks.py",
            "--tasks-dir",
            str(tasks),
            "--format",
            format_name,
            "--prefix",
            "C",
        ],
    )
    MODULE.main()
    assert capsys.readouterr().out == expected


@pytest.mark.parametrize(
    "name",
    [
        " T002", "T002 ", "T001\nT002", "T001\rT002",
        "T001\u0080part", "T001\u0085part", "T001\u009fpart",
        "T001 part\t2", "T001\x7fpart", "T: review", r"T001\part",
    ],
)
def test_names_rejects_unusable_selectors_before_writing(
    name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [{"directory_name": "T000"}, {"directory_name": name}]
    monkeypatch.setattr(MODULE, "scan_tasks", lambda **kwargs: rows)
    monkeypatch.setattr(sys, "argv", ["list_tasks.py", "--format", "names"])
    with pytest.raises(SystemExit) as error:
        MODULE.main()
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "--tasks-file" in captured.err and repr(name) in captured.err

    monkeypatch.setattr(sys, "argv", ["list_tasks.py", "--format", "json"])
    MODULE.main()
    assert json.loads(capsys.readouterr().out) == rows


def test_first_selected_name_must_survive_batch_bom_decoding(tmp_path: Path) -> None:
    for name, difficulty in [("T001", "easy"), ("\ufeffT001", "hard")]:
        task = tmp_path / name
        task.mkdir()
        (task / "task.yaml").write_text(f"difficulty: {difficulty}\n", encoding="utf-8")

    command = [sys.executable, str(SCRIPT), "--tasks-dir", str(tmp_path), "--format"]
    selected = subprocess.run(
        [*command, "names", "--difficulty", "hard"], capture_output=True
    )
    assert selected.returncode == 2, selected.stdout.decode("utf-8-sig")
    assert selected.stdout == b""
    assert b"--tasks-file" in selected.stderr

    # Only the very start of a UTF-8-SIG stream consumes a BOM.
    both = subprocess.check_output([*command, "names"])
    assert both.decode("utf-8-sig").splitlines() == ["T001", "\ufeffT001"]
    metadata = subprocess.check_output([*command, "json", "--difficulty", "hard"])
    assert json.loads(metadata)[0]["directory_name"] == "\ufeffT001"


def test_names_keeps_internal_spaces_and_non_drive_colons(monkeypatch, capsys) -> None:
    rows = [{"directory_name": "T001 part 2"}, {"directory_name": "T002: review"}]
    monkeypatch.setattr(MODULE, "scan_tasks", lambda **kwargs: rows)
    monkeypatch.setattr(sys, "argv", ["list_tasks.py", "--format", "names"])
    MODULE.main()
    assert capsys.readouterr().out == "T001 part 2\nT002: review\n"


@pytest.mark.parametrize("format_name", ["json", "names"])
def test_direct_script_runs_from_another_directory(
    tasks: Path, tmp_path: Path, format_name: str
) -> None:
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--tasks-dir",
            str(tasks),
            "--format",
            format_name,
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    if format_name == "json":
        assert len(json.loads(result.stdout)) == 3
    else:
        assert result.stdout.splitlines() == [
            "directory-alpha",
            "directory-beta",
            "directory-gamma",
        ]


def test_custom_root_file_is_an_actionable_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "not-a-directory"
    path.write_text("file", encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["list_tasks.py", "--tasks-dir", str(path), "--format", "json"]
    )
    with pytest.raises(SystemExit) as error:
        MODULE.main()
    assert error.value.code == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert str(path) in output.err
    assert "tasks directory" in output.err


@pytest.mark.parametrize("format_name", ["json", "names"])
def test_machine_output_is_utf8_with_ascii_stdout(
    tasks: Path, tmp_path: Path, format_name: str
) -> None:
    directory = tasks / "目录😀"
    directory.mkdir()
    (directory / "task.yaml").write_text(
        "task_id: M999\ntask_name: 邮件😀\ndifficulty: hard\n", encoding="utf-8"
    )
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--tasks-dir",
            str(tasks),
            "--format",
            format_name,
            "--prefix",
            "M",
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONIOENCODING": "ascii"},
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode("ascii", errors="replace")
    output = result.stdout.decode("utf-8")
    if format_name == "json":
        assert any(row["task_name"] == "邮件😀" for row in json.loads(output))
    else:
        assert output.splitlines() == ["directory-gamma", "目录😀"]


def test_escaped_yaml_metadata_survives_difficulty_and_prefix_filters(
    tmp_path: Path,
) -> None:
    task = tmp_path / "directory"
    task.mkdir()
    (task / "task.yaml").write_text(
        r'task_id: "\u0054001"'
        "\n"
        r'difficulty: "h\u0061rd" # generated by an exporter'
        "\n"
        r'task_name: "Open \"A #1\" \u2603" # ignore this'
        "\n"
        r"category: 'a\nb'"
        "\n",
        encoding="utf-8",
    )

    rows = MODULE.scan_tasks(
        prefix_filter="T", difficulty_filter="hard", tasks_dir=tmp_path
    )
    assert len(rows) == 1
    assert rows[0]["task_id"] == "T001"
    assert rows[0]["difficulty"] == "hard"
    assert rows[0]["task_name"] == 'Open "A #1" ☃'
    assert rows[0]["category"] == r"a\nb"


@pytest.mark.parametrize("bad_dir", ["", "   ", "\t\n", "tasks\x00bad"])
def test_tasks_dir_rejects_blank_or_nul_without_scanning_cwd(
    tasks: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_dir: str,
) -> None:
    monkeypatch.chdir(tasks)
    monkeypatch.setattr(
        sys,
        "argv",
        ["list_tasks.py", "--tasks-dir", bad_dir, "--format", "names"],
    )
    with pytest.raises(SystemExit) as error:
        MODULE.main()
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "--tasks-dir" in captured.err
    assert "Traceback" not in captured.err


def test_tasks_dir_expands_tilde_and_preserves_spaces(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home_tasks = tmp_path / "my tasks"
    task = home_tasks / "T001_demo"
    task.mkdir(parents=True)
    (task / "task.yaml").write_text("task_id: T001\ndifficulty: easy\n", encoding="utf-8")

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(
        sys,
        "argv",
        ["list_tasks.py", "--tasks-dir", "~/my tasks", "--format", "names"],
    )
    MODULE.main()
    assert capsys.readouterr().out.splitlines() == ["T001_demo"]


def test_scan_tasks_direct_validates_string_and_expands_tilde(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_tasks = tmp_path / "tasks"
    task = home_tasks / "T009_home"
    task.mkdir(parents=True)
    (task / "task.yaml").write_text("task_id: T009\ndifficulty: hard\n", encoding="utf-8")

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    rows = MODULE.scan_tasks(tasks_dir="~/tasks")
    assert [row["directory_name"] for row in rows] == ["T009_home"]

    for bad_dir in ("", "   ", "bad\x00path"):
        with pytest.raises(ValueError, match="--tasks-dir"):
            MODULE.scan_tasks(tasks_dir=bad_dir)


def test_tasks_dir_unexpandable_home_fails_cleanly(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.setattr(os.path, "expanduser", lambda path: path)
    monkeypatch.setattr(sys, "argv", ["list_tasks.py", "--tasks-dir", "~/tasks"])
    with pytest.raises(SystemExit) as error:
        MODULE.main()
    assert error.value.code == 2
    assert "cannot expand home directory" in capsys.readouterr().err


@pytest.mark.parametrize("blank_home", ["", "   "])
@pytest.mark.parametrize("tilde_path", ["~", "~/tasks"])
def test_tasks_dir_blank_home_rejects_tilde_without_root_expansion(
    tasks: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    blank_home: str,
    tilde_path: str,
) -> None:
    monkeypatch.chdir(tasks)
    monkeypatch.setenv("HOME", blank_home)
    monkeypatch.setenv("USERPROFILE", blank_home)
    monkeypatch.delenv("HOMEDRIVE", raising=False)
    monkeypatch.delenv("HOMEPATH", raising=False)

    with pytest.raises(ValueError, match="cannot expand home directory"):
        MODULE.scan_tasks(tasks_dir=tilde_path)

    monkeypatch.setattr(
        sys, "argv", ["list_tasks.py", "--tasks-dir", tilde_path, "--format", "names"]
    )
    with pytest.raises(SystemExit) as error:
        MODULE.main()
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "cannot expand home directory" in captured.err

    # Also reject blank HOME when Windows profile vars are absent.
    monkeypatch.delenv("USERPROFILE", raising=False)
    with pytest.raises(ValueError, match="cannot expand home directory"):
        MODULE.scan_tasks(tasks_dir=tilde_path)


@pytest.mark.parametrize("home_mode", ["valid", "", "   "])
@pytest.mark.parametrize(
    ("rel_path", "expected_task"),
    [("./~/tasks", "T001_cwd_nested"), ("./~", "T002_cwd_tilde")],
)
def test_tasks_dir_relative_dot_tilde_stays_in_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    home_mode: str,
    rel_path: str,
    expected_task: str,
) -> None:
    home_dir = tmp_path / "home"
    for target, task_id in (
        (home_dir / "T998_home_root", "T998"),
        (home_dir / "tasks" / "T999_home_nested", "T999"),
    ):
        target.mkdir(parents=True)
        (target / "task.yaml").write_text(
            f"task_id: {task_id}\ndifficulty: easy\n", encoding="utf-8"
        )

    work_dir = tmp_path / "work"
    for target, task_id in (
        (work_dir / "~" / "T002_cwd_tilde", "T002"),
        (work_dir / "~" / "tasks" / "T001_cwd_nested", "T001"),
    ):
        target.mkdir(parents=True)
        (target / "task.yaml").write_text(
            f"task_id: {task_id}\ndifficulty: easy\n", encoding="utf-8"
        )

    home_value = str(home_dir) if home_mode == "valid" else home_mode
    monkeypatch.chdir(work_dir)
    monkeypatch.setenv("HOME", home_value)
    monkeypatch.setenv("USERPROFILE", home_value)
    monkeypatch.delenv("HOMEDRIVE", raising=False)
    monkeypatch.delenv("HOMEPATH", raising=False)

    rows = MODULE.scan_tasks(tasks_dir=rel_path)
    assert [row["directory_name"] for row in rows] == [expected_task]

    monkeypatch.setattr(
        sys, "argv", ["list_tasks.py", "--tasks-dir", rel_path, "--format", "names"]
    )
    MODULE.main()
    assert capsys.readouterr().out.splitlines() == [expected_task]
