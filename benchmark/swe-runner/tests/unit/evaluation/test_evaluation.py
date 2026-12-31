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

import json
import os
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock

import pytest
from pytest_mock import MockerFixture
from swebench.harness.utils import load_swebench_dataset
from typer.testing import CliRunner

from swe_runner.cli import app
from swe_runner.common.dataset_registry import get_dataset_name as _get_dataset_name
from swe_runner.evaluation import (
    EvalInstanceResult,
    EvalReport,
    PredictionInputError,
    _load_normalized_predictions,
    generate_report_text,
    run_evaluation,
    save_report_json,
)

_PRED_I1 = {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "diff --git"}
_PRED_I2 = {"instance_id": "i2", "model_name_or_path": "cosh", "model_patch": "diff --git b"}


@pytest.mark.parametrize(
    ("caller_has_data", "with_shadow"),
    [(True, False), (True, True), (False, True)],
    ids=["separate-output", "same-relative-name", "missing-caller-file"],
)
def test_evaluate_loads_the_callers_local_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caller_has_data: bool, with_shadow: bool
) -> None:
    """Run the real harness dataset loader while stopping before image building."""
    monkeypatch.chdir(tmp_path)
    dataset = Path("fixtures/cases.jsonl")
    dataset.parent.mkdir()
    case = {"instance_id": "i1", "base_commit": "caller-revision"}
    if caller_has_data:
        dataset.write_text(json.dumps(case) + "\n", encoding="utf-8")
    Path("preds.json").write_text(json.dumps({"i1": _PRED_I1}), encoding="utf-8")
    evaluation_dir = tmp_path / "reports/evaluate"
    if with_shadow:
        shadow = evaluation_dir / dataset
        shadow.parent.mkdir(parents=True)
        shadow.write_text(json.dumps({**case, "base_commit": "unrelated-revision"}) + "\n", encoding="utf-8")

    loaded = []

    def read_dataset(*, dataset_name: str, split: str, instance_ids: list[str], **kwargs: object) -> None:
        assert Path.cwd() == evaluation_dir
        loaded.extend(load_swebench_dataset(dataset_name, split, instance_ids))

    monkeypatch.setattr("swebench.run_evaluation", read_dataset)
    result = CliRunner().invoke(
        app, ["evaluate", "--subset", str(dataset), "--predictions", "preds.json", "--output", "reports"]
    )

    if caller_has_data:
        assert result.exit_code == 0, result.exception
        assert loaded == [case]
    else:
        assert result.exit_code == 1
        assert "Local dataset path not found" in result.output
        assert not (evaluation_dir / "swe-runner.evaluate.log").exists()
        assert not (evaluation_dir / "predictions.normalized.json").exists()
        assert loaded == []
    assert Path.cwd() == tmp_path


def test_load_normalized_predictions_valid(tmp_path: Path) -> None:
    preds_file = tmp_path / "preds.json"
    preds_file.write_text(json.dumps({"i1": _PRED_I1, "i2": _PRED_I2}))
    result = _load_normalized_predictions(preds_file)
    assert result == {"i1": _PRED_I1, "i2": _PRED_I2}


def test_load_normalized_predictions_empty_patch_skipped(tmp_path: Path) -> None:
    preds_file = tmp_path / "preds.json"
    preds_file.write_text(
        json.dumps(
            {
                "i1": _PRED_I1,
                "i2": {"instance_id": "i2", "model_name_or_path": "cosh", "model_patch": ""},
            }
        )
    )
    result = _load_normalized_predictions(preds_file)
    assert result == {"i1": _PRED_I1}


def test_load_normalized_predictions_list_format(tmp_path: Path) -> None:
    """swebench 上游明确接受 list[record] 形态的 predictions 文件
    （get_predictions_from_file 同时支持 list 与 dict）——此前对 list 直接
    data.items() 裸崩 AttributeError。
    """
    preds_file = tmp_path / "preds.json"
    preds_file.write_text(
        json.dumps(
            [
                _PRED_I1,
                {"instance_id": "i2", "model_name_or_path": "cosh", "model_patch": ""},
            ]
        )
    )
    result = _load_normalized_predictions(preds_file)
    assert result == {"i1": _PRED_I1}


