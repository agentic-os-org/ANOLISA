# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import json
from pathlib import Path

import pytest

from reportgen import ReportError
from reportgen.__main__ import generate, main, parser
from reportgen.loaders import l1, l2
from reportgen.model import Row, combine


def _write_l2(path: Path, state: str) -> Path:
    row = {
        "sample_id": "s",
        "input": "example",
        "output": "short",
        "tokens_before": 12,
        "tokens_after": 6,
        "latency_s": 0.01,
        "entry": {"post_tool": {"recoverability": state}},
    }
    entry = {"side": "tokenless", "mode": "default", "category": "json", "row": row}
    path.write_text(json.dumps({"rows": [entry]}), encoding="utf-8")
    return path


def _write_l1(path: Path, state: str) -> Path:
    row = {
        "case": {
            "id": "s",
            "domain": "json",
            "mode": "default",
            "input": "example",
        },
        "output": "short",
        "tokens_before": 12,
        "tokens_after": 6,
        "latency_s": 0.01,
        "retention_form": state,
    }
    path.write_text(json.dumps({"rows": [row]}), encoding="utf-8")
    return path


@pytest.mark.parametrize("layer", ["l1", "l2"])
@pytest.mark.parametrize(
    "first_state, second_state",
    [
        ("retrievable", "unrecoverable"),
        ("offloaded-with-marker", "unrecoverable-deletion"),
    ],
)
def test_conflicting_recovery_labels_stop_before_replacing_reports(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    layer: str,
    first_state: str,
    second_state: str,
):
    if layer == "l1":
        first = _write_l1(tmp_path / "a.json", first_state)
        second = _write_l1(tmp_path / "b.json", second_state)
    else:
        first = _write_l2(tmp_path / "a.json", first_state)
        second = _write_l2(tmp_path / "b.json", second_state)
    out = tmp_path / "reports"
    argv = [f"--{layer}", str(first), f"--{layer}", str(second), "--out", str(out)]
    with pytest.raises(ReportError, match="恢复条件不一致"):
        generate(parser().parse_args(argv))
    assert not out.exists()
    out.mkdir()
    targets = [out / name for name in ("tokenless-report_zh.md", "comparison-report_zh.md")]
    for target in targets:
        target.write_bytes(b"previous")
    assert main(argv) == 2
    assert "恢复条件不一致" in capsys.readouterr().err
    assert all(target.read_bytes() == b"previous" for target in targets)


@pytest.mark.parametrize("layer", ["l1", "l2"])
@pytest.mark.parametrize("states", [("unknown", "retrievable"), ("retrievable", "unknown")])
def test_one_known_recovery_label_survives_either_order(
    tmp_path: Path, layer: str, states: tuple[str, str]
):
    loader = l1 if layer == "l1" else l2
    write = _write_l1 if layer == "l1" else _write_l2
    first = write(tmp_path / "a.json", states[0])
    second = write(tmp_path / "b.json", states[1])
    (merged,) = combine(loader(first) + loader(second))
    assert merged.recovery == "retrievable"
    assert merged.observations == 2
    assert merged.latency_ms == [10.0, 10.0]


@pytest.mark.parametrize("layer", ["l1", "l2"])
def test_matching_recovery_labels_share_one_sample_and_keep_timings(
    tmp_path: Path, layer: str
):
    loader = l1 if layer == "l1" else l2
    write = _write_l1 if layer == "l1" else _write_l2
    state = "retrievable" if layer == "l2" else "offloaded-with-marker"
    first = write(tmp_path / "a.json", state)
    second = write(tmp_path / "b.json", state)
    (merged,) = combine(loader(first) + loader(second))
    assert merged.recovery == state
    assert merged.observations == 2
    assert merged.latency_ms == [10.0, 10.0]


@pytest.mark.parametrize("state", [None, ""])
@pytest.mark.parametrize("layer", ["l1", "l2"])
def test_null_and_empty_recovery_labels_are_unknown(
    tmp_path: Path, layer: str, state: str | None
):
    loader = l1 if layer == "l1" else l2
    write = _write_l1 if layer == "l1" else _write_l2
    first = write(tmp_path / "a.json", state)
    second = write(tmp_path / "b.json", "retrievable")
    (merged,) = combine(loader(first) + loader(second))
    assert merged.recovery == "retrievable"
    assert merged.observations == 2


def test_three_way_recovery_conflict_after_unknown_raises(tmp_path: Path):
    first = _write_l1(tmp_path / "a.json", "unknown")
    second = _write_l1(tmp_path / "b.json", "retrievable")
    third = _write_l1(tmp_path / "c.json", "unrecoverable")
    with pytest.raises(ReportError, match="恢复条件不一致"):
        combine(l1(first) + l1(second) + l1(third))


def _row(layer: str, recovery: str) -> Row:
    return Row(layer, "tokenless", "default", "s", "json", 10, 5, recovery=recovery)


def test_l3_recovery_labels_ignore_order():
    (merged,) = combine(
        [_row("l3", "lossless + retrievable"), _row("l3", "retrievable + lossless")]
    )
    assert merged.recovery == "lossless + retrievable"
    assert merged.observations == 2


def test_l3_conflicting_recovery_sets_still_raise():
    with pytest.raises(ReportError, match="L3 同一测量的恢复条件不一致"):
        combine(
            [_row("l3", "lossless + retrievable"), _row("l3", "unrecoverable + retrievable")]
        )


def test_l4_unobserved_sentinel_is_treated_as_unknown():
    (merged,) = combine([_row("l4", "unobserved"), _row("l4", "retrievable")])
    assert merged.recovery == "retrievable"
