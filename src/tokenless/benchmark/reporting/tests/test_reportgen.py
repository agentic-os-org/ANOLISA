# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.
"""任意层子集、未知字段、评分绑定与匿名输出的离线回归。"""

import itertools
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from reportgen import ReportError, Row
from reportgen.__main__ import generate, main, parser
from reportgen.loaders import l1, l2, l3
from reportgen.model import combine, digest
from reportgen.privacy import check_output
from reportgen.render import comparisons, report
from reportgen.semantic import attach
from reportgen.statistics import summary


def test_source_aggregate_contracts_do_not_invent_row_measurements(tmp_path):
    l1_file = save(
        tmp_path / "legacy-l1.json",
        {
            "canonical": {
                "response": {"raw_tokens": 100, "compressed_tokens": 40, "savings_pct": 60.0}
            },
            "stacking": {},
            "cost_analysis": {"models": [{"model": "not-certified"}]},
            "rtk": {},
        },
    )
    l2_file = save(
        tmp_path / "legacy-l2.json",
        {
            "summary": {},
            "categories": [
                {
                    "category": "json",
                    "tokenless": {
                        "n": 3,
                        "compression_mean": 0.4,
                        "retention_passed": 2,
                        "retention_total": 3,
                    },
                    "headroom": {
                        "n": 2,
                        "compression_mean": 0.1,
                        "retention_passed": 0,
                        "retention_total": 7,
                    },
                }
            ],
            "tasks": [],
            "quality_gate": [],
        },
    )
    rows = l1(l1_file) + l2(l2_file)
    assert all(row.evidence_kind == "aggregate" and row.rate is None for row in rows)
    assert summary(rows)["measured"] == 0
    text = report(rows)
    assert "源汇总结果（不反推逐行测量）" in text
    assert "bytes/4 辅助估算" in text
    assert "not-certified" not in text
    comparison = report(rows, comparison=True)
    for document in (text, comparison):
        assert "| 40.0% | 3 | 2/3 |" in document
        assert "| 60.0% | 未记录 | 没有检查分母 |" in document
    assert "| 10.0% | 2 | 0/7 |" in comparison


@pytest.mark.parametrize("field", ["input", "output"])
def test_declared_hash_cannot_override_verified_text(tmp_path, field):
    path = data(tmp_path)["l2"]
    doc = json.loads(path.read_text())
    raw = doc["rows"][0]["row"]
    doc["text_store"] = {}
    for key in ("input", "output"):
        text = raw.pop(key)
        reference = digest(text)
        raw[key + "_ref"] = reference
        doc["text_store"][reference] = text
    raw["payload_hash" if field == "input" else "output_hash"] = digest("not the measured text")
    save(path, doc)
    with pytest.raises(ReportError, match="指纹"):
        l2(path)


@pytest.mark.parametrize("name", ["tokenless-report_zh.md", "comparison-report_zh.md"])
def test_output_file_never_overwrites_source_json(tmp_path, name):
    source = data(tmp_path)["l1"]
    destination = tmp_path / name
    destination.write_bytes(source.read_bytes())
    original = destination.read_bytes()
    args = parser().parse_args(["--l1", str(destination), "--out", str(tmp_path)])
    with pytest.raises(ReportError, match="覆盖"):
        generate(args)
    assert destination.read_bytes() == original


@pytest.mark.parametrize("alias", ["symlink", "hardlink"])
def test_l3_companion_alias_cannot_be_overwritten(tmp_path, alias):
    import os

    source = data(tmp_path)["l3"]
    destination = tmp_path / "tokenless-report_zh.md"
    save(destination, {"rows": []})
    original = destination.read_bytes()
    companion = source.with_name("lifecycle.json")
    if alias == "symlink":
        companion.symlink_to(destination)
    else:
        os.link(destination, companion)
    args = parser().parse_args(["--l3", str(source), "--out", str(tmp_path)])
    with pytest.raises(ReportError, match="覆盖"):
        generate(args)
    assert destination.read_bytes() == original and companion.read_bytes() == original


def test_l3_reports_keep_capability_overlays_out_of_native_savings(tmp_path):
    scenarios, lifecycle = [], []
    for name, overlay, rate in [
        ("structured_100", False, 0.1),
        ("buildlog_runtime", True, 0.9),
    ]:
        scenarios.append(
            {
                "suite": "scenario",
                "scenario": name,
                "content_type": "logs",
                "headroom_native": not overlay,
                "capability_overlay": overlay,
                "tokens_before": 100,
                "tokenless_rate": rate,
                "headroom_router_rate": 0.4,
                "tokenless_entry_points": ["post_tool_use"],
            }
        )
        for side, mode in [("tokenless", "default"), ("headroom", "router")]:
            lifecycle.append(
                {
                    "suite": "scenario",
                    "scenario": name,
                    "side": side,
                    "mode_id": mode,
                    "input": {"messages": [{"role": "user", "content": name}]},
                    "output": {"messages": [{"role": "user", "content": name + side}]},
                }
            )
    source = save(
        tmp_path / "report.json",
        {"summary": {"tokenless_mode": "default"}, "scenarios": scenarios},
    )
    save(tmp_path / "lifecycle.json", {"tokenless_mode": "default", "rows": lifecycle})
    dest = tmp_path / "published"
    generate(parser().parse_args(["--l3", str(source), "--out", str(dest)]))

    for name in ["tokenless-report_zh.md", "comparison-report_zh.md"]:
        lines = (dest / name).read_text(encoding="utf-8").splitlines()
        findings = [
            line for line in lines if line.startswith("- Tokenless／") and "总Token节省" in line
        ]
        assert len(findings) == 2
        assert any("原生场景" in line and "总Token节省 10.0%" in line for line in findings)
        assert any("能力补充场景" in line and "总Token节省 90.0%" in line for line in findings)
        if name == "comparison-report_zh.md":
            headroom = [
                line for line in lines
                if line.startswith("- Headroom／含内容分类分派流程／") and "总Token节省" in line
            ]
            assert len(headroom) == 2
            for origin in ("原生场景", "能力补充场景"):
                assert any(
                    origin in line and "1 个结果行" in line and "总Token节省 40.0%" in line
                    for line in headroom
                )
            pairs = [line for line in lines if line.startswith("| L3 |")]
            assert len(pairs) == 2
            assert any(
                "原生场景" in line and "| 1 | 10.0% | 40.0% | -30.000 |" in line for line in pairs
            )
            assert any(
                "能力补充场景" in line and "| 1 | 90.0% | 40.0% | 50.000 |" in line for line in pairs
            )


def test_l3_historical_origin_flags_keep_unknown_rows_separate(tmp_path):
    source = data(tmp_path)["l3"]
    scenario = json.loads(source.read_text())["scenarios"][0]
    save(
        source,
        {
            "scenarios": [
                {**scenario, "scenario": "historical-native", "headroom_native": True},
                {**scenario, "scenario": "historical-extra", "headroom_native": False},
                {**scenario, "scenario": "overlay", "capability_overlay": True},
                {**scenario, "scenario": "native", "capability_overlay": False},
                {**scenario, "scenario": "origin-unknown"},
            ]
        },
    )
    rows = [row for row in l3(source) if row.side == "tokenless"]
    assert [row.dataset for row in rows] == [
        "l3-native", "l3-capability-overlay", "l3-capability-overlay", "l3-native", ""
    ]
    assert all(row.rate == 0.5 for row in rows)
    documents = generate(parser().parse_args(["--l3", str(source), "--out", str(tmp_path / "out")]))
    for document in documents.values():
        findings = [line for line in document.splitlines() if line.startswith("- Tokenless／")]
        assert len(findings) == 3
        assert any("数据集：场景来源未记录" in line and "1 个结果行" in line for line in findings)


@pytest.mark.parametrize(
    ("flags", "error"),
    [
        ({"capability_overlay": False, "headroom_native": False}, "场景来源标记不一致"),
        ({"capability_overlay": True, "headroom_native": True}, "场景来源标记不一致"),
        ({"capability_overlay": "true"}, "capability_overlay"),
        ({"capability_overlay": 1, "headroom_native": True}, "capability_overlay"),
        ({"headroom_native": 0, "capability_overlay": True}, "headroom_native"),
        ({"headroom_native": None}, "headroom_native"),
    ],
)
def test_l3_rejects_invalid_origin_before_publishing(tmp_path, flags, error):
    source = data(tmp_path)["l3"]
    scenario = json.loads(source.read_text())["scenarios"][0]
    save(source, {"scenarios": [scenario, {**scenario, "scenario": "invalid", **flags}]})
    dest = tmp_path / "published"
    args = parser().parse_args(["--l3", str(source), "--out", str(dest)])
    with pytest.raises(ReportError, match=f"L3 行 1 .*{error}"):
        generate(args)
    assert not dest.exists()


def test_l3_model_score_requires_matching_source_document(tmp_path):
    row = Row(
        "l3",
        "tokenless",
        "recovery",
        "scenario/test",
        "json",
        10,
        5,
        input_hash=digest("input"),
        output_hash=digest("output"),
        source_run=digest("report-A"),
    )
    plan = {
        "layer": "l3",
        "units": [
            {
                "row_id": row.sample,
                "side": "tokenless",
                "variant": "recovery",
                "original": row.input_hash,
                "compressed": row.output_hash,
            }
        ],
    }
    stats = {
        "layer": "l3",
        "rows": [
            {
                "row_id": row.sample,
                "side": "tokenless",
                "variant": "recovery",
                "conditions": {"inline": {"missing_pairs": 0, "semantic_retention": {"pooled": 1}}},
            }
        ],
    }
    save(tmp_path / "plan.json", plan)
    save(tmp_path / "stats.json", stats)
    assert attach([row], [("l3", tmp_path)])[0].semantic == {}
    assert "缺来源运行" in report([row])
    plan["source_run"] = stats["source_run"] = row.source_run
    save(tmp_path / "plan.json", plan)
    save(tmp_path / "stats.json", stats)
    assert attach([row], [("l3", tmp_path)])[0].semantic["inline"]["information_retained"] == 1
    row.source_run = digest("report-B")
    assert attach([row], [("l3", tmp_path)])[0].semantic == {}
    stats["source_run"] = digest("report-C")
    save(tmp_path / "stats.json", stats)
    with pytest.raises(ReportError, match="source_run"):
        attach([row], [("l3", tmp_path)])


def test_l3_conflicting_scenarios_in_one_document_are_refused(tmp_path):
    path = data(tmp_path)["l3"]
    doc = json.loads(path.read_text())
    scenario = doc["scenarios"][0]
    scenario["tokenless_retention"] = [1, 2]
    doc["scenarios"].append(dict(scenario, tokenless_retention=[1, 1]))
    save(path, doc)
    with pytest.raises(ReportError, match="L3 .*1/2 .*1/1"):
        combine(l3(path))