def test_load_normalized_predictions_skips_null_prediction(tmp_path: Path) -> None:
    """dict 形态里值为 null 的条目按既有空补丁语义跳过，不裸崩。"""
    preds_file = tmp_path / "preds.json"
    preds_file.write_text(json.dumps({"i1": None, "i2": _PRED_I2}))
    result = _load_normalized_predictions(preds_file)
    assert result == {"i2": _PRED_I2}


def test_load_normalized_predictions_diagnoses_malformed_list_entries(tmp_path: Path) -> None:
    """list 形态里的非 dict / 缺 instance_id 条目被逐一诊断后跳过。"""
    preds_file = tmp_path / "preds.json"
    preds_file.write_text(json.dumps([_PRED_I1, None, 42, {"model_patch": "diff"}, {"instance_id": ["bad"]}]))
    result = _load_normalized_predictions(preds_file)
    assert result == {"i1": _PRED_I1}


@pytest.mark.parametrize("suffix", [".json", ".jsonl"])
def test_invalid_prediction_fields_do_not_break_valid_rows(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / ("preds" + suffix)
    rows = [
        _PRED_I1,
        *[dict(_PRED_I2, instance_id=value) for value in (["i2"], {"id": "i2"}, 2, "", "   ")],
        dict(_PRED_I2, instance_id="i3", model_patch="  \n"),
    ]
    path.write_text(json.dumps(rows) if suffix == ".json" else "\n".join(map(json.dumps, rows)))
    assert _load_normalized_predictions(path) == {"i1": _PRED_I1}


def test_invalid_keyed_predictions_are_skipped(tmp_path: Path) -> None:
    path = tmp_path / "preds.json"
    path.write_text(json.dumps({"i1": _PRED_I1, "": _PRED_I2, " ": _PRED_I2}))
    assert _load_normalized_predictions(path) == {"i1": _PRED_I1}


def test_load_normalized_predictions_rejects_wrong_top_level_type(tmp_path: Path) -> None:
    """既非 dict 也非 list 的顶层形态显式报错，而不是假装跳过成功。"""
    preds_file = tmp_path / "preds.json"
    preds_file.write_text(json.dumps("not a mapping"))
    with pytest.raises(ValueError, match="Predictions must be"):
        _load_normalized_predictions(preds_file)


def test_load_normalized_predictions_jsonl_format(tmp_path: Path) -> None:
    """swebench 的 parser 同样接受 .jsonl（每行一条记录）——标题声称的
    全部形态里这是唯一还缺的。
    """
    preds_file = tmp_path / "preds.jsonl"
    preds_file.write_text(
        json.dumps(_PRED_I1)
        + "\n"
        + json.dumps({"instance_id": "i2", "model_name_or_path": "cosh", "model_patch": ""})
        + "\n"
    )
    result = _load_normalized_predictions(preds_file)
    assert result == {"i1": _PRED_I1}


def test_load_normalized_predictions_missing_file(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        _load_normalized_predictions(tmp_path / "nonexistent.json")


def test_load_normalized_predictions_empty_file(tmp_path: Path) -> None:
    preds_file = tmp_path / "preds.json"
    preds_file.write_text("{}")
    result = _load_normalized_predictions(preds_file)
    assert result == {}


def test_get_dataset_name() -> None:
    assert _get_dataset_name("lite") == "SWE-bench/SWE-bench_Lite"
    assert _get_dataset_name("verified") == "SWE-bench/SWE-bench_Verified"
    assert _get_dataset_name("full") == "SWE-bench/SWE-bench"
    assert _get_dataset_name("multilingual") == "SWE-bench/SWE-bench_Multilingual"


def test_get_dataset_name_unknown() -> None:
    import pytest

    with pytest.raises(ValueError, match="Unknown subset"):
        _get_dataset_name("bogus")


def test_save_report_json(tmp_path: Path) -> None:
    report = EvalReport(
        total_instances=1,
        resolved_full=1,
        resolved_partial=0,
        resolved_no=0,
        patch_failed=0,
        error_count=0,
        resolution_rate=1.0,
        instance_results=[
            EvalInstanceResult(
                instance_id="x",
                resolved=True,
                resolution_status="RESOLVED_FULL",
                patch_applied=True,
            )
        ],
        run_id="test-run",
        dataset_name="SWE-bench/SWE-bench_Lite",
        evaluated_at="2025-01-01T00:00:00+00:00",
    )
    path = save_report_json(report, tmp_path)
    assert path.exists()
    data = json.loads(path.read_text())
    assert data["total_instances"] == 1
    assert data["resolved_full"] == 1
    assert len(data["instance_results"]) == 1
    assert data["instance_results"][0]["instance_id"] == "x"


def test_generate_report_text() -> None:
    report = EvalReport(
        total_instances=2,
        resolved_full=1,
        resolved_partial=0,
        resolved_no=1,
        patch_failed=0,
        error_count=0,
        resolution_rate=0.5,
        instance_results=[
            EvalInstanceResult(
                instance_id="django__django-1",
                resolved=True,
                resolution_status="RESOLVED_FULL",
                patch_applied=True,
            ),
            EvalInstanceResult(
                instance_id="flask__flask-2",
                resolved=False,
                resolution_status="RESOLVED_NO",
                patch_applied=True,
            ),
        ],
        run_id="test",
        dataset_name="SWE-bench/SWE-bench_Lite",
        evaluated_at="2025-01-01T00:00:00+00:00",
    )
    text = generate_report_text(report)
    assert "django__django-1" in text
    assert "flask__flask-2" in text
    assert "RESOLVED_FULL" in text
    assert "RESOLVED_NO" in text


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b"{}", "No usable model_patch"),
        (
            b'{"blank": {"model_patch": ""}, "spaces": {"model_patch": "  \\n"}, "null": {"model_patch": null}}',
            "No usable model_patch",
        ),
        (b"[", "Could not read predictions"),
        (b"\xff", "Could not read predictions"),
        (b"[]", "No usable model_patch"),
        (b'{"case": []}', "No usable model_patch"),
        (b'{"case": {}}', "No usable model_patch"),
        (b'{"case": {"model_patch": 7}}', "Expected a string or null model_patch for 'case'"),
        (
            b'{"good": {"model_patch": "diff"}, "case": {"model_patch": true}}',
            "Expected a string or null model_patch for 'case'",
        ),
        (b'"bad"', "Predictions must be a JSON object"),
    ],
)
def test_run_evaluation_rejects_unusable_predictions_before_backend(
    tmp_path: Path, mocker: MockerFixture, raw: bytes, message: str
) -> None:
    preds_file = tmp_path / "preds.json"
    preds_file.write_bytes(raw)
    output_dir = tmp_path / "output"
    backend = Mock()
    module = ModuleType("swebench")
    vars(module)["run_evaluation"] = backend
    mocker.patch.dict(sys.modules, {"swebench": module})
    setup = mocker.patch("swe_runner.evaluation.service._install_swebench_rootless_copy_patch")
    probe = mocker.patch("swe_runner.evaluation.service._ensure_docker_host_for_rootless_context")

    with pytest.raises(PredictionInputError, match=message) as error:
        run_evaluation(preds_file, output_dir, run_id="preflight-test")

    assert str(preds_file) in str(error.value)
    setup.assert_not_called()
    probe.assert_not_called()
    backend.assert_not_called()
    assert not output_dir.exists()


