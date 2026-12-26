# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1] / "assets/scripts/audit_prompt_disclosure.py"
)


@pytest.mark.parametrize("missing", [False, True])
def test_shard_metrics_require_prompts_and_gold_for_every_requested_id(
    tmp_path: Path, missing: bool
) -> None:
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    gold = {}
    patch = (
        "diff --git a/demo.py b/demo.py\n+++ b/demo.py\n@@ -0,0 +1 @@\n+return answer\n"
    )
    for iid in ("measured", "no-prompt", "extra"):
        gold[iid] = patch
    for iid in ("measured", "no-gold", "extra"):
        (prompts / iid).write_text("demo.py return answer")
    (tmp_path / "datasets.py").write_text(
        "import json, os\n"
        "def load_dataset(name, split):\n"
        "    return [dict(instance_id=k, patch=v) for k, v in json.loads(os.environ['AUDIT_GOLD']).items()]\n"
    )
    shard = tmp_path / "selection"
    shard.write_text(
        "measured\nmeasured\n" + ("no-prompt\nno-gold\nneither\n" if missing else "")
    )
    file = tmp_path / "audit.json"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--prompts",
            str(prompts),
            "--instances",
            str(shard),
            "--out",
            str(file),
        ],
        env={**os.environ, "PYTHONPATH": str(tmp_path), "AUDIT_GOLD": json.dumps(gold)},
        capture_output=True,
        text=True,
        check=True,
    )
    summary = json.loads(file.read_text())["summary"]
    assert json.loads(result.stderr) == summary
    assert summary["all_corpus"]["instances"] == 2
    if missing:
        assert summary["measured_shard"] is None
        assert summary["shard_coverage"] == {
            "requested": 4,
            "audited": 1,
            "missing_prompt_ids": ["neither", "no-prompt"],
            "missing_gold_ids": ["neither", "no-gold"],
        }
    else:
        assert summary["measured_shard"]["instances"] == 1
        assert summary["measured_shard"]["disclosed_pct_overall"] == 100
        assert summary["shard_coverage"] == {
            "requested": 1,
            "audited": 1,
            "missing_prompt_ids": [],
            "missing_gold_ids": [],
        }

    # A fleet can contain an archive from an older audit alongside a new one.
    host = tmp_path / "host1"
    host.mkdir()
    file.rename(host / "prompt_disclosure_audit.json")
    old = tmp_path / "host2"
    old.mkdir()
    (old / "prompt_disclosure_audit.json").write_text(
        json.dumps(
            {
                "summary": {"measured_shard": {"instances": 3}},
                "instances": [],
            }
        )
    )
    spec = importlib.util.spec_from_file_location(
        "campaign", SCRIPT.with_name("analyze_runs.py")
    )
    assert spec and spec.loader
    analysis = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(analysis)
    report = analysis.prompt_guidance(
        str(tmp_path), {"host1": "host1", "host2": "host2"}
    )["fix_disclosure"]
    assert report["measured_shard_by_host"] == {
        "host1": summary["measured_shard"],
        "host2": {"instances": 3},
    }
    assert report["shard_coverage_by_host"] == {
        "host1": summary["shard_coverage"],
        "host2": None,
    }


def test_gold_files_only_counts_real_patch_headers() -> None:
    spec = importlib.util.spec_from_file_location("audit_headers", SCRIPT)
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)
    patch = (
        "diff --git a/docs/example patch.md b/docs/example patch.md\n"
        "--- a/docs/example patch.md\t\n"
        "+++ b/docs/example patch.md\t\n"
        "@@ -1,2 +1,2 @@\n"
        " diff --git a/context.py b/context.py\n"
        "-diff --git a/removed.py b/removed.py\n"
        "+diff --git a/example.py b/example.py\n"
        "diff --git a/old.py b/new.py\n"
        "similarity index 100%\nrename from old.py\nrename to new.py\n"
    )
    assert audit.gold_files(patch) == {"docs/example patch.md", "old.py"}


def test_gold_path_mentions_respect_token_boundaries(tmp_path: Path) -> None:
    cases = [
        "src/parser.py",
        "see src/parser.py:42",
        "src/parser.py.bak",
        "src/parser.pyi",
        "src/parser.pyc",
        "other_src/parser.py",
        "src/not_parser.py",
        "parser.py",
        "unrelated",
        "/work/src/parser.py",
        "(src/parser.py),",
        "See src/parser.py.",
    ]
    patch = (
        "diff --git a/src/parser.py b/src/parser.py\n"
        "--- a/src/parser.py\n"
        "+++ b/src/parser.py\n"
        "@@ -1 +1 @@\n"
        "-old_code\n"
        "+new_code\n"
    )
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    gold = {}
    for index, prompt in enumerate(cases):
        iid = str(index)
        gold[iid] = patch
        (prompts / iid).write_text(prompt, encoding="utf-8")
    (tmp_path / "datasets.py").write_text(
        "import json, os\n"
        "def load_dataset(name, split):\n"
        "    return [dict(instance_id=k, patch=v) for k, v in json.loads(os.environ['AUDIT_GOLD']).items()]\n"
    )
    shard = tmp_path / "selection"
    shard.write_text("\n".join(gold) + "\n", encoding="utf-8")
    output = tmp_path / "audit.json"
    subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--prompts",
            str(prompts),
            "--instances",
            str(shard),
            "--out",
            str(output),
        ],
        env={**os.environ, "PYTHONPATH": str(tmp_path), "AUDIT_GOLD": json.dumps(gold)},
        capture_output=True,
        text=True,
        check=True,
    )

    report = json.loads(output.read_text(encoding="utf-8"))
    rows = sorted(report["instances"], key=lambda row: int(row["instance_id"]))
    assert [row["gold_files_named"] for row in rows] == [
        1,
        1,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        1,
        1,
        1,
    ]
    assert [row["gold_files_named_by_basename_only"] for row in rows] == [
        0,
        0,
        0,
        0,
        0,
        1,
        0,
        1,
        0,
        0,
        0,
        0,
    ]
    assert report["summary"]["measured_shard"]["names_any_gold_file"] == 5