def test_l3_different_source_runs_are_never_merged(tmp_path):
    first = data(tmp_path)["l3"]
    doc = json.loads(first.read_text())
    doc["summary"] = {"git_sha": "revision-a"}
    save(first, doc)
    other = first.with_name("other.json")
    doc["summary"]["git_sha"] = "revision-b"
    save(other, doc)
    rows = combine(l3(first) + l3(other))
    assert len(rows) == 6
    assert len({row.source_run for row in rows}) == 2


@pytest.mark.parametrize("value", [None, [], {}, [None], [""]])
def test_missing_l3_entry_points_do_not_publish_full_marks(tmp_path, value):
    path = data(tmp_path)["l3"]
    doc = json.loads(path.read_text())
    doc["scenarios"][0]["tokenless_entry_points"] = value
    save(path, doc)
    row = next(row for row in l3(path) if row.side == "tokenless")
    assert not row.applicable and row.facts is None
    row.semantic = {"inline": {"information_retained": 1, "task_original": 1}}
    text = report([row])
    assert "100.0%" not in text and "不适用" in text


@pytest.mark.parametrize("value", [0, True, 20260101, ""])
def test_invalid_l4_recorded_run_id_is_not_silently_discarded(tmp_path, value):
    from reportgen.l4 import load

    root = data(tmp_path)["l4"]
    save(root / "out/repeat-1/arm-b/run/run_metadata.json", {"run_id": value})
    with pytest.raises(ReportError, match="run_id"):
        load(root)


def test_l4_cumulative_metadata_keeps_identity_limits_visible(tmp_path):
    from reportgen.l4 import load

    root = data(tmp_path)["l4"]
    save(
        root / "out/repeat-1/arm-b/run/run_metadata.json",
        {"started_at": "2026-01-01T00:00:00+00:00", "run_count": 2},
    )
    text = report(load(root))
    assert "多次运行" in text and "派生" in text and "运行标识未记录" in text


@pytest.mark.parametrize("inline", ["absent", "null", "matching"])
def test_l2_schema2_text_store_is_bound_to_its_hashes(tmp_path, inline):
    path = data(tmp_path)["l2"]
    doc = json.loads(path.read_text())
    raw = doc["rows"][0]["row"]
    doc["schema_version"] = 2
    doc["text_store"] = {}
    for field in ("input", "output"):
        text = raw.pop(field)
        key = digest(text)
        doc["text_store"][key] = text
        raw[field + "_ref"] = key
        if inline != "absent":
            raw[field] = text if inline == "matching" else None
    save(path, doc)
    row = l2(path)[0]
    assert row.input_hash == digest("original")
    assert row.output_hash == digest("short")
    doc["text_store"][raw["input_ref"]] = "wrong bytes"
    save(path, doc)
    with pytest.raises(ReportError, match="指纹"):
        l2(path)


def test_l2_matching_empty_inline_text_is_valid(tmp_path):
    path = data(tmp_path)["l2"]
    doc = json.loads(path.read_text())
    raw = doc["rows"][0]["row"]
    raw.update(output="", output_ref=digest(""), tokens_after=0)
    doc.update(schema_version=2, text_store={digest(""): ""})
    save(path, doc)
    assert l2(path)[0].output_hash == digest("")


@pytest.mark.parametrize("field", ["input", "output"])
@pytest.mark.parametrize(
    "inline", ["private-inline-text", "", 0, False, ["private-list"], {"text": "private-object"}]
)
def test_l2_rejects_conflicting_inline_and_referenced_text(tmp_path, capsys, field, inline):
    path = data(tmp_path)["l2"]
    doc = json.loads(path.read_text())
    doc["rows"].append(json.loads(json.dumps(doc["rows"][0])))
    raw = doc["rows"][1]["row"]
    raw["sample_id"] = "private-bad-row"
    stored = "private-stored-text"
    reference = digest(stored)
    doc.update(schema_version=2, text_store={reference: stored})
    raw[field + "_ref"] = reference
    raw["payload_hash" if field == "input" else "output_hash"] = reference
    raw[field] = inline
    save(path, doc)

    output = tmp_path / "reports"
    assert main(["--l2", str(path), "--out", str(output)]) == 2
    error = capsys.readouterr().err
    assert "L2 行 1" in error and field in error and "不一致" in error
    for value in (
        stored,
        "private-inline-text",
        "private-list",
        "private-object",
        "private-bad-row",
        reference,
        str(path),
    ):
        assert value not in error
    assert not output.exists()


def test_group_labels_expose_dataset_and_tokenizer_without_raw_names(tmp_path):
    from reportgen.privacy import anonymous

    files = data(tmp_path)
    first = json.loads(files["l1"].read_text())
    first["set"] = "set-alpha-private"
    second = json.loads(json.dumps(first))
    second["set"] = "set-beta-private"
    second["rows"][0]["tokens_after"] = 9
    save(tmp_path / "first.json", first)
    save(tmp_path / "second.json", second)
    text = report(l1(tmp_path / "first.json") + l1(tmp_path / "second.json"))
    assert anonymous(first["set"]) in text and anonymous(second["set"]) in text
    assert first["set"] not in text and second["set"] not in text
    assert "数据集" in text and "Token计数工具" in text and "o200k_base" in text


@pytest.mark.parametrize("value", [None, False, 0, ""])
def test_missing_sample_identity_has_layer_and_row_context(tmp_path, value):
    path = data(tmp_path)["l1"]
    doc = json.loads(path.read_text())
    doc["rows"][0]["case"]["id"] = value
    save(path, doc)
    with pytest.raises(ReportError, match="L1 行 0"):
        l1(path)


def test_null_tokenizer_is_missing_not_an_unsortable_key(tmp_path):
    path = data(tmp_path)["l1"]
    doc = json.loads(path.read_text())
    doc["rows"][0]["tokenizer"] = None
    save(path, doc)
    assert "o200k_base" in report(l1(path))


def test_l3_rejects_negative_tokens_but_keeps_legitimate_expansion(tmp_path):
    path = data(tmp_path)["l3"]
    doc = json.loads(path.read_text())
    doc["scenarios"][0]["tokenless_rate"] = 1.8
    save(path, doc)
    with pytest.raises(ReportError, match="负 Token"):
        l3(path)
    doc["scenarios"][0]["tokenless_rate"] = -0.5
    save(path, doc)
    row = l3(path)[0]
    assert row.after == 15 and row.rate == -0.5


def test_l3_composite_dispositions_and_primary_mode_survive_rendering(tmp_path):
    from reportgen.terms import DISPOSITIONS

    path = data(tmp_path)["l3"]
    doc = json.loads(path.read_text())
    doc["summary"] = {"tokenless_mode": "recovery"}
    doc["scenarios"][0]["tokenless_lifecycle"] = {"dispositions": ["applied", "passthrough"]}
    save(path, doc)
    rows = l3(path)
    assert rows[0].mode == "recovery"
    text = report(rows)
    assert DISPOSITIONS["applied"] in text and DISPOSITIONS["passthrough"] in text


def test_duplicate_l3_lifecycle_identity_is_refused(tmp_path):
    path = data(tmp_path)["l3"]
    row = {
        "suite": "scenario",
        "scenario": "fixture",
        "side": "tokenless",
        "mode_id": "recovery",
        "input": {"messages": []},
    }
    save(path.with_name("lifecycle.json"), {"rows": [row, row], "tokenless_mode": "recovery"})
    with pytest.raises(ReportError, match="重复"):
        l3(path)


@pytest.mark.parametrize("layer, loader", [("l1", l1), ("l2", l2)])
@pytest.mark.parametrize(
    "scores",
    [
        ((1, 1), (0, 1)),
        ((0, 1), (1, 1)),
        ((1, 2), (1, 1)),
        (None, (1, 1), (0, 1)),
        ((1, 1), (1, 1)),
        (None, (1, 1)),
        ((1, 1), None),
        (None, None),
    ],
)
def test_duplicate_retention(tmp_path, layer, loader, scores, capsys):
    from reportgen.__main__ import main

    paths = []
    for index, score in enumerate(scores):
        row = {
            "input": "private-payload",
            "output": "short",
            "tokens_before": 12,
            "tokens_after": 6,
            "latency_s": 0.01,
        }
        if layer == "l1":
            row["case"] = {
                "id": "s",
                "domain": "json",
                "mode": "default",
                "input": row.pop("input"),
            }
            if score is not None:
                row["facts"] = score
            entry = row
        else:
            row["sample_id"] = "s"
            if score is not None:
                row.update(retention_passed=score[0], retention_total=score[1])
            entry = {"side": "tokenless", "mode": "default", "category": "json", "row": row}
        paths.append(save(tmp_path / f"round-{index}.json", {"rows": [entry]}))

    out = tmp_path / "reports"
    args = [arg for path in paths for arg in (f"--{layer}", str(path))] + ["--out", str(out)]
    known = [score for score in scores if score is not None]
    if len(set(known)) > 1:
        counts = " 与 ".join(f"{passed}/{total}" for passed, total in known)
        with pytest.raises(
            ReportError, match=f"{layer.upper()} 同一测量的重要信息检查计数不一致：{counts}"
        ):
            generate(parser().parse_args(args))
        assert not out.exists()
        out.mkdir()
        targets = [out / name for name in ("tokenless-report_zh.md", "comparison-report_zh.md")]
        for target in targets:
            target.write_bytes(b"previous")
        assert main(args) == 2
        assert "private-payload" not in capsys.readouterr().err
        assert all(target.read_bytes() == b"previous" for target in targets)
    else:
        (merged,) = combine(loader(paths[0]) + loader(paths[1]))
        assert merged.latency_ms == [10, 10]
        assert merged.facts == ((1, 1) if (1, 1) in scores else None)
        documents = generate(parser().parse_args(args))
        assert len(documents) == 2
        for text in documents.values():
            assert ("| 1/1 |" in text) == ((1, 1) in scores)


def test_l2_same_payload_with_distinct_commands_does_not_combine_latencies(tmp_path):
    path = data(tmp_path)["l2"]
    doc = json.loads(path.read_text())
    row = doc["rows"][0]
    row["entry_kind"] = "explicit RTK"
    row["row"]["entry"]["command"] = "git log --oneline"
    other = json.loads(json.dumps(row))
    other["row"]["entry"]["command"] = "git log --format=%s"
    other["row"]["latency_s"] = 1
    doc["rows"].append(other)
    save(path, doc)
    rows = combine(l2(path))
    assert len(rows) == 2
    assert sorted(row.latency_ms for row in rows) == [[10.0], [1000]]


def test_l4_usage_excludes_unselected_instances_and_displays_boundaries(tmp_path):
    from reportgen.l4 import load, usage

    root = data(tmp_path)["l4"]
    arm = root / "out" / "repeat-1" / "arm-b"

    def measured(tokens, requests):
        return {
            "input_tokens": tokens,
            "cache_read_tokens": 0,
            "output_tokens": 1,
            "requests": requests,
        }

    save(
        arm / "report.json",
        {
            "instances": {
                "fixture": measured(100, 1),
                "timeout": measured(0, 0),
                "extra": measured(9000, 90),
            }
        },
    )
    tokens, requests, note = usage(arm, {"fixture", "timeout"})
    assert tokens == 100 and requests == 1 and "已排除：1" in note
    text = report(load(root))
    assert "已排除：1" in text
    assert "官方评分只证明补丁任务结果" in text
    assert "已完成且无补丁（由记录推断）" in text