@pytest.mark.parametrize(
    ("name", "contents"),
    [
        ("empty.jsonl", ""),
        ("blank.jsonl", '{"instance_id": "blank", "model_patch": "  "}\n'),
    ],
)
def test_run_evaluation_rejects_empty_jsonl_before_backend(
    tmp_path: Path, mocker: MockerFixture, name: str, contents: str
) -> None:
    preds_file = tmp_path / name
    preds_file.write_text(contents, encoding="utf-8")
    output_dir = tmp_path / "output"
    setup = mocker.patch("swe_runner.evaluation.service._install_swebench_rootless_copy_patch")
    probe = mocker.patch("swe_runner.evaluation.service._ensure_docker_host_for_rootless_context")

    with pytest.raises(PredictionInputError, match="No usable model_patch") as error:
        run_evaluation(preds_file, output_dir)

    assert str(preds_file) in str(error.value)
    setup.assert_not_called()
    probe.assert_not_called()
    assert not output_dir.exists()


def test_preflight_snapshot_uses_the_validated_predictions(tmp_path: Path, mocker: MockerFixture) -> None:
    preds_file = tmp_path / "preds.json"
    preds_file.write_text(json.dumps({"i1": _PRED_I1}), encoding="utf-8")
    output_dir = tmp_path / "output"
    mocker.patch(
        "swe_runner.evaluation.service._install_swebench_rootless_copy_patch",
        side_effect=lambda: preds_file.write_text(json.dumps({"i2": _PRED_I2}), encoding="utf-8"),
    )
    mocker.patch("swe_runner.evaluation.service._ensure_docker_host_for_rootless_context")
    backend = mocker.patch("swebench.run_evaluation")

    run_evaluation(preds_file, output_dir)

    kwargs = backend.call_args.kwargs
    snapshot = Path(kwargs["predictions_path"])
    assert kwargs["instance_ids"] == ["i1"]
    assert snapshot.parent == output_dir.resolve() / "prediction-inputs"
    assert json.loads(snapshot.read_text(encoding="utf-8")) == {"i1": _PRED_I1}
    assert json.loads((output_dir / "predictions.normalized.json").read_text(encoding="utf-8")) == {"i1": _PRED_I1}
    assert json.loads(preds_file.read_text(encoding="utf-8")) == {"i2": _PRED_I2}


