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

"""Regression tests for ClawEval standalone report helper validation."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import report_configuration  # noqa: E402
import report_evidence  # noqa: E402
import report_paths  # noqa: E402


def _run_under_c_locale(code: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0"}
    return subprocess.run(
        [sys.executable, "-c", code, str(SCRIPTS), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=False,
    )


def test_utf8_task_trace_and_config_load_under_c_locale(tmp_path: Path) -> None:
    tasks_dir = tmp_path / "tasks"
    task_dir = tasks_dir / "t1"
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text(
        "task_id: t1\ntask_name: \u4e2d\u6587\u4efb\u52a1\nprompt:\n  text: \u8bc1\u636e\u68c0\u67e5\n",
        encoding="utf-8",
    )
    trace = tmp_path / "trace.jsonl"
    trace.write_text(
        json.dumps(
            {
                "type": "grading_result",
                "task_id": "t1",
                "passed": True,
                "note": "\u901a\u8fc7",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    config = tmp_path / "config.yaml"
    config.write_text(
        "judge:\n  model_id: \u8bc4\u5ba1\u6a21\u578b\ndefaults:\n  trace_dir: \u8f68\u8ff9\n",
        encoding="utf-8",
    )
    script = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from pathlib import Path; "
        "import report_evidence, report_configuration; "
        "info = report_evidence.load_task_info('t1', sys.argv[2]); "
        "assert info['task_name'] == '\\u4e2d\\u6587\\u4efb\\u52a1'; "
        "grading, _ = report_evidence.load_grading_result(sys.argv[3]); "
        "assert grading['note'] == '\\u901a\\u8fc7'; "
        "cfg = report_configuration.resolve_report_configuration(sys.argv[4], repository_dir=Path(sys.argv[2])); "
        "assert cfg['judge_model_id'] == '\\u8bc4\\u5ba1\\u6a21\\u578b'; "
        "assert cfg['trace_dir'].endswith('\\u8f68\\u8ff9')"
    )
    proc = _run_under_c_locale(script, str(tasks_dir), str(trace), str(config))
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        "   ",
        " lead",
        "trail ",
        ".",
        "..",
        "../secret",
        "a/b",
        "a\\b",
        "bad\x00id",
        "/etc/passwd",
    ],
)
def test_load_task_info_rejects_invalid_or_escaping_task_ids(
    tmp_path: Path, bad_id: str
) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    secret_dir = tmp_path / "secret"
    secret_dir.mkdir()
    (secret_dir / "task.yaml").write_text("task_name: LEAKED\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid task_id"):
        report_evidence.load_task_info(bad_id, str(tasks_dir))


def test_load_task_info_rejects_symlinks_escaping_tasks_dir(tmp_path: Path) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_yaml = outside / "task.yaml"
    outside_yaml.write_text("task_name: LEAKED\n", encoding="utf-8")

    linked_dir = tasks_dir / "linked_dir"
    linked_dir.symlink_to(outside)
    with pytest.raises(ValueError, match="escapes tasks directory"):
        report_evidence.load_task_info("linked_dir", str(tasks_dir))

    task_dir = tasks_dir / "linked_file"
    task_dir.mkdir()
    (task_dir / "task.yaml").symlink_to(outside_yaml)
    with pytest.raises(ValueError, match="escapes task directory"):
        report_evidence.load_task_info("linked_file", str(tasks_dir))


@pytest.mark.parametrize("content", ["", "null\n", "- a\n- b\n", "42\n"])
def test_load_task_info_handles_non_mapping_yaml(
    tmp_path: Path, content: str
) -> None:
    task_dir = tmp_path / "t1"
    task_dir.mkdir()
    (task_dir / "task.yaml").write_text(content, encoding="utf-8")
    result = report_evidence.load_task_info("t1", str(tmp_path))
    assert result == {"task_id": "t1", "error": "task.yaml must contain a mapping"}


def test_load_task_info_preserves_yaml_error_and_dotted_task_id(
    tmp_path: Path,
) -> None:
    dotted = tmp_path / "invoice.jsonl"
    dotted.mkdir()
    (dotted / "task.yaml").write_text("task_name: Dotted\n", encoding="utf-8")
    assert report_evidence.load_task_info("invoice.jsonl", str(tmp_path))["task_name"] == "Dotted"

    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "task.yaml").write_text("task_name: [\n", encoding="utf-8")
    with pytest.raises(yaml.YAMLError):
        report_evidence.load_task_info("broken", str(tmp_path))


def test_project_task_handles_null_and_nonstring_fields() -> None:
    assert report_evidence.project_task(
        "t1",
        {"prompt": None, "reference_solution": None},
    )["prompt"] == ""
    assert report_evidence.project_task(
        "t1",
        {"prompt": {"text": None}, "reference_solution": 123},
    ) == {
        "task_id": "t1",
        "task_name": "",
        "category": "",
        "difficulty": "",
        "prompt": "",
        "scoring_components": [],
        "judge_rubric": "",
        "reference_solution": "",
        "primary_dimensions": [],
    }
    assert report_evidence.project_task("t1", {"prompt": "raw"})["prompt"] == ""


def test_load_grading_result_skips_non_object_jsonl_lines(tmp_path: Path) -> None:
    trace = tmp_path / "trace.jsonl"
    grading = {"type": "grading_result", "task_id": "t1", "passed": True}
    trace.write_text(
        "null\n42\n[]\n\"text\"\n" + json.dumps(grading) + "\n",
        encoding="utf-8",
    )
    assert report_evidence.load_grading_result(str(trace)) == (grading, None)

    malformed = tmp_path / "bad.jsonl"
    malformed.write_text("not JSON\n", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        report_evidence.load_grading_result(str(malformed))


def test_index_report_tasks_enforces_symlink_containment(tmp_path: Path) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_yaml = outside / "task.yaml"
    outside_yaml.write_text(
        "task_id: keep\ntask_name: LEAKED\n", encoding="utf-8"
    )

    good = tasks_dir / "good"
    good.mkdir()
    (good / "task.yaml").write_text(
        "task_id: keep\ntask_name: Valid\n", encoding="utf-8"
    )

    linked_dir = tasks_dir / "linked_dir"
    linked_dir.symlink_to(outside)

    linked_file_dir = tasks_dir / "linked_file"
    linked_file_dir.mkdir()
    (linked_file_dir / "task.yaml").symlink_to(outside_yaml)

    dangling_dir = tasks_dir / "dangling_file"
    dangling_dir.mkdir()
    (dangling_dir / "task.yaml").symlink_to(outside / "missing.yaml")

    outside_empty = tmp_path / "outside_empty"
    outside_empty.mkdir()
    outside_secret = tmp_path / "secret.txt"
    outside_secret.write_text("secret\n", encoding="utf-8")

    (tasks_dir / "dangling_dir").symlink_to(tmp_path / "missing_outside_dir")
    (tasks_dir / "linked_empty").symlink_to(outside_empty)
    (tasks_dir / "linked_to_file").symlink_to(outside_secret)
    (tasks_dir / "cyc_dir").symlink_to(tasks_dir / "cyc_dir")
    cyc_yaml = tasks_dir / "cyc_yaml"
    cyc_yaml.mkdir()
    (cyc_yaml / "task.yaml").symlink_to(cyc_yaml / "task.yaml")
    (tasks_dir / "README.md").write_text("ignored\n", encoding="utf-8")
    spaced = tasks_dir / "renamed "
    spaced.mkdir()
    (spaced / "task.yaml").write_text(
        "task_id: spaced_keep\ntask_name: Spaced\n", encoding="utf-8"
    )

    # Unselected escaping/cyclic siblings are ignored without opening external
    # files, while renamed directories with valid manifests still index.
    indexed = report_evidence.index_report_tasks(
        str(tasks_dir), {"keep", "spaced_keep"}
    )
    assert indexed == {
        "keep": report_evidence.project_task(
            "keep", {"task_id": "keep", "task_name": "Valid"}
        ),
        "spaced_keep": report_evidence.project_task(
            "spaced_keep", {"task_id": "spaced_keep", "task_name": "Spaced"}
        ),
    }

    for bad_dir in ("linked_dir", "dangling_dir", "linked_empty", "linked_to_file"):
        with pytest.raises(ValueError, match="escapes tasks directory"):
            report_evidence.index_report_tasks(str(tasks_dir), {bad_dir})

    with pytest.raises(ValueError, match="escapes task directory"):
        report_evidence.index_report_tasks(str(tasks_dir), {"linked_file"})

    with pytest.raises(ValueError, match="escapes task directory"):
        report_evidence.index_report_tasks(str(tasks_dir), {"dangling_file"})

    for cyc in ("cyc_dir", "cyc_yaml"):
        with pytest.raises((ValueError, OSError)):
            report_evidence.index_report_tasks(str(tasks_dir), {cyc})


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="mkfifo requires POSIX")
def test_report_task_loaders_skip_non_regular_manifests(tmp_path: Path) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()

    good = tasks_dir / "good"
    good.mkdir()
    (good / "task.yaml").write_text(
        "task_id: keep\ntask_name: Valid\n", encoding="utf-8"
    )

    dir_manifest = tasks_dir / "dir_manifest"
    dir_manifest.mkdir()
    (dir_manifest / "task.yaml").mkdir()

    fifo_manifest = tasks_dir / "fifo_manifest"
    fifo_manifest.mkdir()
    os.mkfifo(fifo_manifest / "task.yaml")

    indexed = report_evidence.index_report_tasks(
        str(tasks_dir), {"keep", "dir_manifest", "fifo_manifest"}
    )
    assert list(indexed) == ["keep"]
    assert indexed["keep"]["task_name"] == "Valid"

    for task_id in ("dir_manifest", "fifo_manifest"):
        assert report_evidence.load_task_info(task_id, str(tasks_dir)) == {
            "task_id": task_id,
            "error": "task.yaml not found",
        }


def test_index_report_tasks_handles_oserror_by_selection(tmp_path: Path) -> None:
    good = tmp_path / "good"
    good.mkdir()
    (good / "task.yaml").write_text("task_id: keep\ntask_name: Good\n", encoding="utf-8")
    other = tmp_path / "other"
    other.mkdir()
    other_yaml = other / "task.yaml"
    other_yaml.write_text("task_id: skip\n", encoding="utf-8")

    real_open = Path.open

    def fail_other(self: Path, *args: object, **kwargs: object):
        if self == other_yaml:
            raise PermissionError(13, "Permission denied", str(self))
        return real_open(self, *args, **kwargs)

    with patch.object(Path, "open", fail_other):
        indexed = report_evidence.index_report_tasks(str(tmp_path), {"keep"})
        assert indexed["keep"]["task_name"] == "Good"
        with pytest.raises(PermissionError):
            report_evidence.index_report_tasks(str(tmp_path), {"other"})


@pytest.mark.parametrize(
    "section",
    [
        "judge:\n  api_key: 12345\n",
        "judge:\n  base_url: ['https://example.invalid']\n",
        "judge:\n  model_id: true\n",
    ],
)
def test_resolve_report_configuration_rejects_nonstring_judge_fields(
    tmp_path: Path, section: str
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(section, encoding="utf-8")
    with pytest.raises(TypeError, match="string or null") as exc:
        report_configuration.resolve_report_configuration(
            str(config), repository_dir=tmp_path
        )
    assert str(config) in str(exc.value)


def test_resolve_report_configuration_ignores_whitespace_only_dirs(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        'defaults:\n  trace_dir: "   "\n  tasks_dir: ""\n',
        encoding="utf-8",
    )
    resolved = report_configuration.resolve_report_configuration(
        str(config),
        repository_dir=tmp_path,
        trace_dir="   ",
        tasks_dir="",
        output_dir="   ",
        include_output_dir=True,
    )
    assert resolved["trace_dir"] == str(tmp_path / "traces")
    assert resolved["tasks_dir"] == str(tmp_path / "tasks")
    assert resolved["output_dir"] == str(tmp_path / "reports")

    bad_config = tmp_path / "bad_config.yaml"
    bad_config.write_text('defaults:\n  tasks_dir: "\\t\\n"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="control characters"):
        report_configuration.resolve_report_configuration(
            str(bad_config), repository_dir=tmp_path
        )
    with pytest.raises(ValueError, match="control characters"):
        report_configuration.resolve_report_configuration(
            str(config), repository_dir=tmp_path, tasks_dir="\t"
        )
    with pytest.raises(ValueError, match="control characters"):
        report_configuration.resolve_report_configuration(
            str(config),
            repository_dir=tmp_path,
            output_dir=" \n ",
            include_output_dir=True,
        )


@pytest.mark.parametrize("primary", ["results", "directory"])
def test_find_latest_batch_dir_compares_nanoseconds(tmp_path: Path, primary: str) -> None:
    newer = tmp_path / "a-new"
    older = tmp_path / "z-old"
    newer.mkdir()
    older.mkdir()
    fresh_results = newer / "batch_results.json"
    old_results = older / "batch_results.json"
    fresh_results.write_text('[{"task_id":"newer"}]', encoding="utf-8")
    old_results.write_text('[{"task_id":"older"}]', encoding="utf-8")

    stamp = 1_790_000_000_000_000_000
    for path in (fresh_results, old_results, newer, older):
        os.utime(path, ns=(stamp, stamp))
    fresher, stale = (fresh_results, old_results) if primary == "results" else (newer, older)
    os.utime(fresher, ns=(stamp + 50, stamp + 50))
    if fresher.stat().st_mtime_ns == stale.stat().st_mtime_ns:
        pytest.skip("filesystem rounds submicrosecond timestamps")
    if primary == "results":
        # The directory tie-breaker only applies after comparing result files.
        os.utime(older, ns=(stamp + 1_000_000_000, stamp + 1_000_000_000))

    assert report_paths.find_latest_batch_dir(tmp_path) == newer


def test_find_latest_batch_dir_skips_unreadable_entries(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    root.mkdir()
    good = root / "good-batch"
    good.mkdir()
    (good / "batch_results.json").write_text("[]", encoding="utf-8")
    os.utime(good, (100, 100))
    bad = root / "bad-batch"
    bad.mkdir()
    (bad / "batch_results.json").write_text("[]", encoding="utf-8")

    real_is_file = Path.is_file

    def fail_bad(self: Path) -> bool:
        if self == bad / "batch_results.json":
            raise PermissionError(13, "Permission denied", str(self))
        return real_is_file(self)

    with patch.object(Path, "is_file", fail_bad):
        assert report_paths.find_latest_batch_dir(root) == good

    with patch.object(Path, "is_file", side_effect=PermissionError(13, "denied")):
        assert report_paths.find_latest_batch_dir(root) is None

    real_stat = Path.stat

    def fail_bad_stat(self: Path, *args: object, **kwargs: object):
        if self == bad:
            raise PermissionError(13, "Permission denied", str(self))
        return real_stat(self, *args, **kwargs)

    with patch.object(Path, "stat", fail_bad_stat):
        assert report_paths.find_latest_batch_dir(root) == good


@pytest.mark.parametrize("bad", [None, 42, True, ["x"], {"name": "x"}])
def test_project_task_normalizes_non_string_text_metadata(bad: object) -> None:
    projected = report_evidence.project_task(
        "t1",
        {
            "task_name": bad,
            "category": bad,
            "difficulty": bad,
            "judge_rubric": bad,
            "scoring_components": [{"name": "accuracy"}],
            "primary_dimensions": ["accuracy"],
        },
    )
    assert projected["task_name"] == ""
    assert projected["category"] == ""
    assert projected["difficulty"] == ""
    assert projected["judge_rubric"] == ""
    assert projected["scoring_components"] == [{"name": "accuracy"}]
    assert projected["primary_dimensions"] == ["accuracy"]


@pytest.mark.parametrize("bad", ["", "   ", "bad\x00path", "bad\x85path", "bad\x7fpath"])
def test_expand_report_path_rejects_blank_and_control_chars(bad: str) -> None:
    with pytest.raises(ValueError, match="empty|NUL|control"):
        report_paths.expand_report_path(bad, flag="--input")


def test_report_path_helpers_tilde_spaces_separators_and_ancestors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_var = "USERPROFILE" if os.name == "nt" else "HOME"
    monkeypatch.setenv(home_var, "   ")
    if os.name == "nt":
        monkeypatch.delenv("HOMEPATH", raising=False)
    with pytest.raises(ValueError, match="home directory"):
        report_paths.expand_report_path("~/batch.json", flag="--input")
    monkeypatch.chdir(tmp_path)
    assert report_paths.expand_report_path("./~/batch.json", flag="--input") == tmp_path / "~" / "batch.json"
    assert report_paths.expand_report_path("  spaced.json  ", flag="--input") == Path("  spaced.json  ")
    monkeypatch.setenv(home_var, str(tmp_path))
    assert report_paths.expand_report_path("~/batch.json", flag="--input") == tmp_path / "batch.json"

    regular = tmp_path / "file.json"
    regular.write_text("[]", encoding="utf-8")
    folder = tmp_path / "dir"
    folder.mkdir()
    with pytest.raises(IsADirectoryError):
        report_paths.validate_file_target(folder, flag="--output", raw=str(folder))
    with pytest.raises(NotADirectoryError):
        report_paths.validate_file_target(regular / "out.csv", flag="--output")
    with pytest.raises(NotADirectoryError):
        report_paths.validate_dir_target(regular, flag="--output-dir")
    with pytest.raises(NotADirectoryError):
        report_paths.validate_dir_target(regular / "sub", flag="--output-dir")

    monkeypatch.setattr(os, "sep", "/")
    monkeypatch.setattr(os, "altsep", None)
    report_paths.validate_file_target(regular, flag="--input", raw="file.json\\")
    with pytest.raises(IsADirectoryError):
        report_paths.validate_file_target(regular, flag="--input", raw="file.json/")
    monkeypatch.setattr(os, "sep", "\\")
    monkeypatch.setattr(os, "altsep", "/")
    with pytest.raises(IsADirectoryError):
        report_paths.validate_file_target(regular, flag="--input", raw="file.json\\")