def test_unregistered_notes_are_visible_as_gaps_without_exposing_text():
    row = alias_rows()[0]
    row.notes = ["private unavailable detail"]
    text = report([row], comparison=True)
    assert "未登记限制说明已隐藏（1条）" in text
    assert row.notes[0] not in text


def test_independent_statistics_do_not_share_mutable_row_state():
    from reportgen.statistics import independent

    source = alias_rows()[0]
    source.notes = ["fixture note"]
    observed = independent([source])[0]
    observed.notes.append("added note")
    assert source.notes == ["fixture note"]


def test_l3_no_entry_preserves_counts_without_polluting_statistics(tmp_path):
    path = data(tmp_path)["l3"]
    doc = json.loads(path.read_text())
    raw = doc["scenarios"][0]
    raw.update(
        tokens_before=100,
        tokenless_rate=0,
        tokenless_gap_reason="private recovery-unavailable detail",
        tokenless_entry_points=[],
    )
    save(path, doc)
    rows = l3(path)
    row = next(row for row in rows if row.side == "tokenless")
    assert row.before == row.after == 100
    assert not row.applicable and row.rate is None
    assert summary([row])["measured"] == 0
    text = report([row])
    assert "100→100" in text and "生产入口不适用或恢复能力不可用" in text
    assert "private recovery-unavailable detail" not in text
    assert not any(line.startswith("| L3 |") for line in comparisons(rows))
    raw.update(tokenless_gap_reason=None, tokenless_entry_points=["PostTool json"])
    save(path, doc)
    applicable = next(row for row in l3(path) if row.side == "tokenless")
    assert applicable.applicable and applicable.rate == 0
    assert summary([applicable])["measured"] == 1


@pytest.mark.parametrize("field", ["started_at", "ended_at"])
@pytest.mark.parametrize("offset", ["+00:60", "-0060", "+00:00:60", "-00:60:00.5"])
def test_l4_invalid_offset_does_not_publish_duration(tmp_path, capsys, field, offset):
    root = tmp_path / "input"
    meta = {
        "instance_ids": ["case-one"],
        "started_at": "2026-12-01T01:45:00Z",
        "ended_at": "2026-12-01T02:00:00Z",
    }
    meta[field] = meta[field].removesuffix("Z") + offset
    save(root / "out/repeat-1/arm-a/run/run_metadata.json", meta)
    out = tmp_path / "reports"

    assert main(["--l4", str(root), "--out", str(out)]) == 2
    assert "L4 时间记录不可解析" in capsys.readouterr().err
    assert not list(out.glob("*.md"))


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("01:45:00+00:00", "02:00:00Z"),
        ("01:45:00z", "02:00:00z"),
        ("07:15:00.125+05:30", "02:00:00.125Z"),
        ("01:45:00-0330", "05:30:00+00:00"),
        ("01:45:00+00:59:59", "02:00:00+00:59:59"),
        ("01:45:00", "02:00:00"),
    ],
)
def test_l4_duration_respects_valid_offsets(tmp_path, start, end):
    root = tmp_path / "input"
    save(
        root / "out/repeat-1/arm-a/run/run_metadata.json",
        {
            "instance_ids": ["case-one"],
            "started_at": f"2026-12-01T{start}",
            "ended_at": f"2026-12-01T{end}",
        },
    )
    args = parser().parse_args(["--l4", str(root), "--out", str(tmp_path / "reports")])
    assert "| 900.000 s |" in generate(args)["tokenless-report_zh.md"]


@pytest.mark.parametrize(
    ("start", "end", "elapsed"),
    [
        ("01:45:00Z", "01:00:00Z", "未测/不适用"),
        ("01:00:00Z", "02:15:00+02:00", "未测/不适用"),
        ("01:00:00.000001Z", "01:00:00Z", "未测/不适用"),
        ("02:00:00+01:00", "01:00:00Z", "0.000 s"),
        ("02:15:00+02:00", "01:00:00Z", "2700.000 s"),
    ],
)
def test_l4_duration_order_preserves_verified_score(tmp_path, start, end, elapsed):
    root = l4_snapshot(tmp_path)
    score_l4_snapshot(root, ["fixture"])
    save(
        root / "out/repeat-1/arm-b/run/run_metadata.json",
        {"started_at": f"2026-12-01T{start}", "ended_at": f"2026-12-01T{end}"},
    )
    args = parser().parse_args(["--l4", str(root), "--out", str(tmp_path / "reports")])
    for text in generate(args).values():
        assert "| 1 | 1 | 1 | 100.0% |" in text
        assert f"| {elapsed} | 官方已评分 |" in text


def test_l4_metadata_identity_survives_relocation(tmp_path):
    import shutil

    from reportgen.l4 import load

    root = data(tmp_path)["l4"]
    save(
        root / "out/repeat-1/arm-b/run/run_metadata.json",
        {"started_at": "2026-01-01T00:00:00+00:00", "instance_ids": ["fixture", "timeout"]},
    )
    moved = tmp_path / "relocated"
    shutil.copytree(root, moved)
    original = load(root)[0]
    relocated = load(moved)[0]
    assert original.sample == relocated.sample
    assert any("运行标识未记录" in note for note in original.notes)
    assert any("原始字节摘要派生" in note for note in original.notes)
    combined = combine([original, relocated])
    assert len(combined) == 1 and combined[0].observations == 2