def test_run_evaluation_calls_swebench(tmp_path: Path, mocker: MockerFixture) -> None:
    """run_evaluation hands swebench the normalized JSON subset."""
    preds_file = tmp_path / "preds.json"
    preds_file.write_text(
        json.dumps(
            {
                "i1": {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "diff"},
            }
        )
    )
    output_dir = tmp_path / "output"

    mock_swebench = mocker.patch("swebench.run_evaluation", return_value=None)

    run_evaluation(preds_file, output_dir, run_id="test-run", workers=2, timeout=600)

    mock_swebench.assert_called_once()
    call_kwargs = mock_swebench.call_args[1]
    assert call_kwargs["dataset_name"] == "SWE-bench/SWE-bench_Lite"
    # The normalized file is still JSON and carries exactly the counted data
    assert call_kwargs["predictions_path"].endswith(".json")
    assert json.loads(Path(call_kwargs["predictions_path"]).read_text()) == {
        "i1": {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "diff"},
    }
    assert call_kwargs["instance_ids"] == ["i1"]
    assert call_kwargs["max_workers"] == 2
    assert call_kwargs["timeout"] == 600
    assert call_kwargs["namespace"] == "swebench"
    assert call_kwargs["modal"] is False


def test_run_evaluation_gives_harness_the_processed_data(tmp_path: Path, mocker: MockerFixture) -> None:
    """The skip contract must reach the harness input (#4636 P1).

    swebench's parser validates every prediction before applying the
    instance_ids filter, so handing it the original file after skipping a
    null entry makes the harness reject input the wrapper just claimed to
    skip successfully. The harness must receive exactly the processed
    subset, and the user's file must stay untouched.
    """
    original = {"i1": None, "i2": _PRED_I2}
    preds_file = tmp_path / "preds.json"
    preds_file.write_text(json.dumps(original))
    output_dir = tmp_path / "output"

    mock_swebench = mocker.patch("swebench.run_evaluation", return_value=None)

    run_evaluation(preds_file, output_dir, run_id="skip-test")

    mock_swebench.assert_called_once()
    call_kwargs = mock_swebench.call_args[1]
    assert call_kwargs["instance_ids"] == ["i2"]
    harness_data = json.loads(Path(call_kwargs["predictions_path"]).read_text())
    assert harness_data == {"i2": _PRED_I2}
    # the user's file is preserved exactly as written
    assert json.loads(preds_file.read_text()) == original


