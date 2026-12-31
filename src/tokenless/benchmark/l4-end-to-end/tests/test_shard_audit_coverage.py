# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1] / "assets/scripts/audit_prompt_disclosure.py"
)


def load_campaign():
    spec = importlib.util.spec_from_file_location(
        "campaign", SCRIPT.with_name("analyze_runs.py")
    )
    assert spec and spec.loader
    analysis = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(analysis)
    return analysis


@pytest.mark.parametrize(
    "second, definition, agrees",
    [
        ({"disclosed_pct_overall": 50, "instances": 2}, "full path", True),
        ({"instances": 2, "disclosed_pct_overall": 100}, "full path", False),
        (None, "full path", False),
        ({"instances": 2, "disclosed_pct_overall": 50}, "basename", False),
    ],
)
def test_campaign_audit_summary_agreement(tmp_path, second, definition, agrees):
    analysis = load_campaign()
    first = {"instances": 2, "disclosed_pct_overall": 50}
    for index, corpus in enumerate((first, second), 1):
        host = tmp_path / f"host{index}"
        host.mkdir()
        summary = {
            "named_definition": "full path" if index == 1 else definition,
            "measured_shard": {"instances": index},
            "shard_coverage": {"requested": index},
        }
        if corpus is not None:
            summary["all_corpus"] = corpus
        rows = [
            {"instance_id": str(i), "in_shard": i <= index, "gold_files_named": 1}
            for i in (1, 2)
        ]
        (host / "prompt_disclosure_audit.json").write_text(
            json.dumps({"instances": rows, "summary": summary}), encoding="utf-8"
        )

    for order in (("host1", "host2"), ("host2", "host1")):
        result = analysis.prompt_guidance(str(tmp_path), {h: h for h in order})
        report = result["fix_disclosure"]
        assert report["consistent_across_hosts"] is agrees
        assert report["all_corpus"] == (first if agrees else None)
        assert report["measured_shard_by_host"]["host1"] == {"instances": 1}
        assert report["shard_coverage_by_host"]["host2"] == {"requested": 2}
        hist = result["named_source_files"]["prompts_by_files_named"]
        assert (hist is not None) is agrees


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
    report = load_campaign().prompt_guidance(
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


@pytest.fixture
def audit() -> ModuleType:
    spec = importlib.util.spec_from_file_location("audit_headers", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_gold_files_only_counts_real_patch_headers(audit: ModuleType) -> None:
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


@pytest.mark.parametrize(
    ("header", "source"),
    [
        (r'"a/pkg/caf\303\251.py" "b/pkg/caf\303\251.py"', "pkg/café.py"),
        (r'"a/docs/a\"b.md" b/new name.md', 'docs/a"b.md'),
        (r'a/old name.md "b/caf\303\251.md"', "old name.md"),
        (r'"a/lib/a\\b.py" "b/lib/a\\b.py"', r"lib/a\b.py"),
        (r'"a/caf\303\251 b/pkg.py" "b/new\tname.py"', "café b/pkg.py"),
    ],
)
def test_gold_files_decodes_quoted_paths(
    audit: ModuleType, header: str, source: str
) -> None:
    patch = f"diff --git {header}\r\n"
    assert audit.gold_files(patch) == {source}


def test_gold_files_skips_unreadable_and_embedded_headers(audit: ModuleType) -> None:
    patch = "\n".join(
        [
            r'diff --git "a/\377.py" "b/\377.py"',
            r'diff --git "a/bad\xZZ.py" b/new.py',
            r'diff --git a/old.py "b/bad\400.py"',
            'diff --git "a/" "b/new.py"',
            'diff --git "a/old.py" "b/"',
            'diff --git "a/unclosed.py b/other.py',
            "diff --git a/real.py b/real.py",
            r'+diff --git "a/caf\303\251.py" "b/caf\303\251.py"',
        ]
    )
    assert audit.gold_files(patch) == {"real.py"}


@pytest.mark.parametrize(
    ("source", "destination"),
    [
        ("old name.py", "new name.py"),
        ("old name.py", "new.py"),
        ("old.py", "new name.py"),
        ("old.py", "new.py"),
    ],
)
def test_gold_files_reads_real_unquoted_renames(
    audit: ModuleType, tmp_path: Path, source: str, destination: str
) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True)

    git("init", "-q")
    (tmp_path / source).write_text("def calculate_total():\n    return 42\n")
    git("add", "--", source)
    git(
        "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-qm", "fixture",
    )
    git("mv", "--", source, destination)
    patch = git("-c", "core.quotePath=true", "diff", "--cached", "--find-renames")
    assert f"diff --git a/{source} b/{destination}\n" in patch
    assert git("diff", "--cached", "--name-status", "--find-renames").strip() == (
        f"R100\t{source}\t{destination}"
    )
    assert audit.gold_files(patch) == {source}


def test_gold_files_does_not_guess_ambiguous_unquoted_rename(audit: ModuleType) -> None:
    patch = (
        "diff --git a/old b/pkg.py b/new name.py\n"
        "diff --git a/real.py b/real.py\n"
        "+diff --git a/not a header.py b/not a header.py\n"
    )
    assert audit.gold_files(patch) == {"real.py"}


@pytest.mark.parametrize(
    ("source", "destination"),
    [
        ("old b/pkg.py", "new.py"),
        ("old.py", "new b/pkg.py"),
        ("old b/pkg.py", "new b/pkg.py"),
    ],
)
def test_gold_files_recovers_real_ambiguous_rename(
    audit: ModuleType, tmp_path: Path, source: str, destination: str
) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True)

    git("init", "-q")
    (tmp_path / source).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / destination).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / source).write_text("def calculate_total():\n    return 42\n")
    git("add", "--", source)
    git(
        "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-qm", "fixture",
    )
    git("mv", "--", source, destination)
    patch = git(
        "diff", "--cached", "--find-renames", "--no-ext-diff",
        "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/",
    )
    assert f"diff --git a/{source} b/{destination}\n" in patch
    assert f"rename from {source}\nrename to {destination}\n" in patch
    assert git("diff", "--cached", "--name-status", "--find-renames").strip() == (
        f"R100\t{source}\t{destination}"
    )
    assert audit.gold_files(patch) == {source}


