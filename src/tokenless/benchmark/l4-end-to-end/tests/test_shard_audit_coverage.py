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


@pytest.mark.parametrize("quote_path", ["true", "false"])
def test_gold_files_decodes_git_quoted_paths(
    tmp_path: Path, quote_path: str
) -> None:
    spec = importlib.util.spec_from_file_location("audit_git_paths", SCRIPT)
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)

    name = "café.py"
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / name).write_bytes(b"return 42\n")
    subprocess.run(["git", "add", "--", name], cwd=tmp_path, check=True)
    patch = subprocess.check_output(
        ["git", "-c", f"core.quotePath={quote_path}", "diff", "--cached"],
        cwd=tmp_path,
    ).decode("utf-8")

    assert audit.gold_files(patch) == {name}


def test_gold_files_decodes_c_style_escapes() -> None:
    spec = importlib.util.spec_from_file_location("audit_git_escapes", SCRIPT)
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)

    patch = (
        'diff --git "a/caf\\303\\251.py" "b/caf\\303\\251.py"\n'
        'diff --git "a/quote\\\".py" "b/quote\\\".py"\n'
        'diff --git "a/back\\\\slash.py" "b/back\\\\slash.py"\n'
    )
    assert audit.gold_files(patch) == {"café.py", 'quote".py', "back\\slash.py"}


def test_gold_files_ignores_malformed_and_empty_paths() -> None:
    spec = importlib.util.spec_from_file_location("audit_bad_paths", SCRIPT)
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)

    patch = (
        'diff --git "a/\\xzz.py" "b/\\xzz.py"\n'
        'diff --git "a/unterminated.py\n'
        'diff --git "a/x.py" "b/y.py" junk\n'
        "diff --git a/ b/\n"
        'diff --git "" ""\n'
        "diff --git a/src b/1.py b/other-src b/1.py\n"
    )
    assert audit.gold_files(patch) == set()


def test_gold_files_decodes_mixed_quoted_rename_endpoints() -> None:
    spec = importlib.util.spec_from_file_location("audit_mixed_paths", SCRIPT)
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)

    patch = (
        'diff --git "a/caf\\303\\251.py" b/moved_cafe.py\n'
        'diff --git a/plain.py "b/renam\\303\\251d.py"\n'
    )
    assert audit.gold_files(patch) == {"café.py", "plain.py"}