def test_run_evaluation_accepts_custom_dataset_name(tmp_path: Path, mocker: MockerFixture) -> None:
    """run/dataset.py passes custom subsets straight through; evaluation
    must resolve the same way instead of raising Unknown subset.
    """
    preds_file = tmp_path / "preds.json"
    preds_file.write_text(json.dumps({"i1": _PRED_I1}))
    output_dir = tmp_path / "output"

    mock_swebench = mocker.patch("swebench.run_evaluation", return_value=None)

    run_evaluation(preds_file, output_dir, subset="my-org/my-swe-dataset", run_id="custom-test")

    call_kwargs = mock_swebench.call_args[1]
    assert call_kwargs["dataset_name"] == "my-org/my-swe-dataset"


def test_run_evaluation_accepts_multilingual_subset(tmp_path: Path, mocker: MockerFixture) -> None:
    preds_file = tmp_path / "preds.json"
    preds_file.write_text(
        json.dumps(
            {
                "apache__druid-13704": {
                    "instance_id": "apache__druid-13704",
                    "model_name_or_path": "cosh",
                    "model_patch": "diff",
                },
            }
        )
    )
    output_dir = tmp_path / "output"

    mock_swebench = mocker.patch("swebench.run_evaluation", return_value=None)

    run_evaluation(preds_file, output_dir, subset="multilingual", run_id="multilingual-test")

    call_kwargs = mock_swebench.call_args[1]
    assert call_kwargs["dataset_name"] == "SWE-bench/SWE-bench_Multilingual"
    assert call_kwargs["split"] == "test"
    assert call_kwargs["instance_ids"] == ["apache__druid-13704"]


def test_run_evaluation_skips_empty_patches(tmp_path: Path, mocker: MockerFixture) -> None:
    """Verify mixed inputs submit only IDs with a patch."""
    preds_file = tmp_path / "preds.json"
    preds_file.write_text(
        json.dumps(
            {
                "i1": {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "diff"},
                "i2": {"instance_id": "i2", "model_name_or_path": "cosh", "model_patch": ""},
                "i3": {"instance_id": "i3", "model_name_or_path": "cosh", "model_patch": "  \n"},
                "i4": {"instance_id": "i4", "model_name_or_path": "cosh", "model_patch": None},
            }
        ),
        encoding="utf-8",
    )
    output_dir = tmp_path / "output"

    mock_swebench = mocker.patch("swebench.run_evaluation", return_value=None)

    run_evaluation(preds_file, output_dir, run_id="filter-test")

    call_kwargs = mock_swebench.call_args[1]
    assert call_kwargs["instance_ids"] == ["i1"]
    # the skipped entry never reaches the harness input either
    harness_data = json.loads(Path(call_kwargs["predictions_path"]).read_text())
    assert harness_data == {
        "i1": {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "diff"},
    }