@pytest.mark.parametrize(
    "metadata",
    [
        "similarity index 100%\nrename from old b/pkg.py\n",
        "similarity index 100%\nrename from unrelated.py\nrename to new.py\n",
        "similarity index 100%\nrename from old b/pkg.py\nrename to unrelated.py\n",
        "@@ -1 +1 @@\n+rename from old b/pkg.py\n+rename to new.py\n",
        "similarity index 100%\ndiff --git a/real.py b/real.py\n"
        "rename from old b/pkg.py\nrename to new.py\n",
    ],
)
def test_gold_files_does_not_infer_from_unmatched_rename_metadata(
    audit: ModuleType, metadata: str
) -> None:
    patch = (
        "diff --git a/old b/pkg.py b/new.py\n"
        + metadata
        + "diff --git a/real.py b/real.py\n"
    )
    assert audit.gold_files(patch) == {"real.py"}


@pytest.mark.parametrize("change", ["mode", "content"])
def test_gold_files_recovers_rename_with_extended_metadata(
    audit: ModuleType, tmp_path: Path, change: str
) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True)

    source, destination = "old b/pkg.py", "new.py"
    git("init", "-q")
    git("config", "core.fileMode", "true")
    (tmp_path / source).parent.mkdir()
    original = "".join(f"line {i:02d}: example data\n" for i in range(40))
    (tmp_path / source).write_text(original)
    git("add", "--", source)
    git(
        "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-qm", "fixture",
    )
    git("mv", "--", source, destination)
    if change == "mode":
        git("update-index", "--chmod=+x", "--", destination)
    else:
        (tmp_path / destination).write_text(original.replace("line 00", "line xx"))
        git("add", "--", destination)
    patch = git(
        "diff", "--cached", "--find-renames", "--no-ext-diff",
        "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/",
    )
    if change == "mode":
        assert "old mode 100644\nnew mode 100755\nsimilarity index 100%\n" in patch
    else:
        assert "similarity index " in patch and "similarity index 100%" not in patch
        assert "@@" in patch
    assert f"rename from {source}\nrename to {destination}\n" in patch
    assert audit.gold_files(patch) == {source}
