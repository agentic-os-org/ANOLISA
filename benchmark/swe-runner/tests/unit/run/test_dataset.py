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

"""Tests for dataset loading and filtering."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import datasets
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from swe_runner.cli import app
from swe_runner.common.dataset_registry import DATASET_MAPPING, get_dataset_name, resolve_dataset_source
from swe_runner.common.models import DatasetConfig, EvaluationConfig, SWEInstance
from swe_runner.evaluation import PredictionInputError, run_evaluation
from swe_runner.run.dataset import (
    filter_instances,
    load_dataset,
)
from swe_runner.run.io.report import RunReport
from swe_runner.run.workspace.docker_refs import get_docker_image_name

MOCK_DATASET_ROWS = [
    {
        "instance_id": "django__django-11179",
        "repo": "django/django",
        "version": "3.0",
        "base_commit": "abc",
        "problem_statement": "Bug 1",
        "patch": "",
        "test_patch": "",
    },
    {
        "instance_id": "django__django-16379",
        "repo": "django/django",
        "version": "3.1",
        "base_commit": "def",
        "problem_statement": "Bug 2",
        "patch": "",
        "test_patch": "",
    },
    {
        "instance_id": "flask__flask-4992",
        "repo": "pallets/flask",
        "version": "2.0",
        "base_commit": "ghi",
        "problem_statement": "Bug 3",
        "patch": "",
        "test_patch": "",
    },
]


def _mock_instances() -> list[SWEInstance]:
    return [SWEInstance.from_dataset_row(row) for row in MOCK_DATASET_ROWS]


class TestDatasetMapping:
    def test_dataset_mapping_has_required_subsets(self):
        for key in ("lite", "verified", "full", "multilingual"):
            assert key in DATASET_MAPPING

    def test_dataset_mapping_casing_consistent(self):
        """All mapped names should use canonical lowercase 'b' in SWE-bench."""
        for value in DATASET_MAPPING.values():
            assert "SWE-bench" in value, f"Expected canonical 'SWE-bench' casing in {value!r}"


class TestGetDatasetName:
    def test_known_subsets(self):
        assert get_dataset_name("lite") == "SWE-bench/SWE-bench_Lite"
        assert get_dataset_name("verified") == "SWE-bench/SWE-bench_Verified"
        assert get_dataset_name("full") == "SWE-bench/SWE-bench"
        assert get_dataset_name("multilingual") == "SWE-bench/SWE-bench_Multilingual"

    def test_unknown_subset_raises(self):
        import pytest

        with pytest.raises(ValueError, match="Unknown subset"):
            get_dataset_name("nonexistent")


class TestLoadDataset:
    @pytest.mark.parametrize("alias", ["lite", "verified", "full", "multilingual"])
    def test_expanded_alias_shadow(self, alias: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        root = tmp_path / DATASET_MAPPING[alias]
        root.mkdir(parents=True)
        pq.write_table(pa.Table.from_pylist(MOCK_DATASET_ROWS[:1]), root / "test.parquet")

        with pytest.raises(ValueError, match="shadows"):
            load_dataset(DatasetConfig(subset=alias, split="test"))

        local = DatasetConfig(subset=f"./{DATASET_MAPPING[alias]}", split="test")
        assert load_dataset(local) == [_mock_instances()[0]]

    def test_run_cli_rejects_alias_shadow_before_logging(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / DATASET_MAPPING["lite"]).mkdir(parents=True)
        with (
            patch("swe_runner.cli_commands.setup_logging") as setup,
            patch("swe_runner.cli_commands.RunSession") as session,
        ):
            result = CliRunner().invoke(app, ["run", "--agent", "cosh", "--subset", "lite"])
        assert result.exit_code == 1
        assert "shadows" in result.output and "--subset" in result.output
        session.assert_not_called()
        setup.assert_not_called()

    @pytest.mark.parametrize(
        ("slice_range", "expected"),
        [("1:-1", [0, 1]), ("-2:", [1, 0]), ("7:9", [])],
    )
    def test_materialize_only_selected_rows(self, slice_range: str, expected: list[int]) -> None:
        # The split already has its own row mapping. Neither requested ID
        # order nor physical Arrow row order determines the task order.
        other = {**MOCK_DATASET_ROWS[0], "instance_id": "django__django-extra"}
        split = datasets.Dataset.from_list([*MOCK_DATASET_ROWS, other]).select([2, 1, 3, 0, 2, 1, 0])
        instances = _mock_instances()
        config = DatasetConfig(
            instance_ids=[instances[0].instance_id, instances[1].instance_id, instances[2].instance_id],
            filter_regex="django",
            slice_range=slice_range,
        )
        with (
            patch("swe_runner.run.dataset._load_split", return_value=split),
            patch.object(SWEInstance, "from_dataset_row", wraps=SWEInstance.from_dataset_row) as convert,
        ):
            assert load_dataset(config) == [instances[i] for i in expected]
        assert convert.call_count == len(expected)

    @pytest.mark.parametrize(("bounds", "expected"), [("1:2", [1]), ("3:", []), ("9:10", [])])
    def test_slice_alone_needs_no_id_scan(self, bounds: str, expected: list[int]) -> None:
        split = datasets.Dataset.from_list(MOCK_DATASET_ROWS)
        instances = _mock_instances()
        with (
            patch("swe_runner.run.dataset._load_split", return_value=split),
            patch.object(split, "select_columns", side_effect=AssertionError("unexpected column scan")),
            patch.object(SWEInstance, "from_dataset_row", wraps=SWEInstance.from_dataset_row) as convert,
        ):
            assert load_dataset(DatasetConfig(slice_range=bounds)) == [instances[i] for i in expected]
        assert convert.call_count == len(expected)

    def test_order_across_id_and_payload_batches(self) -> None:
        rows = [{**MOCK_DATASET_ROWS[0], "instance_id": f"task-{n}"} for n in range(1030)]
        split = datasets.Dataset.from_list(rows)
        with patch("swe_runner.run.dataset._load_split", return_value=split):
            result = load_dataset(DatasetConfig(filter_regex="[02468]$", slice_range="-131:"))
        assert [task.instance_id for task in result] == [row["instance_id"] for row in rows[::2][-131:]]

    def test_unselected_null_still_requires_validation(self) -> None:
        split = datasets.Dataset.from_list([MOCK_DATASET_ROWS[0], {**MOCK_DATASET_ROWS[1], "patch": None}])
        with (
            patch("swe_runner.run.dataset._load_split", return_value=split),
            pytest.raises(ValidationError, match="patch"),
        ):
            load_dataset(DatasetConfig(slice_range=":1"))

    def test_saved_split_uses_literal_name_and_filters(self, tmp_path: Path) -> None:
        root = tmp_path / "local"
        datasets.DatasetDict(
            {
                "dev": datasets.Dataset.from_list(MOCK_DATASET_ROWS[:2]),
                "test": datasets.Dataset.from_list(MOCK_DATASET_ROWS[2:]),
            }
        ).save_to_disk(str(root))
        config = DatasetConfig(subset=str(root), split="dev", instance_ids=[MOCK_DATASET_ROWS[1]["instance_id"]])
        assert load_dataset(config) == [_mock_instances()[1]]

    def test_named_parquet_wins_over_saved_split(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("datasets.config.HF_DATASETS_CACHE", tmp_path / "cache")
        root = tmp_path / "cases[1]"
        old = dict(MOCK_DATASET_ROWS[0], base_commit="old")
        datasets.Dataset.from_list([old]).save_to_disk(str(root / "test"))
        pq.write_table(pa.Table.from_pylist(MOCK_DATASET_ROWS[:1]), root / "test.parquet")
        sibling = tmp_path / "cases1"
        sibling.mkdir()
        pq.write_table(pa.Table.from_pylist([old]), sibling / "test.parquet")

        assert load_dataset(DatasetConfig(subset=str(root), split="test")) == [_mock_instances()[0]]

    @pytest.mark.parametrize("suffix", [".json", ".jsonl"])
    @pytest.mark.parametrize(
        ("duplicate", "key"),
        [
            (r'"base_\u0063ommit":"other"', "base_commit"),
            ('"instance_id":"other"', "instance_id"),
            ('"metadata":{"test":1,"test":2}', "test"),
        ],
    )
    def test_repeated_keys_stop_generation_before_selection(
        self, tmp_path: Path, suffix: str, duplicate: str, key: str
    ) -> None:
        path = tmp_path / f"cases[1]{suffix}"
        rows = [json.dumps(row) for row in MOCK_DATASET_ROWS]
        rows[-1] = rows[-1][:-1] + ", " + duplicate + "}"
        path.write_text("[" + ",".join(rows) + "]" if suffix == ".json" else "\n".join(rows), encoding="utf-8")
        config = DatasetConfig(subset=str(path), instance_ids=[MOCK_DATASET_ROWS[0]["instance_id"]])
        with pytest.raises(ValueError, match=f"Duplicate JSON key '{key}'") as exc:
            load_dataset(config)
        assert path.name in str(exc.value)

    @pytest.mark.parametrize("name", ["cases.json", "cases[1].jsonl", "cases.parquet"])
    def test_load_local_file(self, name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("datasets.config.HF_DATASETS_CACHE", tmp_path / "cache")
        path = tmp_path / name
        if path.suffix == ".parquet":
            pq.write_table(pa.Table.from_pylist(MOCK_DATASET_ROWS), path)
        elif path.suffix == ".jsonl":
            path.write_text("".join(json.dumps(row) + "\n" for row in MOCK_DATASET_ROWS), encoding="utf-8")
            # A glob expansion would silently select a different shard.
            (tmp_path / "cases1.jsonl").write_text(json.dumps(MOCK_DATASET_ROWS[0]) + "\n", encoding="utf-8")
        else:
            path.write_text(json.dumps(MOCK_DATASET_ROWS), encoding="utf-8")

        config = DatasetConfig(subset=str(path), split="test", instance_ids=["flask__flask-4992"])
        assert load_dataset(config) == [_mock_instances()[2]]

    @pytest.mark.parametrize("suffix", [".json", ".jsonl"])
    def test_load_replaced_json_with_preserved_mtime(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
    ) -> None:
        monkeypatch.setattr("datasets.config.HF_DATASETS_CACHE", tmp_path / "cache")
        path = tmp_path / f"cases{suffix}"
        config = DatasetConfig(subset=str(path), instance_ids=[MOCK_DATASET_ROWS[1]["instance_id"]])
        for revision in ("old", "new"):
            row = dict(MOCK_DATASET_ROWS[1], base_commit=revision)
            rows = [MOCK_DATASET_ROWS[0], row]
            text = json.dumps(rows) if suffix == ".json" else "\n".join(map(json.dumps, rows))
            path.write_text(text, encoding="utf-8")
            os.utime(path, (1_700_000_000, 1_700_000_000))
            assert load_dataset(config) == [SWEInstance.from_dataset_row(row)]

    @patch("swe_runner.run.dataset.hf_datasets.load_dataset")
    def test_load_dataset_directory_with_file_suffix(self, mock_load, tmp_path: Path) -> None:
        directory = tmp_path / "cases.json"
        directory.mkdir()
        mock_load.return_value = MOCK_DATASET_ROWS

        load_dataset(DatasetConfig(subset=str(directory), split="validation"))

        mock_load.assert_called_once_with(str(directory), split="validation")

    @pytest.mark.parametrize("name", ["missing.json", "missing.jsonl", "missing.parquet"])
    def test_load_dataset_rejects_missing_local_file(self, name: str, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="Local dataset path not found") as exc:
            load_dataset(DatasetConfig(subset=str(tmp_path / name), split="test"))
        assert name in str(exc.value)

    @patch("swe_runner.run.dataset.hf_datasets.load_dataset")
    def test_load_dataset_uses_correct_path(self, mock_load):
        mock_load.return_value = MOCK_DATASET_ROWS
        config = DatasetConfig(subset="lite", split="dev")
        load_dataset(config)
        mock_load.assert_called_once_with("SWE-bench/SWE-bench_Lite", split="dev")

    @patch("swe_runner.run.dataset.hf_datasets.load_dataset")
    def test_load_dataset_uses_multilingual_path(self, mock_load):
        mock_load.return_value = MOCK_DATASET_ROWS
        config = DatasetConfig(subset="multilingual", split="test")
        load_dataset(config)
        mock_load.assert_called_once_with("SWE-bench/SWE-bench_Multilingual", split="test")

    @patch("swe_runner.run.dataset.hf_datasets.load_dataset")
    def test_load_dataset_custom_path(self, mock_load):
        mock_load.return_value = MOCK_DATASET_ROWS
        config = DatasetConfig(subset="org/custom-dataset", split="test")
        load_dataset(config)
        mock_load.assert_called_once_with("org/custom-dataset", split="test")


class TestFilterInstances:
    def test_filter_by_instance_ids(self):
        instances = _mock_instances()
        config = DatasetConfig(instance_ids=["django__django-11179", "flask__flask-4992"])
        result = filter_instances(instances, config)
        assert len(result) == 2
        ids = {i.instance_id for i in result}
        assert ids == {"django__django-11179", "flask__flask-4992"}

    def test_filter_by_regex(self):
        instances = _mock_instances()
        config = DatasetConfig(filter_regex=r"django__django-\d+")
        result = filter_instances(instances, config)
        assert len(result) == 2
        assert all("django__django" in i.instance_id for i in result)

    def test_filter_by_slice(self):
        instances = _mock_instances()
        config = DatasetConfig(slice_range="0:2")
        result = filter_instances(instances, config)
        assert len(result) == 2
        assert result[0].instance_id == "django__django-11179"
        assert result[1].instance_id == "django__django-16379"

    def test_filter_combined(self):
        instances = _mock_instances()
        config = DatasetConfig(
            filter_regex=r"django",
            slice_range="0:1",
        )
        result = filter_instances(instances, config)
        assert len(result) == 1
        assert result[0].instance_id == "django__django-11179"


class TestGetDockerImageName:
    def test_get_docker_image_name_default(self):
        instance = SWEInstance.from_dataset_row(MOCK_DATASET_ROWS[0])
        name = get_docker_image_name(instance)
        assert name == "swebench/sweb.eval.x86_64.django_1776_django-11179:latest"

    def test_get_docker_image_name_with_explicit_image_name(self):
        row = MOCK_DATASET_ROWS[0].copy()
        row["image_name"] = "custom.registry.com/my-image:tag"
        instance = SWEInstance.from_dataset_row(row)
        name = get_docker_image_name(instance)
        assert name == "custom.registry.com/my-image:tag"

    def test_get_docker_image_name_with_explicit_docker_image(self):
        row = MOCK_DATASET_ROWS[0].copy()
        row["docker_image"] = "another.registry.com/docker-img:1.0"
        instance = SWEInstance.from_dataset_row(row)
        name = get_docker_image_name(instance)
        assert name == "another.registry.com/docker-img:1.0"

    def test_get_docker_image_name_image_name_priority(self):
        row = MOCK_DATASET_ROWS[0].copy()
        row["image_name"] = "image-name-priority:latest"
        row["docker_image"] = "docker-image-secondary:latest"
        instance = SWEInstance.from_dataset_row(row)
        name = get_docker_image_name(instance)
        assert name == "image-name-priority:latest"


@pytest.fixture
def isolated_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(tmp_path)
    return home


class TestDatasetSourceValidationAndExpansion:
    @pytest.mark.parametrize("bad_value", ["", "   ", "lite\x00extra"])
    @pytest.mark.parametrize("field", ["subset", "split"])
    def test_dataset_and_evaluation_configs_reject_blank_or_nul(self, field: str, bad_value: str) -> None:
        with pytest.raises(ValidationError):
            DatasetConfig(**{field: bad_value})
        with pytest.raises(ValidationError):
            EvaluationConfig(**{field: bad_value})

    @pytest.mark.parametrize("bad_subset", ["", "   ", "bad\x00subset"])
    def test_resolve_dataset_source_rejects_blank_or_nul(self, bad_subset: str) -> None:
        with pytest.raises(ValueError, match="non-empty string without NUL bytes"):
            resolve_dataset_source(bad_subset)

    def test_resolve_dataset_source_expands_home_and_keeps_hub_ids_literal(self, isolated_home: Path) -> None:
        home_file = isolated_home / "datasets" / "tasks.json"
        home_dir = isolated_home / "datasets" / "custom_dir"
        assert resolve_dataset_source("lite") == "SWE-bench/SWE-bench_Lite"
        assert resolve_dataset_source("org/custom-dataset", anchor_local=True) == "org/custom-dataset"
        assert resolve_dataset_source("org/my~dataset", anchor_local=True) == "org/my~dataset"
        assert resolve_dataset_source("literal~name", anchor_local=True) == "literal~name"
        assert resolve_dataset_source("~/datasets/tasks.json") == str(home_file)
        assert resolve_dataset_source("~/datasets/tasks.json", anchor_local=True) == str(home_file.resolve())
        assert resolve_dataset_source("~/datasets/custom_dir") == str(home_dir)
        assert resolve_dataset_source("~/datasets/custom_dir", anchor_local=True) == str(home_dir.resolve())

    @patch("swe_runner.run.dataset.hf_datasets.load_dataset")
    def test_load_dataset_expands_home_subset_and_guards_constructed_blanks(
        self, mock_load, isolated_home: Path
    ) -> None:
        mock_load.return_value = MOCK_DATASET_ROWS
        expected = str(isolated_home / "datasets" / "custom_dir")
        config = DatasetConfig(subset="~/datasets/custom_dir", split="test")
        assert config.subset == expected
        load_dataset(config)
        mock_load.assert_called_once_with(expected, split="test")

        mock_load.reset_mock()
        load_dataset(DatasetConfig.model_construct(subset="~/datasets/custom_dir", split="test"))
        mock_load.assert_called_once_with(expected, split="test")

        with pytest.raises(ValueError, match="Dataset split"):
            load_dataset(DatasetConfig.model_construct(subset="lite", split="   "))

    @pytest.mark.parametrize(
        ("extra_args", "expected_flag"),
        [(["--subset", ""], "--subset"), (["--subset", "   "], "--subset"), (["--split", ""], "--split"), (["--split", "   "], "--split")],
    )
    def test_run_cli_rejects_blank_subset_or_split_before_logging_and_session(
        self, tmp_path: Path, extra_args: list[str], expected_flag: str
    ) -> None:
        fresh_output, existing_output = tmp_path / "fresh", tmp_path / "existing"
        run_log = existing_output / "run" / "swe-runner.run.log"
        run_log.parent.mkdir(parents=True)
        run_log.write_text("previous log line\n", encoding="utf-8")

        for target in (fresh_output, existing_output):
            with (
                patch("swe_runner.cli_commands.setup_logging") as mock_logging,
                patch("swe_runner.cli_commands.RunSession") as mock_session,
            ):
                result = CliRunner().invoke(app, ["run", "--agent", "cosh", "--output", str(target), *extra_args])
            mock_logging.assert_not_called()
            mock_session.assert_not_called()
            assert result.exit_code == 1 and f"Invalid {expected_flag}" in result.output

        assert not fresh_output.exists()
        assert run_log.read_text(encoding="utf-8") == "previous log line\n"

    def test_run_cli_expands_home_prefixed_subset(self, isolated_home: Path) -> None:
        report = RunReport(succeeded=0, failed=0, total=0, instance_ids=[])
        (isolated_home / "datasets" / "local_swe").mkdir(parents=True)
        with (
            patch("swe_runner.cli_commands.setup_logging"),
            patch("swe_runner.run.session.RunSession.execute", autospec=True, return_value=report) as execute,
        ):
            result = CliRunner().invoke(app, ["run", "--agent", "cosh", "--subset", "~/datasets/local_swe"])
        assert result.exit_code == 0, result.output
        assert execute.call_args.args[0]._settings.dataset.subset == str(isolated_home / "datasets" / "local_swe")

    @pytest.fixture
    def predictions(self, tmp_path: Path) -> Path:
        preds = tmp_path / "preds.json"
        preds.write_text(
            json.dumps([{"instance_id": "case-1", "model_name_or_path": "cosh", "model_patch": "diff\n"}]),
            encoding="utf-8",
        )
        return preds

    @pytest.mark.parametrize(
        ("rel_subset", "contents"),
        [
            ("~/datasets/tasks.json", '[{"instance_id": "case-1"}]\n'),
            ("~/datasets/tasks.jsonl", '{"instance_id": "case-1"}\n'),
            ("~/datasets/custom_dir", None),
        ],
    )
    def test_evaluate_expands_and_anchors_home_prefixed_subset(
        self, isolated_home: Path, tmp_path: Path, predictions: Path, rel_subset: str, contents: str | None
    ) -> None:
        target = isolated_home / rel_subset.removeprefix("~/")
        if contents is None:
            target.mkdir(parents=True, exist_ok=True)
            pq.write_table(pa.Table.from_pylist([{"instance_id": "case-1"}]), target / "test.parquet")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(contents, encoding="utf-8")

        with patch("swebench.run_evaluation") as backend:
            run_evaluation(predictions, tmp_path / "eval_out", subset=rel_subset, run_id="tilde-run")
        backend.assert_called_once()
        assert backend.call_args.kwargs["dataset_name"] == str(target.resolve())
        assert not (tmp_path / "~").exists()

    @pytest.mark.parametrize("suffix", [".json", ".jsonl", ".parquet"])
    def test_evaluate_linked_dataset_format(self, tmp_path: Path, predictions: Path, suffix: str) -> None:
        from swebench.harness.utils import load_swebench_dataset

        target = tmp_path / "blob"
        row = {"instance_id": "case-1", "test_patch": "old"}
        if suffix == ".parquet":
            pq.write_table(pa.Table.from_pylist([row]), target)
        else:
            target.write_text(json.dumps([row] if suffix == ".json" else row), encoding="utf-8")
        link = tmp_path / f"tasks{suffix}"
        try:
            link.symlink_to(target)
        except OSError:
            pytest.skip("file symlinks unavailable")

        output = tmp_path / "eval_out"
        with patch("swebench.run_evaluation") as backend:
            run_evaluation(predictions, output, subset=str(link), run_id="linked")
            selected = backend.call_args.kwargs["dataset_name"]
            assert load_swebench_dataset(selected, instance_ids=["case-1"]) == [row]
            assert (output / "logs/run_evaluation/linked/local-dataset.sha256").is_file()
            if suffix == ".json":
                target.write_text(json.dumps([{**row, "test_patch": "new"}]), encoding="utf-8")
                with pytest.raises(PredictionInputError, match="changed"):
                    run_evaluation(predictions, output, subset=str(link), run_id="linked")
                backend.assert_called_once()

    def test_evaluate_rejects_single_object_in_home_prefixed_json(
        self, isolated_home: Path, tmp_path: Path, predictions: Path
    ) -> None:
        target = isolated_home / "datasets" / "tasks.json"
        target.parent.mkdir()
        target.write_text('{"instance_id": "case-1"}\n', encoding="utf-8")

        with (
            patch("swebench.run_evaluation") as backend,
            pytest.raises(PredictionInputError, match="Cannot read instance IDs"),
        ):
            run_evaluation(predictions, tmp_path / "eval_out", subset="~/datasets/tasks.json", run_id="tilde-run")
        backend.assert_not_called()
        assert not (tmp_path / "~").exists()


@pytest.mark.parametrize(
    ("slice_range", "expected"),
    [
        ("0:-1", ["repo__pkg-0", "repo__pkg-1", "repo__pkg-2", "repo__pkg-3"]),
        ("1:-1", ["repo__pkg-1", "repo__pkg-2", "repo__pkg-3"]),
        (":-1", ["repo__pkg-0", "repo__pkg-1", "repo__pkg-2", "repo__pkg-3"]),
        ("1:", ["repo__pkg-1", "repo__pkg-2", "repo__pkg-3", "repo__pkg-4"]),
        ("0:-2", ["repo__pkg-0", "repo__pkg-1", "repo__pkg-2"]),
    ],
)
def test_filter_instances_distinguishes_explicit_neg_one_from_open_ended_slice(
    slice_range: str, expected: list[str]
) -> None:
    from swe_runner.common.models import DatasetConfig, SWEInstance
    from swe_runner.run.dataset import filter_instances

    instances = [
        SWEInstance(
            instance_id=f"repo__pkg-{i}",
            repo="repo/pkg",
            version="1.0",
            base_commit="abc",
            problem_statement="p",
            patch="",
            test_patch="",
        )
        for i in range(5)
    ]
    filtered = filter_instances(instances, DatasetConfig(slice_range=slice_range))
    assert [inst.instance_id for inst in filtered] == expected