@pytest.mark.parametrize(
    ("path_kind", "report", "status"),
    [
        ("relative", {"error_ids": ["i2", "i1"], "resolved_ids": [], "unresolved_ids": []}, 1),
        ("absolute", {"error_ids": ["i1", "i2"]}, 1),
        ("absolute", {"error_ids": [], "resolved_ids": [], "unresolved_ids": ["i1", "i2"]}, 0),
        ("relative", {"error_ids": ["i1"], "unresolved_ids": ["i2"]}, 0),
        ("absolute", {"error_ids": ["i1"], "resolved_ids": ["i2"]}, 0),
        ("absolute", {"error_ids": ["i1", "other"]}, 0),
        ("absolute", {"resolved_ids": [], "unresolved_ids": []}, 0),
        ("none", {"error_ids": ["i1", "i2"]}, 0),
    ],
)
def test_evaluate_reports_wholly_ungraded_batches(
    tmp_path: Path, mocker: MockerFixture, path_kind: str, report: dict[str, list[str]], status: int
) -> None:
    """Use only the report returned by this invocation and the nonempty submissions."""
    source = tmp_path / "preds.json"
    rows = [_PRED_I1, _PRED_I2, dict(_PRED_I1, instance_id="skipped", model_patch=" ")]
    source.write_text(json.dumps(rows), encoding="utf-8")
    saved = tmp_path / "evaluate/cosh.batch.json"
    saved.parent.mkdir()
    saved.write_text(json.dumps(report), encoding="utf-8")
    # A backend returning None may leave an older report at the expected name.
    returned = {"relative": Path(saved.name), "absolute": saved, "none": None}[path_kind]
    backend = mocker.patch("swebench.run_evaluation", return_value=returned)

    result = CliRunner().invoke(app, ["evaluate", "-p", str(source), "-o", str(tmp_path), "--run-id", "batch"])

    assert backend.call_args.kwargs["instance_ids"] == ["i1", "i2"]
    assert result.exit_code == status, result.exception
    assert json.loads(saved.read_text(encoding="utf-8")) == report
    if status:
        assert "returned no verdicts for this batch (2 submitted)" in result.output
        assert str(saved) in result.output


def test_run_evaluation_handles_swebench_error(tmp_path: Path, mocker: MockerFixture) -> None:
    """Verify run_evaluation handles swebench exceptions gracefully."""
    preds_file = tmp_path / "preds.json"
    preds_file.write_text(
        json.dumps(
            {
                "i1": {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "diff"},
            }
        )
    )
    output_dir = tmp_path / "output"

    mocker.patch("swebench.run_evaluation", side_effect=RuntimeError("Docker error"))

    with suppress(RuntimeError):
        run_evaluation(preds_file, output_dir, run_id="error-test")


def test_run_evaluation_accepts_local_build_namespace(tmp_path: Path, mocker: MockerFixture) -> None:
    preds_file = tmp_path / "preds.json"
    preds_file.write_text(
        json.dumps(
            {
                "i1": {"instance_id": "i1", "model_name_or_path": "cosh", "model_patch": "diff"},
            }
        )
    )
    output_dir = tmp_path / "output"

    mock_swebench = mocker.patch("swebench.run_evaluation", return_value=None)

    run_evaluation(preds_file, output_dir, run_id="local-build", namespace=None)

    call_kwargs = mock_swebench.call_args[1]
    assert call_kwargs["namespace"] is None


def test_load_normalized_predictions_accepts_a_utf8_bom(tmp_path: Path) -> None:
    preds_file = tmp_path / "preds.json"
    preds_file.write_text(json.dumps({"i1": _PRED_I1}), encoding="utf-8-sig")

    assert _load_normalized_predictions(preds_file) == {"i1": _PRED_I1}


