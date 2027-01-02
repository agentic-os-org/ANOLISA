# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
"""A score must describe the same input and output as its evaluation plan."""

import json
from pathlib import Path

import pytest

from reportgen.__main__ import main
from reportgen.model import digest

_OMIT = object()


def _write_score_dir(
    score_dir: Path,
    *,
    plan_units: list[dict],
    stats_rows: list[dict],
) -> None:
    score_dir.mkdir(parents=True, exist_ok=True)
    (score_dir / "plan.json").write_text(
        json.dumps({"layer": "l1", "units": plan_units}), encoding="utf-8"
    )
    (score_dir / "stats.json").write_text(
        json.dumps({"layer": "l1", "rows": stats_rows}), encoding="utf-8"
    )


def report_args(
    root: Path,
    fingerprints: dict[str, object],
    *,
    plan_compressed: object = _OMIT,
) -> list[str]:
    measurement = {
        "case": {"id": "one", "mode": "direct-default", "input": "original"},
        "output": "short",
        "tokens_before": 10,
        "tokens_after": 5,
    }
    key = {"row_id": "sample/one", "side": "tokenless", "variant": "direct-default"}
    unit: dict[str, object] = {**key, "original": digest("original")}
    if plan_compressed is _OMIT:
        unit["compressed"] = digest("short")
    elif plan_compressed != "ABSENT":
        unit["compressed"] = plan_compressed
    result = {"missing_pairs": 0, "semantic_retention": {"pooled": 0.91}}
    score = {**key, **fingerprints, "conditions": {"inline": result}}
    (root / "input.json").write_text(
        json.dumps({"set": "sample", "rows": [measurement]}), encoding="utf-8"
    )
    _write_score_dir(root, plan_units=[unit], stats_rows=[score])
    args = ["--l1", str(root / "input.json"), "--llm", f"l1={root}"]
    return [*args, "--out", str(root / "out")]


@pytest.mark.parametrize("field", ["original", "compressed"])
@pytest.mark.parametrize("value", [digest("another run"), None])
def test_conflicting_fingerprint_prevents_publication(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str, value: str | None
) -> None:
    assert main(report_args(tmp_path, {field: value})) == 2
    error = capsys.readouterr().err
    assert f"目录 1 第 1 行的 plan/stats.{field} 指纹不一致" in error
    assert str(tmp_path) not in error and digest("another run") not in error
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("field", ["original", "compressed"])
@pytest.mark.parametrize(
    "malformed",
    [
        digest("original").upper(),
        f"sha256:{digest('original')}",
        "not-a-sha256",
        12345,
    ],
)
def test_malformed_stats_fingerprint_reports_format_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str, malformed: object
) -> None:
    assert main(report_args(tmp_path, {field: malformed})) == 2
    error = capsys.readouterr().err
    assert f"目录 1 第 1 行的 stats.{field} 指纹格式无效" in error
    assert str(tmp_path) not in error
    if isinstance(malformed, str):
        assert malformed not in error
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("plan_compressed", ["ABSENT", None])
@pytest.mark.parametrize("stats_compressed", [digest("short"), None])
def test_missing_plan_compressed_preserves_nonfatal_unbound_path(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    plan_compressed: object,
    stats_compressed: str | None,
) -> None:
    assert (
        main(
            report_args(
                tmp_path,
                {"original": digest("original"), "compressed": stats_compressed},
                plan_compressed=plan_compressed,
            )
        )
        == 0
    )
    stderr = capsys.readouterr().err
    assert "未绑定" in stderr
    assert (tmp_path / "out" / "tokenless-report_zh.md").is_file()


def test_multi_directory_and_multi_row_reports_exact_ordinals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    measurements = [
        {
            "case": {"id": "one", "mode": "direct-default", "input": "orig-1"},
            "output": "out-1",
            "tokens_before": 10,
            "tokens_after": 5,
        },
        {
            "case": {"id": "two", "mode": "direct-default", "input": "orig-2"},
            "output": "out-2",
            "tokens_before": 12,
            "tokens_after": 6,
        },
        {
            "case": {"id": "three", "mode": "direct-default", "input": "orig-3"},
            "output": "out-3",
            "tokens_before": 14,
            "tokens_after": 7,
        },
    ]
    (tmp_path / "input.json").write_text(
        json.dumps({"set": "sample", "rows": measurements}), encoding="utf-8"
    )
    result = {"missing_pairs": 0, "semantic_retention": {"pooled": 0.91}}
    u1 = {
        "row_id": "sample/one",
        "side": "tokenless",
        "variant": "direct-default",
        "original": digest("orig-1"),
        "compressed": digest("out-1"),
    }
    u2 = {
        "row_id": "sample/two",
        "side": "tokenless",
        "variant": "direct-default",
        "original": digest("orig-2"),
        "compressed": digest("out-2"),
    }
    u3 = {
        "row_id": "sample/three",
        "side": "tokenless",
        "variant": "direct-default",
        "original": digest("orig-3"),
        "compressed": digest("out-3"),
    }
    dir1 = tmp_path / "scores_one"
    dir2 = tmp_path / "scores_two"
    _write_score_dir(dir1, plan_units=[u1], stats_rows=[{**u1, "conditions": {"inline": result}}])
    _write_score_dir(
        dir2,
        plan_units=[u2, u3],
        stats_rows=[
            {**u2, "conditions": {"inline": result}},
            {**u3, "compressed": digest("wrong-3"), "conditions": {"inline": result}},
        ],
    )
    args = [
        "--l1",
        str(tmp_path / "input.json"),
        "--llm",
        f"l1={dir1}",
        "--llm",
        f"l1={dir2}",
        "--out",
        str(tmp_path / "out"),
    ]
    assert main(args) == 2
    error = capsys.readouterr().err
    assert "目录 2 第 2 行的 plan/stats.compressed 指纹不一致" in error
    assert str(tmp_path) not in error and digest("wrong-3") not in error
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    "fingerprints",
    [
        {},
        {"original": digest("original")},
        {"compressed": digest("short")},
        {"original": digest("original"), "compressed": digest("short")},
    ],
)
def test_omitted_or_matching_fingerprints_preserve_score(
    tmp_path: Path, fingerprints: dict[str, str | None]
) -> None:
    assert main(report_args(tmp_path, fingerprints)) == 0
    for name in ("tokenless-report_zh.md", "comparison-report_zh.md"):
        assert "91.0%" in (tmp_path / "out" / name).read_text(encoding="utf-8")