def test_pseudonyms_cannot_be_recovered_by_plain_sha256():
    from reportgen.privacy import anonymous

    assert anonymous("case-0007") != "样本-" + digest("case-0007")[:12]
    assert anonymous("case-0007") == anonymous("case-0007")


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("score_count", [1, 2])
def test_multiple_l3_runs_attach_only_their_own_scores(tmp_path, reverse, score_count):
    paths, directories, expected = [], [], {}
    for index, score in enumerate((0.75, 0.25)):
        path = data(tmp_path / f"run-{index}")["l3"]
        doc = json.loads(path.read_text())
        doc["summary"] = {"git_sha": f"revision-{index}", "tokenless_mode": "recovery"}
        save(path, doc)
        save(
            path.with_name("lifecycle.json"),
            {
                "tokenless_mode": "recovery",
                "rows": [
                    {
                        "suite": "scenario",
                        "scenario": "fixture",
                        "side": "tokenless",
                        "mode_id": "recovery",
                        "input": {"messages": [{"content": "same input"}]},
                        "output": {"messages": [{"content": "same output"}]},
                    }
                ],
            },
        )
        row = next(row for row in l3(path) if row.side == "tokenless")
        scores = path.parent / "scores"
        unit = {
            "row_id": row.sample,
            "side": row.side,
            "variant": row.mode,
            "original": row.input_hash,
            "compressed": row.output_hash,
        }
        save(scores / "plan.json", {"layer": "l3", "source_run": row.source_run, "units": [unit]})
        save(
            scores / "stats.json",
            {
                "layer": "l3",
                "source_run": row.source_run,
                "rows": [
                    {
                        **unit,
                        "conditions": {
                            "inline": {"missing_pairs": 0, "semantic_retention": {"pooled": score}}
                        },
                    }
                ],
            },
        )
        paths.append(path)
        if index < score_count:
            directories.append(("l3", scores))
        expected[row.source_run] = score if index < score_count else None
    if reverse:
        paths.reverse()
        directories.reverse()
    rows = attach(
        combine(list(itertools.chain.from_iterable(l3(path) for path in paths))), directories
    )
    assert {
        row.source_run: row.semantic.get("inline", {}).get("information_retained")
        for row in rows
        if row.side == "tokenless"
    } == expected
    arguments = list(itertools.chain.from_iterable(("--l3", str(path)) for path in paths))
    for layer, scores in directories:
        arguments.extend(("--llm", f"{layer}={scores}"))
    text = generate(parser().parse_args([*arguments, "--out", str(tmp_path / "generated")]))[
        "tokenless-report_zh.md"
    ]
    assert "75.0%" in text and ("25.0%" in text) is (score_count == 2)
    script = Path(__file__).resolve().parents[1] / "generate_report.py"
    result = subprocess.run(
        [sys.executable, str(script), *arguments, "--out", str(tmp_path / "cli")],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def l4_snapshot(tmp_path, run_id=None):
    root = data(tmp_path)["l4"]
    arm = root / "out/repeat-1/arm-b"
    save(arm / "selection.json", {"instance_ids": ["fixture"], "attempt_complete": True})
    meta = {"started_at": "2026-01-01T00:00:00+00:00", "instance_ids": ["fixture"], "run_count": 1}
    if run_id is not None:
        meta["run_id"] = run_id
    save(arm / "run/run_metadata.json", meta)
    save(arm / "run/preds.json", {"fixture": {"model_patch": "fixture patch"}})
    save(
        arm / "report.json",
        {
            "instances": {
                "fixture": {
                    "input_tokens": 100,
                    "cache_read_tokens": 0,
                    "output_tokens": 1,
                    "requests": 1,
                }
            }
        },
    )
    return root


def score_l4_snapshot(root, resolved):
    arm = root / "out/repeat-1/arm-b"
    evaluation = root / "eval/repeat-1-arm-b"
    save(evaluation / "evaluate/model.run.json", {"resolved_ids": resolved})
    (evaluation / ".eval-complete").write_text(
        digest((arm / "run/preds.json").read_text()) + " run\n"
    )


def test_copied_l4_windows_count_usage_once_and_keep_changed_evidence(tmp_path):
    import shutil

    from reportgen.l4 import load

    root = l4_snapshot(tmp_path / "original")
    copy = tmp_path / "copy"
    shutil.copytree(root, copy)
    for first, second in ((root, copy), (copy, root)):
        rows = combine(load(first) + load(second))
        assert len(rows) == 1 and rows[0].observations == 2
        assert rows[0].task["prompt_tokens"] == 100 and rows[0].task["requests"] == 1
        text = generate(
            parser().parse_args(
                ["--l4", str(first), "--l4", str(second), "--out", str(tmp_path / "generated")]
            )
        )["tokenless-report_zh.md"]
        assert "同一采集窗口被多次导入" in text
    meter = copy / "out/repeat-1/arm-b/report.json"
    doc = json.loads(meter.read_text())
    doc["instances"]["fixture"]["input_tokens"] = 101
    save(meter, doc)
    assert len(combine(load(root) + load(copy))) == 2


@pytest.mark.parametrize("reverse", [False, True])
def test_matching_l4_snapshot_retains_later_verified_score(tmp_path, reverse):
    import shutil

    from reportgen.l4 import load

    before = l4_snapshot(tmp_path / "before", run_id="recorded-run")
    after = tmp_path / "after"
    shutil.copytree(before, after)
    score_l4_snapshot(after, ["fixture"])
    paths = [after, before] if reverse else [before, after]
    rows = combine(load(paths[0]) + load(paths[1]))
    assert len(rows) == 1 and rows[0].observations == 2
    assert rows[0].task["resolved"] == 1 and rows[0].task["status"] == "scored"
    text = generate(
        parser().parse_args(
            ["--l4", str(paths[0]), "--l4", str(paths[1]), "--out", str(tmp_path / "generated")]
        )
    )["tokenless-report_zh.md"]
    assert "官方已评分" in text and "未完成评分不发布解决率" not in text
    assert "| 1 | 1 | 1 | 100.0% |" in text


def test_conflicting_l4_scores_are_not_order_dependent(tmp_path):
    import shutil

    from reportgen.l4 import load

    first = l4_snapshot(tmp_path / "first", run_id="recorded-run")
    second = tmp_path / "second"
    shutil.copytree(first, second)
    score_l4_snapshot(first, ["fixture"])
    score_l4_snapshot(second, [])
    for paths in ((first, second), (second, first)):
        with pytest.raises(ReportError, match="评分.*不一致"):
            combine(load(paths[0]) + load(paths[1]))


def test_l3_source_document_is_fingerprinted_once(tmp_path, monkeypatch):
    from reportgen import loaders

    path = data(tmp_path)["l3"]
    doc = json.loads(path.read_text())
    doc["scenarios"] = [dict(doc["scenarios"][0], scenario=f"case-{index}") for index in range(100)]
    save(path, doc)
    original = json.dumps
    calls = []

    def tracked(value, *args, **kwargs):
        if isinstance(value, dict) and "scenarios" in value:
            calls.append(value)
        return original(value, *args, **kwargs)

    monkeypatch.setattr(loaders.json, "dumps", tracked)
    assert len(l3(path)) == 300
    assert len(calls) == 1


def score_import_fixture(tmp_path, wrong_source=False, empty=False):
    path = data(tmp_path)["l3"]
    save(
        path.with_name("lifecycle.json"),
        {
            "rows": [
                {
                    "suite": "scenario",
                    "scenario": "fixture",
                    "side": "tokenless",
                    "mode_id": "unknown",
                    "input": {"messages": [{"content": "source"}]},
                    "output": {"messages": [{"content": "output"}]},
                }
            ]
        },
    )
    row = next(row for row in l3(path) if row.side == "tokenless")
    source = digest("another run") if wrong_source else row.source_run
    directory = tmp_path / "scores"
    unit = {
        "row_id": row.sample,
        "side": row.side,
        "variant": row.mode,
        "original": row.input_hash,
        "compressed": row.output_hash,
    }
    save(directory / "plan.json", {"layer": "l3", "source_run": source, "units": [unit]})
    save(
        directory / "stats.json",
        {
            "layer": "l3",
            "source_run": source,
            "rows": []
            if empty
            else [
                {
                    **unit,
                    "conditions": {
                        "inline": {"missing_pairs": 0, "semantic_retention": {"pooled": 0.91}}
                    },
                }
            ],
        },
    )
    return path, directory


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("unused_kind", ["different_source", "empty", "different_sample"])
def test_mixed_score_directories_keep_scored_rows_and_directory_limits(
    tmp_path, reverse, unused_kind
):
    import os
    from copy import deepcopy

    path, matching = score_import_fixture(tmp_path)
    document = json.loads(path.read_text())
    first = document["scenarios"][0]
    first["headroom_router_rate"] = 0.3
    other = deepcopy(first)
    other["scenario"] = "other"
    unsupported = deepcopy(first)
    unsupported["scenario"] = "unsupported"
    unsupported["tokenless_entry_points"] = []
    document["scenarios"].extend([other, unsupported])
    save(path, document)
    lifecycle = json.loads(path.with_name("lifecycle.json").read_text())
    for name in ("other", "unsupported"):
        entry = deepcopy(lifecycle["rows"][0])
        entry["scenario"] = name
        lifecycle["rows"].append(entry)
    save(path.with_name("lifecycle.json"), lifecycle)
    loaded = l3(path)
    scored = next(
        row for row in loaded if row.side == "tokenless" and row.sample == "scenario/fixture"
    )
    unscored = next(
        row for row in loaded if row.side == "tokenless" and row.sample == "scenario/other"
    )
    for name in ("plan", "stats"):
        doc = json.loads((matching / f"{name}.json").read_text())
        doc["source_run"] = scored.source_run
        save(matching / f"{name}.json", doc)
        stale = deepcopy(doc)
        unit = (stale["units"] if name == "plan" else stale["rows"])[0]
        unit.update(
            row_id=unscored.sample, original=unscored.input_hash, compressed=unscored.output_hash
        )
        if unused_kind == "different_sample":
            unit["row_id"] = "scenario/not-provided"
        else:
            stale["source_run"] = digest("different source")
        if unused_kind == "empty" and name == "stats":
            stale["rows"] = []
        save(tmp_path / "unused" / f"{name}.json", stale)
    directories = [("l3", matching), ("l3", tmp_path / "unused")]
    if reverse:
        directories.reverse()
    rows = attach(loaded, directories)
    scored = next(
        row for row in rows if row.side == "tokenless" and row.sample == "scenario/fixture"
    )
    assert scored.semantic["inline"]["information_retained"] == 0.91
    assert not any("成绩未发布" in note for note in scored.notes)
    assert not any("显式提供的模型测题证据未绑定" in note for row in rows for note in row.notes)
    if unused_kind == "different_source":
        unscored = next(
            row for row in rows if row.side == "tokenless" and row.sample == "scenario/other"
        )
        assert "模型测题来源运行与本报告不一致；不绑定或发布成绩" in unscored.notes
    script = Path(__file__).resolve().parents[1] / "generate_report.py"
    arguments = [sys.executable, str(script), "--l3", str(path), "--out", str(tmp_path / "cli")]
    for layer, directory in directories:
        arguments.extend(["--llm", f"{layer}={directory}"])
    env = {
        key: value for key, value in os.environ.items() if key in ("PATH", "HOME", "LANG", "TMPDIR")
    }
    env["REPORTGEN_SALT"] = "fixture-only-labels"
    result = subprocess.run(arguments, env=env, text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    unused_index = 1 if reverse else 2
    assert f"L3 模型目录 {unused_index}" in result.stderr
    for name in ("tokenless-report_zh.md", "comparison-report_zh.md"):
        text = (tmp_path / "cli" / name).read_text(encoding="utf-8")
        assert any("91.0%" in line for line in text.splitlines())
        assert not any("91.0%" in line and "成绩未发布" in line for line in text.splitlines())
        assert "显式提供的模型测题证据未绑定" in text
        assert "## 未绑定的模型测题证据" in text
        assert str(tmp_path) not in result.stderr + text


def test_rebinding_scores_clears_previous_import_limits(tmp_path):
    path, scores = score_import_fixture(tmp_path, wrong_source=True)
    rows = attach(l3(path), [("l3", scores)])
    for name in ("plan", "stats"):
        document = json.loads((scores / f"{name}.json").read_text())
        document["source_run"] = rows[0].source_run
        save(scores / f"{name}.json", document)
    rows = attach(rows, [("l3", scores)])
    assert not any("不绑定或发布成绩" in note for row in rows for note in row.notes)
    assert "未绑定的模型测题证据" not in report(rows, comparison=True)


def test_empty_l4_evidence_identifies_input_root_and_arm_without_paths(tmp_path):
    valid = data(tmp_path / "valid")["l4"]
    empty = tmp_path / "private-second-root"
    (empty / "out/repeat-2/arm-c").mkdir(parents=True)
    args = parser().parse_args(
        ["--l4", str(valid), "--l4", str(empty), "--out", str(tmp_path / "cli")]
    )
    with pytest.raises(ReportError) as caught:
        generate(args)
    message = str(caught.value)
    assert "输入 2/运行根 1/repeat-2/arm-c" in message
    assert "采集证据" in message and str(tmp_path) not in message


@pytest.mark.parametrize("empty", [False, True])
def test_unused_score_directory_is_visible_in_cli_and_reports(tmp_path, empty):
    import os

    path, scores = score_import_fixture(tmp_path, wrong_source=True, empty=empty)
    script = Path(__file__).resolve().parents[1] / "generate_report.py"
    outputs = []
    for supplied in (False, True):
        arguments = [
            sys.executable,
            str(script),
            "--l3",
            str(path),
            "--out",
            str(tmp_path / str(supplied)),
        ]
        if supplied:
            arguments.extend(["--llm", f"l3={scores}"])
        env = {
            key: value
            for key, value in os.environ.items()
            if key in ("PATH", "HOME", "LANG", "TMPDIR")
        }
        env["REPORTGEN_SALT"] = "fixture-only-labels"
        result = subprocess.run(arguments, env=env, text=True, capture_output=True)
        assert result.returncode == 0, result.stderr
        assert ("未绑定" in result.stderr) is supplied
        text = (tmp_path / str(supplied) / "tokenless-report_zh.md").read_text()
        assert "91.0%" not in text
        assert ("显式提供的模型测题证据未绑定" in text) is supplied
        assert str(scores) not in result.stderr + text
        outputs.append(text)
    assert outputs[0] != outputs[1]


@pytest.mark.parametrize(
    "plan_source,stats_source",
    [("invalid", "invalid"), (digest("A"), digest("B")), (42, 42), (None, digest("A"))],
)
def test_empty_score_rows_still_validate_directory_provenance(tmp_path, plan_source, stats_source):
    path, scores = score_import_fixture(tmp_path, empty=True)
    for name, source in (("plan", plan_source), ("stats", stats_source)):
        doc = json.loads((scores / f"{name}.json").read_text())
        doc["source_run"] = source
        save(scores / f"{name}.json", doc)
    with pytest.raises(ReportError, match="source_run"):
        attach(l3(path), [("l3", scores)])
    script = Path(__file__).resolve().parents[1] / "generate_report.py"
    result = subprocess.run(
        [
            sys.executable,
            str(script),
            "--l3",
            str(path),
            "--llm",
            f"l3={scores}",
            "--out",
            str(tmp_path / "cli"),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2 and "source_run" in result.stderr


def test_missing_prediction_files_are_not_observed_zero(tmp_path):
    from reportgen.l4 import load

    root = tmp_path / "empty-arm"
    arm = root / "out/repeat-1/arm-b"
    arm.mkdir(parents=True)
    (arm / "notes.txt").write_text("unrelated")
    with pytest.raises(ReportError, match="采集证据"):
        load(root)
    save(arm / "selection.json", {"instance_ids": ["fixture"], "attempt_complete": False})
    rows = load(root)
    assert rows[0].task["submitted"] is None
    assert rows[0].task["status"] == "unscored"
    assert "未知" in report(rows) and "None" not in report(rows)


@pytest.mark.parametrize(
    "ended_at",
    [
        True,
        "   ",
        "not-a-time",
        "2026-12-01",
        "2026-02-30T00:00:00Z",
        "2026-12-01T01:45:00+00:60",
    ],
)
def test_l4_invalid_end_time_cannot_establish_completion(tmp_path, ended_at):
    from reportgen.l4 import load

    arm = tmp_path / "out/repeat-1/arm-b"
    save(arm / "run/run_metadata.json", {"instance_ids": ["fixture"], "ended_at": ended_at})
    row = load(tmp_path)[0]
    assert row.task["selected"] == 1
    assert row.task["submitted"] is None and row.task["resolved"] is None
    assert row.task["status"] == "unscored"


def test_l4_attempt_complete_only_applies_to_selection(tmp_path):
    from reportgen.l4 import load

    arm = tmp_path / "out/repeat-1/arm-b"
    manifest = {"instance_ids": ["fixture"], "attempt_complete": True}
    save(arm / "run/run_metadata.json", manifest)
    assert load(tmp_path)[0].task["status"] == "unscored"
    save(arm / "selection.json", manifest)
    assert load(tmp_path)[0].task["status"] == "completed_no_predictions"


def test_l4_metadata_completion_yields_to_a_new_selection(tmp_path):
    from reportgen.l4 import load

    arm = tmp_path / "out/repeat-1/arm-b"
    save(
        arm / "run/run_metadata.json",
        {"instance_ids": ["fixture"], "ended_at": "2026-12-01T00:00:00.123456789Z"},
    )
    row = load(tmp_path)[0]
    assert row.task["status"] == "completed_no_predictions"
    assert row.task["submitted"] == row.task["resolved"] == 0

    save(arm / "selection.json", {"instance_ids": ["retry"], "attempt_complete": False})
    assert load(tmp_path)[0].task["status"] == "unscored"


def test_l4_completion_rules_agree_with_the_standalone_collector():
    import runpy

    from reportgen.l4 import valid_end_time

    benchmark = Path(__file__).resolve().parents[2]
    script = benchmark / "l4-end-to-end/assets/scripts/analyze_solve_rate.py"
    collector = runpy.run_path(str(script))["valid_end_time"]
    for value, expected in [
        ("2026-12-01T00:00:00Z", True),
        ("2026-12-01T00:00:00.123456789Z", True),
        ("2026-12-01t00:00:00z", True),
        ("2026-12-01 00:00:00-07:30", True),
        ("2026-12-01T00:00:00+00:60", False),
        ("2026-12-01T00:00:00-24:00", False),
        ("20261201T000000Z", False),
        ("2026-12-01T24:00:00Z", False),
    ]:
        assert valid_end_time(value) is collector(value) is expected, value


@pytest.mark.parametrize("ended_at", [True, "bad", "2026-12-01T01:45:00+00:60"])
def test_l4_invalid_duration_cannot_publish_a_score(tmp_path, ended_at):
    from reportgen.l4 import load

    save(
        tmp_path / "out/repeat-1/arm-b/run/run_metadata.json",
        {"instance_ids": ["fixture"], "started_at": "2026-12-01T00:00:00Z", "ended_at": ended_at},
    )
    with pytest.raises(ReportError, match="时间记录不可解析"):
        load(tmp_path)


def test_explicit_null_run_id_uses_recorded_id(tmp_path):
    from reportgen.l4 import load

    root = l4_snapshot(tmp_path, run_id="recorded")
    metadata = root / "out/repeat-1/arm-b/run/run_metadata.json"
    save(metadata, {"run_id": None, "id": "recorded"})
    assert load(root)[0].source_run == digest("recorded")
    assert not any("运行标识未记录" in note for note in load(root)[0].notes)


def save(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def data(tmp):
    files = {}
    files["l1"] = save(
        tmp / "l1.json",
        {
            "set": "synthetic",
            "rows": [
                {
                    "case": {
                        "id": "fixture",
                        "domain": "json",
                        "mode": "direct-default",
                        "input": "original",
                    },
                    "output": "short",
                    "tokens_before": 10,
                    "tokens_after": 5,
                    "disposition": "compressed",
                    "latency_s": 0.01,
                }
            ],
        },
    )
    files["l2"] = save(
        tmp / "l2.json",
        {
            "rows": [
                {
                    "side": "tokenless",
                    "mode": "default",
                    "category": "json",
                    "row": {
                        "sample_id": "fixture",
                        "input": "original",
                        "output": "short",
                        "tokens_before": 10,
                        "tokens_after": 5,
                        "latency_s": 0.01,
                        "entry": {"post_tool": {"disposition": "applied"}},
                    },
                }
            ]
        },
    )
    files["l3"] = save(
        tmp / "l3" / "report.json",
        {
            "scenarios": [
                {
                    "suite": "scenario",
                    "scenario": "fixture",
                    "content_type": "json",
                    "tokens_before": 10,
                    "tokenless_rate": 0.5,
                    "tokenless_ms": 1,
                    "tokenless_retention": [1, 1],
                    "tokenless_entry_points": ["PostTool json"],
                }
            ]
        },
    )
    files["l4"] = tmp / "l4"
    save(
        files["l4"] / "out" / "repeat-1" / "arm-b" / "selection.json",
        {"instance_ids": ["fixture", "timeout"], "attempt_complete": True},
    )
    return files


SUBSETS = [
    subset
    for size in range(1, 5)
    for subset in itertools.combinations(("l1", "l2", "l3", "l4"), size)
]


@pytest.mark.parametrize("layers", SUBSETS)
def test_every_nonempty_layer_subset_generates_both_reports(tmp_path, layers):
    inputs = data(tmp_path)
    arguments = list(
        itertools.chain.from_iterable(("--" + layer, str(inputs[layer])) for layer in layers)
    )
    args = parser().parse_args([*arguments, "--out", str(tmp_path / "output")])
    documents = generate(args)
    assert set(documents) == {"tokenless-report_zh.md", "comparison-report_zh.md"}
    for text in documents.values():
        assert "名词速查" in text
        for layer in ("l1", "l2", "l3", "l4"):
            section = text.split(f"## {layer.upper()} 测试数据", 1)[1].split("\n## ", 1)[0]
            assert ("未运行或未提供" in section) is (layer not in layers)
        check_output(text)
    standalone = documents["tokenless-report_zh.md"].split("## L1 测试数据", 1)[1]
    assert "| Headroom |" not in standalone


def test_l4_zero_prediction_tasks_stay_in_denominator(tmp_path):
    inputs = data(tmp_path)
    args = parser().parse_args(["--l4", str(inputs["l4"]), "--out", str(tmp_path / "out")])
    text = generate(args)["tokenless-report_zh.md"]
    assert "| 2 | 0 | 0 | 0.0% |" in text
    assert "计量不完整" in text


@pytest.mark.parametrize(
    ("capture", "display"),
    [
        ({}, "未记录"),
        ({"changed_results": 0}, "0"),
        ({"changed_results": 0, "unpaired_tool_results": 2}, "0（另有 2 条未配对）"),
    ],
)
def test_l4_reports_distinguish_unpaired_tool_results(tmp_path, capture, display):
    root = data(tmp_path)["l4"]
    save(root / "out/repeat-1/arm-b/tool-results.json", capture)
    args = parser().parse_args(["--l4", str(root), "--out", str(tmp_path / "out")])
    for text in generate(args).values():
        assert f"| 模型测题未运行 | {display} |" in text


def test_l4_scoring_binds_to_current_predictions_and_keeps_timeout(tmp_path):
    inputs = data(tmp_path)
    root = inputs["l4"]
    arm = root / "out" / "repeat-1" / "arm-b"
    predictions = save(arm / "run" / "preds.json", {"fixture": {"model_patch": "fixture patch"}})
    evaluation = root / "eval" / "repeat-1-arm-b"
    save(evaluation / "evaluate" / "model.run.json", {"resolved_ids": ["fixture"]})
    (evaluation / ".eval-complete").write_text(digest(predictions.read_text()) + " run\n")
    args = parser().parse_args(["--l4", str(root), "--out", str(tmp_path / "output")])
    assert "| 2 | 1 | 1 | 50.0% |" in generate(args)["tokenless-report_zh.md"]
    save(
        arm / "run/run_metadata.json",
        {"started_at": "2026-12-01T00:00:00Z", "ended_at": "20261201T004500Z"},
    )
    assert "| 2 | 1 | 1 | 50.0% |" in generate(args)["tokenless-report_zh.md"]
    predictions.write_text("{}")
    (arm / "selection.json").write_text(
        '{"instance_ids":["fixture","timeout"],"attempt_complete":false}'
    )
    assert "| 2 | 0 | 未评分 |" in generate(args)["tokenless-report_zh.md"]


def test_l4_legacy_duration_does_not_establish_completion(tmp_path):
    from reportgen.l4 import load

    arm = tmp_path / "out/repeat-1/arm-b"
    save(
        arm / "run/run_metadata.json",
        {
            "instance_ids": ["fixture"],
            "started_at": "2026-12-01T00:00:00Z",
            "ended_at": "20261201T004500Z",
        },
    )
    row = load(tmp_path)[0]
    assert row.task["duration_s"] == 2700
    assert row.task["submitted"] is None and row.task["status"] == "unscored"


def test_malformed_l4_usage_is_not_fabricated_zero(tmp_path):
    inputs = data(tmp_path)
    arm = inputs["l4"] / "out" / "repeat-1" / "arm-b"
    save(
        arm / "report.json",
        {
            "instances": {
                "fixture": {
                    "input_tokens": None,
                    "cache_read_tokens": 0,
                    "output_tokens": 1,
                    "requests": 1,
                }
            }
        },
    )
    args = parser().parse_args(["--l4", str(inputs["l4"]), "--out", str(tmp_path / "output")])
    assert "计量不完整" in generate(args)["tokenless-report_zh.md"]


def test_input_label_and_arbitrary_mechanism_are_not_public(tmp_path):
    address = ".".join(map(str, (10, 23, 45, 67)))
    inputs = data(tmp_path)
    doc = json.loads(inputs["l1"].read_text())
    row = doc["rows"][0]
    row["case"]["id"] = "fixture-account:" + address
    row["mechanism"] = "credential = " + "sk-" + "a" * 24
    row["case"]["input"] += " private employee value"
    save(inputs["l1"], doc)
    args = parser().parse_args(["--l1", str(inputs["l1"]), "--out", str(tmp_path / "output")])
    text = generate(args)["tokenless-report_zh.md"]
    assert address not in text and row["mechanism"] not in text
    assert "private employee value" not in text
    assert "样本-" in text


def test_output_gate_precedes_any_write(tmp_path):
    inputs = data(tmp_path)
    output = tmp_path / "output"
    args = parser().parse_args(
        ["--l1", str(inputs["l1"]), "--out", str(output), "--forbid", "Tokenless"]
    )
    with pytest.raises(ReportError, match="禁止公开"):
        generate(args)
    assert not output.exists()


def test_negative_zero_bool_or_missing_tokens_do_not_become_valid(tmp_path):
    rows = []
    for value in (None, -1, True, "10"):
        path = save(
            tmp_path / "l1.json",
            {
                "rows": [
                    {
                        "case": {"id": "fixture", "input": "value"},
                        "output": "v",
                        "tokens_before": value,
                        "tokens_after": 0,
                    }
                ]
            },
        )
        row = l1(path)[0]
        assert row.rate is None
        rows.append(row)
    assert all(row.before is None for row in rows)


def test_unknown_fact_denominator_not_perfect_score(tmp_path):
    path = data(tmp_path)["l2"]
    doc = json.loads(path.read_text())
    doc["rows"][0]["row"].update(retention_passed=0, retention_total=0)
    save(path, doc)
    assert l2(path)[0].facts is None


def test_semantic_hash_binding_prevents_borrowing_scores(tmp_path):
    row = l1(data(tmp_path)["l1"])[0]
    directory = tmp_path / "llm"
    save(
        directory / "plan.json",
        {
            "layer": "l1",
            "units": [
                {
                    "row_id": "synthetic/fixture",
                    "side": "tokenless",
                    "variant": "direct-default",
                    "original": digest("different input"),
                }
            ],
        },
    )
    save(
        directory / "stats.json",
        {
            "layer": "l1",
            "rows": [
                {
                    "row_id": "synthetic/fixture",
                    "side": "tokenless",
                    "variant": "direct-default",
                    "conditions": {"inline": {"missing_pairs": 0}},
                }
            ],
        },
    )
    attach([row], [("l1", directory)])
    assert not row.semantic


def test_repeat_timing_does_not_increase_independent_samples():
    row = Row(
        "l1",
        "tokenless",
        "default",
        "fixture",
        "json",
        10,
        5,
        input_hash=digest("original"),
        output_hash=digest("short"),
        latency_ms=[1],
    )
    copy = Row(
        "l1",
        "tokenless",
        "default",
        "fixture",
        "json",
        10,
        5,
        input_hash=digest("original"),
        output_hash=digest("short"),
        latency_ms=[2],
    )
    merged = combine([row, copy])
    assert len(merged) == 1 and merged[0].observations == 2
    changed = Row(
        "l1",
        "tokenless",
        "default",
        "fixture",
        "json",
        10,
        4,
        input_hash=digest("original"),
        output_hash=digest("other"),
    )
    combined = combine([row, changed])
    assert all(len(item.output_hashes) == 2 for item in combined)
    assert "同输入输出不一致" in report(combined)


def test_missing_or_empty_inputs_fail_without_output(tmp_path):
    args = parser().parse_args(["--out", str(tmp_path / "output")])
    with pytest.raises(ReportError, match="至少"):
        generate(args)
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("changed", [False, True])
def test_matching_semantic_output_required(tmp_path, changed):
    row = l1(data(tmp_path)["l1"])[0]
    directory = tmp_path / "llm-valid"
    save(
        directory / "plan.json",
        {
            "layer": "l1",
            "units": [
                {
                    "row_id": "synthetic/fixture",
                    "side": "tokenless",
                    "variant": "direct-default",
                    "original": row.input_hash,
                    "compressed": digest("other") if changed else row.output_hash,
                }
            ],
        },
    )
    score = {
        "row_id": "synthetic/fixture",
        "side": "tokenless",
        "variant": "direct-default",
        "conditions": {
            "inline": {
                "missing_pairs": 0,
                "semantic_retention": {"pooled": 0.8},
                "task_retention": {"pooled": 0.5},
            }
        },
    }
    save(directory / "stats.json", {"layer": "l1", "rows": [score]})
    attach([row], [("l1", directory)])
    assert bool(row.semantic) is not changed
    if not changed:
        assert row.semantic["inline"]["information_retained"] == 0.8


def test_script_runs_outside_its_source_directory(tmp_path):
    inputs = data(tmp_path)
    script = Path(__file__).resolve().parents[1] / "generate_report.py"
    result = subprocess.run(
        [
            sys.executable,
            str(script),
            "--l1",
            str(inputs["l1"]),
            "--out",
            str(tmp_path / "output"),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "output" / "tokenless-report_zh.md").is_file()


def test_l3_pure_stage_does_not_borrow_router_scores_or_timing(tmp_path):
    path = data(tmp_path)["l3"]
    doc = json.loads(path.read_text())
    doc["scenarios"][0].update(
        headroom_router_rate=0.5, headroom_pure_rate=0.4, headroom_retention=[2, 3], headroom_ms=7
    )
    save(path, doc)
    rows = l3(path)
    router = next(row for row in rows if row.mode == "router")
    pure = next(row for row in rows if row.mode == "pure_stage")
    assert router.facts == (2, 3) and router.latency_ms == [7]
    assert pure.facts is None and pure.latency_ms == []
    assert "不借用内容分派流程成绩" in report([pure], comparison=True)


def alias_rows(side="headroom", mode="router"):
    return [
        Row(
            "l2",
            side,
            mode,
            name,
            "code",
            100,
            60,
            input_hash=digest("same bytes"),
            output_hash=digest("same result"),
            latency_ms=[index + 1],
        )
        for index, name in enumerate(
            ("static_code_diff", "static_code_diff_aggressive", "static_code_diff_smart")
        )
    ]


def test_same_input_aliases_preserve_rows_but_count_once():
    rows = combine(alias_rows())
    assert len(rows) == 3
    result = summary(rows)
    assert result["measured"] == 1 and result["weighted"] == 0.4
    assert result["rates"]["ci95"] is None
    assert result["latency_ms"]["median"] == 2


def test_aliases_with_different_outputs_are_not_stable_observations():
    rows = alias_rows()
    rows[1].output_hash = digest("changed result")
    assert summary(combine(rows))["measured"] == 0


def test_different_processing_conditions_remain_separate():
    rows = alias_rows("tokenless", "default")
    rows[1].processing_condition = "explicit-condition"
    rows[2].mode = "no-stash"
    assert summary(combine(rows))["measured"] == 3


def test_aliases_do_not_inflate_paired_sample_count():
    rows = combine(alias_rows() + alias_rows("tokenless", "default"))
    table = comparisons(rows)
    cells = [line.split(" | ") for line in table if line.startswith("| L2 |")]
    assert len(cells) == 1 and cells[0][3] == "1"
    header = next(line for line in table if line.startswith("| 层 |"))
    columns = [cell.strip(" |") for cell in header.split(" | ")]
    assert cells[0][columns.index("差值95%估计范围")].startswith("样本不足")


def test_paired_totals_skip_per_side_summaries(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        Row(
            "l2",
            side,
            mode,
            str(i),
            "code",
            before,
            after,
            input_hash=digest(str(i)),
            output_hash=digest(str(after)),
            latency_ms=[i + 1],
        )
        for i, (before, left, right) in enumerate([(100, 10, 50), (300, 210, 180)])
        for side, mode, after in [("tokenless", "default", left), ("headroom", "router", right)]
    ]
    # An unpaired input must not contribute to either weighted rate.
    rows.append(Row("l2", "tokenless", "default", "extra", "code", 700, 0, digest("extra")))

    def unexpected_summary(_rows: list[Row]) -> None:
        pytest.fail("The paired table only needs the distribution of differences")

    monkeypatch.setattr("reportgen.render.summary", unexpected_summary)
    line = next(line for line in comparisons(rows) if line.startswith("| L2 |"))
    assert line.split(" | ")[3:8] == ["2", "45.0%", "42.5%", "15.000", "[-10.0, 40.0]"]


@pytest.mark.parametrize(
    "basis, explanation",
    [
        ("production entry: runtime in-process + rtk wrapped-minus-raw", "含运行时仲裁"),
        ("worker-internal", "不含进程启动、管道传输或JSON封装"),
        ("in-process", "进程内调用计时"),
        ("unknown private value", "具体计时范围未记录或无法识别"),
    ],
)
def test_latency_basis_is_explained_without_publishing_free_text(tmp_path, basis, explanation):
    path = data(tmp_path)["l2"]
    doc = json.loads(path.read_text())
    doc["rows"][0]["row"]["latency_basis"] = basis
    save(path, doc)
    text = report(l2(path))
    assert explanation in text
    assert "unknown private value" not in text


@pytest.mark.parametrize("conflict", [True, False])
@pytest.mark.parametrize("unscored_first", [False, True], ids=["scored-only", "unscored-first"])
def test_repeated_evaluation_compares_task_verdicts(tmp_path, conflict, unscored_first):
    import shutil

    first = l4_snapshot(tmp_path / "first", run_id="shared-run")
    arm = first / "out/repeat-1/arm-b"
    ids = ["fixture", "task-two", "task-three"]
    save(arm / "selection.json", {"instance_ids": ids, "attempt_complete": True})
    save(arm / "run/preds.json", {key: {"model_patch": "patch"} for key in ids})
    second = tmp_path / "second"
    shutil.copytree(first, second)
    inputs = []
    if unscored_first:
        unscored = tmp_path / "unscored"
        shutil.copytree(first, unscored)
        inputs = ["--l4", str(unscored)]
    score_l4_snapshot(first, ids[:2])
    score_l4_snapshot(second, ids[1:] if conflict else list(reversed(ids[:2])))

    for left, right in ((first, second), (second, first)):
        options = parser().parse_args(
            [*inputs, "--l4", str(left), "--l4", str(right), "--out", str(tmp_path / "published")]
        )
        if conflict:
            with pytest.raises(ReportError, match="评分.*不一致") as error:
                generate(options)
            assert all(task_id not in str(error.value) for task_id in ids)
        else:
            documents = generate(options)
            assert "66.7%" in documents["tokenless-report_zh.md"]
            assert all("task-two" not in text for text in documents.values())


@pytest.mark.parametrize(
    "blocked_name, existing_name",
    [
        ("comparison-report_zh.md", "tokenless-report_zh.md"),
        ("tokenless-report_zh.md", "comparison-report_zh.md"),
    ],
)
def test_directory_output_destination_preserves_existing_report(
    tmp_path, blocked_name, existing_name
):
    l1_file = data(tmp_path)["l1"]
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    existing = out_dir / existing_name
    existing.write_text("previous report\n", encoding="utf-8")
    blocked = out_dir / blocked_name
    blocked.mkdir()

    script = Path(__file__).resolve().parents[1] / "generate_report.py"
    result = subprocess.run(
        [sys.executable, str(script), "--l1", str(l1_file), "--out", str(out_dir)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "目录" in result.stderr
    assert str(out_dir) not in result.stderr
    assert existing.read_text(encoding="utf-8") == "previous report\n"
    assert blocked.is_dir()
    assert not list(out_dir.glob(".report-*"))

    args = parser().parse_args(["--l1", str(l1_file), "--out", str(out_dir)])
    with pytest.raises(ReportError, match="目录"):
        generate(args)
    assert existing.read_text(encoding="utf-8") == "previous report\n"


def test_out_path_as_existing_file_fails_without_modifying_file(tmp_path):
    l1_file = data(tmp_path)["l1"]
    out_file = tmp_path / "not-a-dir"
    out_file.write_text("keep existing content\n", encoding="utf-8")
    args = parser().parse_args(["--l1", str(l1_file), "--out", str(out_file)])
    with pytest.raises(ReportError, match="目录"):
        generate(args)
    assert out_file.read_text(encoding="utf-8") == "keep existing content\n"


@pytest.mark.parametrize("had_previous", [True, False])
def test_replace_failure_rolls_back_first_report(tmp_path, monkeypatch, had_previous):
    from reportgen import __main__ as report_main

    l1_file = data(tmp_path)["l1"]
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    first = out_dir / "tokenless-report_zh.md"
    second = out_dir / "comparison-report_zh.md"
    if had_previous:
        first.write_text("previous report\n", encoding="utf-8")

    real_replace = os.replace

    def fail_on_second(src, dst):
        if Path(dst) == second:
            raise IsADirectoryError("simulated concurrent destination failure")
        return real_replace(src, dst)

    monkeypatch.setattr(report_main, "_replace", fail_on_second)
    args = parser().parse_args(["--l1", str(l1_file), "--out", str(out_dir)])
    with pytest.raises(IsADirectoryError):
        generate(args)

    if had_previous:
        assert first.read_text(encoding="utf-8") == "previous report\n"
    else:
        assert not first.exists()
    assert not second.exists()
    assert not list(out_dir.glob(".report-*"))


@pytest.mark.parametrize("verbose", [False, True])
def test_file_rollback_failure_preserves_recovery_backup_and_warns(
    tmp_path, monkeypatch, capsys, verbose
):
    from reportgen import __main__ as report_main

    l1_file = data(tmp_path)["l1"]
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    first = out_dir / "tokenless-report_zh.md"
    second = out_dir / "comparison-report_zh.md"
    first.write_text("previous report\n", encoding="utf-8")

    real_replace = os.replace
    replaced_first = False

    def fail_second_and_rollback(src, dst):
        nonlocal replaced_first
        dst_path = Path(dst)
        if dst_path == second:
            raise IsADirectoryError("simulated concurrent destination failure")
        if dst_path == first and replaced_first:
            raise PermissionError("simulated rollback failure")
        if dst_path == first:
            replaced_first = True
        return real_replace(src, dst)

    monkeypatch.setattr(report_main, "_replace", fail_second_and_rollback)
    argv = ["--l1", str(l1_file), "--out", str(out_dir)]
    if verbose:
        argv.append("--verbose")
    args = parser().parse_args(argv)
    with pytest.raises(IsADirectoryError):
        generate(args)

    stderr = capsys.readouterr().err
    assert "部分报告回滚失败" in stderr
    if verbose:
        assert str(out_dir) in stderr
    else:
        assert str(out_dir) not in stderr
    recoveries = list(out_dir.glob(".report-recovery-tokenless-report_zh.md-*"))
    assert len(recoveries) == 1
    assert recoveries[0].read_text(encoding="utf-8") == "previous report\n"
    if verbose:
        assert str(recoveries[0]) in stderr
    assert not list(out_dir.glob(".report-backup-*"))


def test_repeated_rollback_failure_preserves_earlier_recovery_copy(tmp_path, monkeypatch, capsys):
    from reportgen import __main__ as report_main

    l1_first = data(tmp_path)["l1"]
    other_doc = json.loads(l1_first.read_text(encoding="utf-8"))
    other_doc["rows"][0]["tokens_before"] = 20
    other_doc["rows"][0]["tokens_after"] = 4
    l1_second = save(tmp_path / "l1-second.json", other_doc)

    out_dir = tmp_path / "output"
    out_dir.mkdir()
    first = out_dir / "tokenless-report_zh.md"
    second = out_dir / "comparison-report_zh.md"
    first.write_text("previous report\n", encoding="utf-8")

    real_replace = os.replace
    for l1_file in (l1_first, l1_second):
        replaced_first = False

        def fail_second_and_rollback(src, dst):
            nonlocal replaced_first
            dst_path = Path(dst)
            if dst_path == second:
                raise IsADirectoryError("simulated concurrent destination failure")
            if dst_path == first and replaced_first:
                raise PermissionError("simulated rollback failure")
            if dst_path == first:
                replaced_first = True
            return real_replace(src, dst)

        monkeypatch.setattr(report_main, "_replace", fail_second_and_rollback)
        args = parser().parse_args(["--l1", str(l1_file), "--out", str(out_dir)])
        with pytest.raises(IsADirectoryError):
            generate(args)
        assert "部分报告回滚失败" in capsys.readouterr().err

    recoveries = list(out_dir.glob(".report-recovery-tokenless-report_zh.md-*"))
    assert len(recoveries) == 2
    contents = {path.read_text(encoding="utf-8") for path in recoveries}
    assert "previous report\n" in contents
    assert not list(out_dir.glob(".report-backup-*"))


@pytest.mark.parametrize("had_previous", [True, False])
@pytest.mark.parametrize("overlap_stage", ["before_second_replace", "during_rollback_identity"])
def test_overlapping_writer_reports_survive_failed_rollback(
    tmp_path, monkeypatch, capsys, had_previous, overlap_stage
):
    from reportgen import __main__ as report_main

    l1_a = data(tmp_path)["l1"]
    other_doc = json.loads(l1_a.read_text(encoding="utf-8"))
    other_doc["rows"][0]["tokens_before"] = 20
    other_doc["rows"][0]["tokens_after"] = 4
    l1_b = save(tmp_path / "l1-other.json", other_doc)

    expected_dir = tmp_path / "expected-b"
    script = Path(__file__).resolve().parents[1] / "generate_report.py"
    run_env = {**os.environ, "REPORTGEN_SALT": "overlap-fixture"}
    expected_run = subprocess.run(
        [sys.executable, str(script), "--l1", str(l1_b), "--out", str(expected_dir)],
        env=run_env,
        capture_output=True,
        text=True,
    )
    assert expected_run.returncode == 0, expected_run.stderr
    expected_first = (expected_dir / "tokenless-report_zh.md").read_text(encoding="utf-8")
    expected_second = (expected_dir / "comparison-report_zh.md").read_text(encoding="utf-8")

    out_dir = tmp_path / "output"
    out_dir.mkdir()
    first = out_dir / "tokenless-report_zh.md"
    second = out_dir / "comparison-report_zh.md"
    if had_previous:
        first.write_text("previous report\n", encoding="utf-8")

    real_replace = os.replace
    real_identity = report_main._file_identity
    writer_b = None

    def launch_writer_b():
        nonlocal writer_b
        writer_b = subprocess.Popen(
            [sys.executable, str(script), "--l1", str(l1_b), "--out", str(out_dir)],
            env=run_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            writer_b.wait(timeout=0.4)
        except subprocess.TimeoutExpired:
            pass
        assert writer_b.poll() is None

    def fail_on_second(src, dst):
        if Path(dst) == second:
            if overlap_stage == "before_second_replace":
                launch_writer_b()
            raise IsADirectoryError("simulated concurrent destination failure")
        return real_replace(src, dst)

    def interleave_on_rollback_identity(path):
        identity = real_identity(path)
        if Path(path) == first and writer_b is None:
            launch_writer_b()
        return identity

    monkeypatch.setattr(report_main, "_replace", fail_on_second)
    if overlap_stage == "during_rollback_identity":
        monkeypatch.setattr(report_main, "_file_identity", interleave_on_rollback_identity)

    args = parser().parse_args(["--l1", str(l1_a), "--out", str(out_dir)])
    try:
        with pytest.raises(IsADirectoryError):
            generate(args)
        assert writer_b is not None
        _, stderr_b = writer_b.communicate(timeout=30)
        assert writer_b.returncode == 0, stderr_b
    finally:
        if writer_b is not None and writer_b.poll() is None:
            writer_b.kill()
            writer_b.wait(timeout=5)

    assert capsys.readouterr().err == ""
    assert expected_first != "previous report\n"
    assert first.read_text(encoding="utf-8") == expected_first
    assert second.read_text(encoding="utf-8") == expected_second
    assert not list(out_dir.glob(".report-*"))
    assert not (out_dir / ".reportgen.lock").exists()


@pytest.mark.parametrize("had_previous", [True, False])
def test_overlapping_writers_share_lock_across_distinct_temp_dirs(
    tmp_path, monkeypatch, capsys, had_previous
):
    import tempfile

    from reportgen import __main__ as report_main

    l1_a = data(tmp_path)["l1"]
    other_doc = json.loads(l1_a.read_text(encoding="utf-8"))
    other_doc["rows"][0]["tokens_before"] = 20
    other_doc["rows"][0]["tokens_after"] = 4
    l1_b = save(tmp_path / "l1-other.json", other_doc)

    temp_a = tmp_path / "temp-a"
    temp_b = tmp_path / "temp-b"
    temp_a.mkdir()
    temp_b.mkdir()
    for var in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(var, str(temp_a))
    monkeypatch.setattr(tempfile, "tempdir", None)

    expected_dir = tmp_path / "expected-b"
    script = Path(__file__).resolve().parents[1] / "generate_report.py"
    env_b = {
        **os.environ,
        "REPORTGEN_SALT": "overlap-fixture",
        "TMPDIR": str(temp_b),
        "TEMP": str(temp_b),
        "TMP": str(temp_b),
    }
    expected_run = subprocess.run(
        [sys.executable, str(script), "--l1", str(l1_b), "--out", str(expected_dir)],
        env=env_b,
        capture_output=True,
        text=True,
    )
    assert expected_run.returncode == 0, expected_run.stderr
    expected_first = (expected_dir / "tokenless-report_zh.md").read_text(encoding="utf-8")
    expected_second = (expected_dir / "comparison-report_zh.md").read_text(encoding="utf-8")

    out_dir = tmp_path / "output"
    out_dir.mkdir()
    first = out_dir / "tokenless-report_zh.md"
    second = out_dir / "comparison-report_zh.md"
    if had_previous:
        first.write_text("previous report\n", encoding="utf-8")

    real_replace = os.replace
    real_identity = report_main._file_identity
    writer_b = None

    def fail_on_second(src, dst):
        if Path(dst) == second:
            raise IsADirectoryError("simulated concurrent destination failure")
        return real_replace(src, dst)

    def interleave_on_rollback_identity(path):
        nonlocal writer_b
        identity = real_identity(path)
        if Path(path) == first and writer_b is None:
            writer_b = subprocess.Popen(
                [sys.executable, str(script), "--l1", str(l1_b), "--out", str(out_dir)],
                env=env_b,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                writer_b.wait(timeout=0.4)
            except subprocess.TimeoutExpired:
                pass
            assert writer_b.poll() is None
        return identity

    monkeypatch.setattr(report_main, "_replace", fail_on_second)
    monkeypatch.setattr(report_main, "_file_identity", interleave_on_rollback_identity)

    args = parser().parse_args(["--l1", str(l1_a), "--out", str(out_dir)])
    try:
        with pytest.raises(IsADirectoryError):
            generate(args)
        assert writer_b is not None
        _, stderr_b = writer_b.communicate(timeout=30)
        assert writer_b.returncode == 0, stderr_b
    finally:
        if writer_b is not None and writer_b.poll() is None:
            writer_b.kill()
            writer_b.wait(timeout=5)

    assert capsys.readouterr().err == ""
    assert first.read_text(encoding="utf-8") == expected_first
    assert second.read_text(encoding="utf-8") == expected_second
    assert not list(out_dir.glob(".report-*"))
    assert not (out_dir / ".reportgen.lock").exists()
    assert not list(temp_a.iterdir())
    assert not list(temp_b.iterdir())


def test_msvcrt_lock_branch_shares_lock_across_distinct_temp_dirs(tmp_path, monkeypatch):
    import errno
    import tempfile
    import types

    from reportgen import __main__ as report_main

    out_dir = tmp_path / "output"
    temp_a = tmp_path / "temp-a"
    temp_b = tmp_path / "temp-b"
    out_dir.mkdir()
    temp_a.mkdir()
    temp_b.mkdir()
    for var in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(var, str(temp_a))
    monkeypatch.setattr(tempfile, "tempdir", None)

    if report_main.msvcrt is None:
        real_fcntl = report_main.fcntl
        assert real_fcntl is not None

        def standin_locking(fd, mode, _nbytes):
            if mode == 1:
                try:
                    real_fcntl.flock(fd, real_fcntl.LOCK_EX | real_fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise OSError(errno.EACCES, "locked") from error
            else:
                real_fcntl.flock(fd, real_fcntl.LOCK_UN)

        monkeypatch.setattr(report_main, "fcntl", None)
        monkeypatch.setattr(
            report_main,
            "msvcrt",
            types.SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=standin_locking),
        )

    reporting_root = Path(__file__).resolve().parents[1]
    child_code = (
        "import errno, sys, types; from pathlib import Path\n"
        f"sys.path.insert(0, {str(reporting_root)!r})\n"
        "from reportgen import __main__ as rm\n"
        "if rm.msvcrt is None:\n"
        "    rf = rm.fcntl\n"
        "    def locking(fd, mode, _n):\n"
        "        if mode == 1:\n"
        "            try:\n"
        "                rf.flock(fd, rf.LOCK_EX | rf.LOCK_NB)\n"
        "            except BlockingIOError as e:\n"
        "                raise OSError(errno.EACCES, 'locked') from e\n"
        "        else:\n"
        "            rf.flock(fd, rf.LOCK_UN)\n"
        "    rm.fcntl = None\n"
        "    rm.msvcrt = types.SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=locking)\n"
        "out = Path(sys.argv[1])\n"
        "with rm._output_lock(out):\n"
        "    (out / 'child-acquired.txt').write_text('ok', encoding='utf-8')\n"
    )
    env_b = {**os.environ, "TMPDIR": str(temp_b), "TEMP": str(temp_b), "TMP": str(temp_b)}
    child = None
    try:
        with report_main._output_lock(out_dir):
            assert (out_dir / ".reportgen.lock").is_file()
            child = subprocess.Popen(
                [sys.executable, "-c", child_code, str(out_dir)],
                env=env_b,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                child.wait(timeout=0.4)
            except subprocess.TimeoutExpired:
                pass
            assert child.poll() is None
            assert not (out_dir / "child-acquired.txt").exists()
        _, stderr = child.communicate(timeout=15)
        assert child.returncode == 0, stderr
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait(timeout=5)

    assert (out_dir / "child-acquired.txt").read_text(encoding="utf-8") == "ok"
    assert not (out_dir / ".reportgen.lock").exists()
    assert not list(temp_a.iterdir())
    assert not list(temp_b.iterdir())


@pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="requires non-root POSIX directory permissions",
)
@pytest.mark.parametrize("had_previous", [False, True])
def test_write_and_search_only_output_directory_succeeds(tmp_path, had_previous):
    l1_file = data(tmp_path)["l1"]
    out_dir = tmp_path / "wx-only"
    out_dir.mkdir()
    first = out_dir / "tokenless-report_zh.md"
    second = out_dir / "comparison-report_zh.md"
    if had_previous:
        first.write_text("previous report\n", encoding="utf-8")
        second.write_text("previous comparison\n", encoding="utf-8")

    os.chmod(out_dir, 0o300)
    try:
        script = Path(__file__).resolve().parents[1] / "generate_report.py"
        result = subprocess.run(
            [sys.executable, str(script), "--l1", str(l1_file), "--out", str(out_dir)],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        first_text = first.read_text(encoding="utf-8")
        second_text = second.read_text(encoding="utf-8")
        assert first_text != "previous report\n"
        assert second_text != "previous comparison\n"
        assert "Tokenless" in first_text
        assert "对照" in second_text or "对比" in second_text or "#" in second_text
    finally:
        os.chmod(out_dir, 0o700)

    assert not list(out_dir.glob(".report-*"))
    assert not (out_dir / ".reportgen.lock").exists()


@pytest.mark.parametrize("case", ["l1_input", "independent_file", "empty_file", "readonly_file"])
def test_lock_preserves_preexisting_user_files_and_lock_named_input(tmp_path, case):
    l1_source = data(tmp_path)["l1"]
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    lock_named = out_dir / ".reportgen.lock"

    if case == "l1_input":
        original_bytes = l1_source.read_bytes()
        lock_named.write_bytes(original_bytes)
        l1_arg = lock_named
    elif case == "independent_file":
        original_bytes = b"pre-existing user data\x00\xff\n"
        lock_named.write_bytes(original_bytes)
        l1_arg = l1_source
    elif case == "empty_file":
        original_bytes = b""
        lock_named.write_bytes(original_bytes)
        l1_arg = l1_source
    else:
        original_bytes = b"read-only user payload\n"
        lock_named.write_bytes(original_bytes)
        os.chmod(lock_named, 0o444)
        l1_arg = l1_source

    script = Path(__file__).resolve().parents[1] / "generate_report.py"
    try:
        result = subprocess.run(
            [sys.executable, str(script), "--l1", str(l1_arg), "--out", str(out_dir)],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        assert (out_dir / "tokenless-report_zh.md").is_file()
        assert (out_dir / "comparison-report_zh.md").is_file()
        assert lock_named.is_file()
        assert lock_named.read_bytes() == original_bytes
        assert not list(out_dir.glob(".report-*"))
    finally:
        if case == "readonly_file" and lock_named.exists():
            os.chmod(lock_named, 0o600)


def test_directory_at_lock_path_fails_promptly_without_modifying_data(tmp_path):
    l1_file = data(tmp_path)["l1"]
    original_l1 = l1_file.read_bytes()
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    existing = out_dir / "tokenless-report_zh.md"
    existing.write_text("previous report\n", encoding="utf-8")
    lock_dir = out_dir / ".reportgen.lock"
    lock_dir.mkdir()
    marker = lock_dir / "keep.txt"
    marker.write_text("keep\n", encoding="utf-8")

    script = Path(__file__).resolve().parents[1] / "generate_report.py"
    result = subprocess.run(
        [sys.executable, str(script), "--l1", str(l1_file), "--out", str(out_dir)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert "目录" in result.stderr
    assert str(out_dir) not in result.stderr
    assert l1_file.read_bytes() == original_l1
    assert existing.read_text(encoding="utf-8") == "previous report\n"
    assert not (out_dir / "comparison-report_zh.md").exists()
    assert lock_dir.is_dir()
    assert marker.read_text(encoding="utf-8") == "keep\n"
    assert not list(out_dir.glob(".report-*"))


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX only")
def test_fifo_at_lock_path_fails_promptly_without_modifying_data(tmp_path):
    l1_file = data(tmp_path)["l1"]
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    existing = out_dir / "tokenless-report_zh.md"
    existing.write_text("previous report\n", encoding="utf-8")
    lock_fifo = out_dir / ".reportgen.lock"
    os.mkfifo(lock_fifo)

    script = Path(__file__).resolve().parents[1] / "generate_report.py"
    result = subprocess.run(
        [sys.executable, str(script), "--l1", str(l1_file), "--out", str(out_dir)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert "特殊文件" in result.stderr
    assert str(out_dir) not in result.stderr
    assert existing.read_text(encoding="utf-8") == "previous report\n"
    assert not (out_dir / "comparison-report_zh.md").exists()
    assert os.path.lexists(lock_fifo) and not lock_fifo.is_file()
    assert not list(out_dir.glob(".report-*"))


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX only")
def test_fifo_output_destination_preserves_existing_report(tmp_path):
    l1_file = data(tmp_path)["l1"]
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    existing = out_dir / "tokenless-report_zh.md"
    existing.write_text("previous report\n", encoding="utf-8")
    fifo = out_dir / "comparison-report_zh.md"
    os.mkfifo(fifo)

    script = Path(__file__).resolve().parents[1] / "generate_report.py"
    result = subprocess.run(
        [sys.executable, str(script), "--l1", str(l1_file), "--out", str(out_dir)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "特殊文件" in result.stderr
    assert str(out_dir) not in result.stderr
    assert existing.read_text(encoding="utf-8") == "previous report\n"
    assert not list(out_dir.glob(".report-*"))


def test_out_path_as_dangling_symlink_raises_report_error(tmp_path):
    l1_file = data(tmp_path)["l1"]
    dangling = tmp_path / "dangling-out"
    try:
        dangling.symlink_to(tmp_path / "missing-target")
    except OSError:
        pytest.skip("symlink creation requires elevated privilege on this platform")
    args = parser().parse_args(["--l1", str(l1_file), "--out", str(dangling)])
    with pytest.raises(ReportError, match="目录"):
        generate(args)
    assert dangling.is_symlink()


@pytest.mark.parametrize("fail_symlink_rollback", [False, True])
def test_symlink_destination_rollback_is_atomic(
    tmp_path, monkeypatch, capsys, fail_symlink_rollback
):
    from reportgen import __main__ as report_main

    l1_file = data(tmp_path)["l1"]
    out_dir = tmp_path / "output"
    out_dir.mkdir()
    target = tmp_path / "shared-report.md"
    target.write_text("shared content\n", encoding="utf-8")
    first = out_dir / "tokenless-report_zh.md"
    second = out_dir / "comparison-report_zh.md"
    try:
        first.symlink_to(target)
    except OSError:
        pytest.skip("symlink creation requires elevated privilege on this platform")

    real_replace = os.replace

    def fail_on_second(src, dst):
        if Path(dst) == second:
            raise IsADirectoryError("simulated concurrent destination failure")
        return real_replace(src, dst)

    monkeypatch.setattr(report_main, "_replace", fail_on_second)
    if fail_symlink_rollback:

        def fail_symlink(_src, _dst):
            raise PermissionError("simulated symlink rollback failure")

        monkeypatch.setattr(report_main, "_symlink", fail_symlink)

    args = parser().parse_args(["--l1", str(l1_file), "--out", str(out_dir)])
    with pytest.raises(IsADirectoryError):
        generate(args)

    stderr = capsys.readouterr().err
    if fail_symlink_rollback:
        assert "部分报告回滚失败" in stderr
        assert str(out_dir) not in stderr
        assert first.is_file()
    else:
        assert first.is_symlink()
        assert Path(os.readlink(first)) == target
        assert target.read_text(encoding="utf-8") == "shared content\n"
    assert not second.exists()
    assert not list(out_dir.glob(".report-*"))