def test_load_normalized_predictions_reads_utf8_under_a_c_locale(
    tmp_path: Path,
) -> None:
    patch = (
        "diff --git a/x.py b/x.py\n"
        "--- a/x.py\n"
        "+++ b/x.py\n"
        "@@ -1 +1 @@\n"
        "-print('caf\u00e9')\n"
        "+print('caf\u00e9 ok')\n"
    )
    preds_file = tmp_path / "preds.json"
    preds_file.write_text(
        json.dumps(
            {"i1": {**_PRED_I1, "model_patch": patch}}, ensure_ascii=False
        ),
        encoding="utf-8",
    )
    src = Path(__file__).resolve().parents[3] / "src"
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from swe_runner.evaluation import _load_normalized_predictions\n"
        "data = _load_normalized_predictions(Path(sys.argv[1]))\n"
        "patch = data['i1']['model_patch']\n"
        "sys.exit(0 if 'caf\\u00e9 ok' in patch else 3)\n"
    )
    env = {
        **os.environ,
        "LC_ALL": "C",
        "LANG": "C",
        "PYTHONCOERCECLOCALE": "0",
        "PYTHONUTF8": "0",
        "PYTHONPATH": str(src),
    }

    result = subprocess.run(
        [sys.executable, "-c", script, str(preds_file)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("report", "offending_field"),
    [
        (
            {"submitted_ids": ["old"], "resolved_ids": ["old"], "unresolved_ids": []},
            "submitted_ids",
        ),
        (
            {"submitted_ids": ["old"], "resolved_ids": [], "unresolved_ids": []},
            "submitted_ids",
        ),
        ({"submitted_ids": ["i1", "old"], "resolved_ids": ["i1"]}, "submitted_ids"),
        ({"submitted_ids": ["i1", "i1"], "resolved_ids": ["i1"]}, "submitted_ids"),
        ({"submitted_ids": "i1", "resolved_ids": []}, "submitted_ids"),
        ({"resolved_ids": ["old"]}, "resolved_ids"),
        ({"unresolved_ids": ["old"]}, "unresolved_ids"),
        ({"resolved_ids": ["i1", "i1"]}, "resolved_ids"),
        ({"resolved_ids": ["i1"], "unresolved_ids": ["i1"]}, "unresolved_ids"),
        ({"submitted_ids": ["i1"], "unresolved_ids": ["i1"], "error_ids": ["i1"]}, "error_ids"),
        ({"submitted_ids": ["i1"], "error_ids": ["old"]}, "error_ids"),
        ({"submitted_ids": ["i1"], "error_ids": "i1"}, "error_ids"),
        ({"submitted_ids": ["i1"], "resolved_ids": [], "unresolved_ids": [], "error_ids": []}, "outcome"),
        ({"submitted_ids": ["i1"], "submitted_instances": 2}, "submitted_instances"),
        ({"resolved_ids": ["i1"], "resolved_instances": True}, "resolved_instances"),
        ({"unresolved_ids": ["i1"], "unresolved_instances": 0}, "unresolved_instances"),
    ],
)
def test_evaluate_rejects_report_from_a_different_batch(
    tmp_path: Path, mocker: MockerFixture, report: dict[str, object], offending_field: str
) -> None:
    source = tmp_path / "preds.json"
    rows = [_PRED_I1, dict(_PRED_I2, instance_id="blank", model_patch="  ")]
    source.write_text(json.dumps(rows), encoding="utf-8")
    dataset = tmp_path / "cases.json"
    dataset.write_text(json.dumps([{"instance_id": "i1"}]), encoding="utf-8")
    saved = tmp_path / "evaluate/cosh.batch.json"
    saved.parent.mkdir()
    saved.write_text(json.dumps(report), encoding="utf-8")
    backend = mocker.patch("swebench.run_evaluation", return_value=saved)

    result = CliRunner().invoke(
        app,
        [
            "evaluate",
            "-p",
            str(source),
            "-s",
            str(dataset),
            "-o",
            str(tmp_path),
            "--run-id",
            "batch",
        ],
    )

    assert backend.call_args.kwargs["instance_ids"] == ["i1"]
    assert result.exit_code == 1
    assert offending_field in result.output
    assert str(saved) in result.output


def test_evaluate_accepts_report_with_matching_batch(tmp_path: Path, mocker: MockerFixture) -> None:
    source = tmp_path / "preds.json"
    rows = [_PRED_I1, dict(_PRED_I2, instance_id="blank", model_patch="  ")]
    source.write_text(json.dumps(rows), encoding="utf-8")
    dataset = tmp_path / "cases.json"
    dataset.write_text(json.dumps([{"instance_id": "i1"}]), encoding="utf-8")
    saved = tmp_path / "evaluate/cosh.batch.json"
    saved.parent.mkdir()
    saved.write_text(
        json.dumps({"submitted_ids": ["i1"], "resolved_ids": ["i1"], "unresolved_ids": []}),
        encoding="utf-8",
    )
    mocker.patch("swebench.run_evaluation", return_value=saved)

    result = CliRunner().invoke(
        app,
        [
            "evaluate",
            "-p",
            str(source),
            "-s",
            str(dataset),
            "-o",
            str(tmp_path),
            "--run-id",
            "batch",
        ],
    )

    assert result.exit_code == 0, result.output
