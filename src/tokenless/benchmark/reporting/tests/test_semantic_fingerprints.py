# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
"""A score must describe the same input and output as its evaluation plan."""

import json
from pathlib import Path

import pytest

from reportgen.__main__ import main
from reportgen.model import digest


def report_args(root: Path, fingerprints: dict[str, str | None]) -> list[str]:
    measurement = {
        "case": {"id": "one", "mode": "direct-default", "input": "original"},
        "output": "short",
        "tokens_before": 10,
        "tokens_after": 5,
    }
    key = {"row_id": "sample/one", "side": "tokenless", "variant": "direct-default"}
    unit = {**key, "original": digest("original"), "compressed": digest("short")}
    result = {"missing_pairs": 0, "semantic_retention": {"pooled": 0.91}}
    score = {**key, **fingerprints, "conditions": {"inline": result}}
    for name, document in {
        "input": {"set": "sample", "rows": [measurement]},
        "plan": {"layer": "l1", "units": [unit]},
        "stats": {"layer": "l1", "rows": [score]},
    }.items():
        (root / f"{name}.json").write_text(json.dumps(document), encoding="utf-8")
    args = ["--l1", str(root / "input.json"), "--llm", f"l1={root}"]
    return [*args, "--out", str(root / "out")]


@pytest.mark.parametrize("field", ["original", "compressed"])
@pytest.mark.parametrize("value", [digest("another run"), None])
def test_conflicting_fingerprint_prevents_publication(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str, value: str | None
) -> None:
    assert main(report_args(tmp_path, {field: value})) == 2
    error = capsys.readouterr().err
    assert f"plan/stats.{field}" in error
    assert str(tmp_path) not in error and digest("another run") not in error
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
