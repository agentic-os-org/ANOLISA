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
    with pytest.MonkeyPatch.context() as paths:
        paths.syspath_prepend(str(SCRIPT.parent))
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


def _run_audit_cli(
    tmp_path: Path, prompts_by_id: dict[str, str], gold_by_id: dict[str, str], shard_ids: list[str]
) -> dict:
    prompts = tmp_path / "prompts"
    prompts.mkdir(exist_ok=True)
    for iid, body in prompts_by_id.items():
        (prompts / iid).write_text(body, encoding="utf-8")
    (tmp_path / "datasets.py").write_text(
        "import json, os\n"
        "def load_dataset(name, split):\n"
        "    return [dict(instance_id=k, patch=v) for k, v in json.loads(os.environ['AUDIT_GOLD']).items()]\n",
        encoding="utf-8",
    )
    shard = tmp_path / "selection"
    shard.write_text("\n".join(shard_ids) + "\n", encoding="utf-8")
    out_file = tmp_path / "audit.json"
    subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--prompts",
            str(prompts),
            "--instances",
            str(shard),
            "--out",
            str(out_file),
        ],
        env={**os.environ, "PYTHONPATH": str(tmp_path), "AUDIT_GOLD": json.dumps(gold_by_id)},
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(out_file.read_text(encoding="utf-8"))


def test_path_mentions_enforce_boundaries_and_prefix_semantics(tmp_path: Path) -> None:
    diff = (
        "diff --git a/src/parser.py b/src/parser.py\n"
        "--- a/src/parser.py\n"
        "+++ b/src/parser.py\n"
        "@@ -1 +1 @@\n"
        "-old_code\n"
        "+new_code\n"
    )
    # (prompt, expected_full_path_named, expected_basename_only)
    cases = [
        ("src/parser.py", 1, 0),
        ("see src/parser.py:42", 1, 0),
        ("src/parser.py.bak", 0, 0),
        ("src/parser.pyi", 0, 0),
        ("src/parser.pyc", 0, 0),
        ("other_src/parser.py", 0, 1),
        ("src/not_parser.py", 0, 0),
        ("parser.py", 0, 1),
        ("unrelated", 0, 0),
        ("See src/parser.py.", 1, 0),
        ("See src/parser.py...", 1, 0),
        ("See /work/src/parser.py", 1, 0),
        ('See "/my work/src/parser.py"', 1, 0),
        ("See ./src/parser.py", 1, 0),
        ("See ~/repo/src/parser.py", 1, 0),
        ("See C:/repo/src/parser.py", 1, 0),
        ("https://github.com/org/repo/blob/main/src/parser.py", 1, 0),
        ("other/src/parser.py", 0, 1),
        ("vendor/third_party/src/parser.py", 0, 1),
        ("+src/parser.py", 1, 0),
        ("-src/parser.py", 1, 0),
        (
            "Please apply:\n\ndiff --git a/src/parser.py b/src/parser.py\n"
            "--- a/src/parser.py\n+++ b/src/parser.py\n@@ -1 +1 @@\n-old\n+new\n",
            1,
            0,
        ),
        ("line1\r\nsrc/parser.py\r\nline3", 1, 0),
        ("my-parser.py", 0, 0),
        ("SRC/PARSER.PY", 0, 0),
        ("文件src/parser.py已修改", 1, 0),
        ("请检查src/parser.py的实现", 1, 0),
        ("* --- a/src/parser.py", 1, 0),
        ("1. +++ b/src/parser.py", 1, 0),
        ("Header: `--- a/src/parser.py`", 1, 0),
        ("&gt; diff --git a/src/parser.py b/src/parser.py", 1, 0),
        ("\u3000+++ b/src/parser.py", 1, 0),
        ("patch:\r--- a/src/parser.py\r", 1, 0),
        ("+diff --git a/src/parser.py b/src/parser.py", 0, 1),
        ("notdiff --git a/src/parser.py b/src/parser.py", 0, 1),
    ]
    # Markdown indentation and quote markers apply to every pasted line.
    for prefix in ("  ", "    ", "\t", "> ", "  > > "):
        pasted = "".join(prefix + line for line in diff.splitlines(keepends=True))
        cases.append(("Please apply:\n\n" + pasted, 1, 0))
    prompts_by_id = {f"c{i:02d}": prompt for i, (prompt, _, _) in enumerate(cases)}
    gold_by_id = {iid: diff for iid in prompts_by_id}
    result = _run_audit_cli(tmp_path, prompts_by_id, gold_by_id, list(prompts_by_id))
    by_id = {row["instance_id"]: row for row in result["instances"]}

    for i, (prompt, exp_full, exp_base) in enumerate(cases):
        row = by_id[f"c{i:02d}"]
        assert (row["gold_files_named"], row["gold_files_named_by_basename_only"]) == (
            exp_full,
            exp_base,
        ), f"case {i} ({prompt!r}): got {row}"

    expected_any = sum(1 for _, exp_full, _ in cases if exp_full > 0)
    assert result["summary"]["measured_shard"]["names_any_gold_file"] == expected_any


def test_root_level_and_spaced_gold_paths_respect_boundaries(tmp_path: Path) -> None:
    root_diff = (
        "diff --git a/setup.py b/setup.py\n"
        "--- a/setup.py\n"
        "+++ b/setup.py\n"
        "@@ -1 +1 @@\n-old_line\n+new_line\n"
    )
    spaced_diff = (
        "diff --git a/docs/example patch.md b/docs/example patch.md\n"
        "--- a/docs/example patch.md\n"
        "+++ b/docs/example patch.md\n"
        "@@ -1 +1 @@\n-old_line\n+new_line\n"
    )
    meta_diff = (
        "diff --git a/src/parser(1).py b/src/parser(1).py\n"
        "--- a/src/parser(1).py\n"
        "+++ b/src/parser(1).py\n"
        "@@ -1 +1 @@\n-old_line\n+new_line\n"
    )
    cases = [
        ("root_direct", "Edit setup.py.", root_diff, 1, 0),
        ("root_dot", "Edit ./setup.py", root_diff, 1, 0),
        ("root_abs", "Edit /repo/setup.py", root_diff, 1, 0),
        ("root_nested", "Edit tests/setup.py", root_diff, 0, 1),
        ("root_a_dir", "Edit a/setup.py", root_diff, 0, 1),
        ("root_b_dir", "Edit b/setup.py", root_diff, 0, 1),
        ("quoted_a_dir", "> a/setup.py", root_diff, 0, 1),
        ("spaced_hit", "Inspect docs/example patch.md.", spaced_diff, 1, 0),
        (
            "literal_minus",
            'Inspect "docs/example -patch.md".',
            spaced_diff.replace(" patch.md", " -patch.md"),
            1,
            0,
        ),
        (
            "literal_plus",
            "Inspect docs/example +patch.md.",
            spaced_diff.replace(" patch.md", " +patch.md"),
            1,
            0,
        ),
        ("spaced_ext", "Inspect docs/example patch.md.bak", spaced_diff, 0, 0),
        ("meta_hit", "Inspect src/parser(1).py", meta_diff, 1, 0),
        ("meta_ext", "Inspect src/parser(1).py.bak", meta_diff, 0, 0),
    ]
    prompts_by_id = {cid: prompt for cid, prompt, _, _, _ in cases}
    gold_by_id = {cid: diff for cid, _, diff, _, _ in cases}
    result = _run_audit_cli(tmp_path, prompts_by_id, gold_by_id, list(prompts_by_id))
    by_id = {row["instance_id"]: row for row in result["instances"]}
    for cid, prompt, _, exp_full, exp_base in cases:
        row = by_id[cid]
        assert (row["gold_files_named"], row["gold_files_named_by_basename_only"]) == (
            exp_full,
            exp_base,
        ), f"{cid} ({prompt!r}): got {row}"


@pytest.mark.parametrize(
    ("definition", "method", "named", "hits", "line_agreement", "path_agreement"),
    [
        ("legacy", "same", 1, 1, True, False),  # Same counts, incompatible matchers.
        ("legacy", "same", 0, 1, True, False),  # Same lines, different counts.
        ("strict", "same", 0, 1, True, False),  # Same matcher, different counts.
        (None, "same", 1, 1, True, False),  # One archive lacks a definition.
        ("strict", None, 1, 1, False, True),  # Missing line method.
        ("strict", "other", 1, 1, False, True),
        ("strict", "same", 1, 0, False, True),  # Only the line totals disagree.
        ("strict", "same", 1, 1, True, True),
    ],
)
def test_prompt_guidance_compares_lines_and_paths_separately(
    tmp_path: Path,
    audit: ModuleType,
    definition: str | None,
    method: str | None,
    named: int,
    hits: int,
    line_agreement: bool,
    path_agreement: bool,
) -> None:
    spec = importlib.util.spec_from_file_location(
        "campaign_named_def", SCRIPT.with_name("analyze_runs.py")
    )
    assert spec and spec.loader
    analysis = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(analysis)

    for host, matcher, line_method, count, matched in (
        ("host1", "strict", "same", 1, 1),
        ("host2", definition, method, named, hits),
    ):
        row = {
            "instance_id": "inst-1",
            "in_shard": host == "host1",
            "gold_files": 1,
            "gold_files_named": count,
            "gold_files_named_by_basename_only": 1 - count,
            "names_any_gold_file": bool(count),
            "gold_added_lines": 2,
            "gold_added_lines_in_prompt": matched,
            "added_line_hit_ratio": matched / 2,
        }
        summary = {
            "all_corpus": audit.summarise([row], "all corpus prompts"),
            "measured_shard": audit.summarise([row] if row["in_shard"] else [], "shard"),
        }
        if matcher is not None:
            summary["named_definition"] = matcher
        if line_method is not None:
            summary["method"] = line_method
        host_dir = tmp_path / host
        host_dir.mkdir()
        (host_dir / "prompt_disclosure_audit.json").write_text(
            json.dumps({"summary": summary, "instances": [row]}),
            encoding="utf-8",
        )

    for order in (("host1", "host2"), ("host2", "host1")):
        guidance = analysis.prompt_guidance(str(tmp_path), {h: h for h in order})
        lines = guidance["fix_disclosure"]
        paths = guidance["named_source_files"]
        assert lines["consistent_across_hosts"] is line_agreement
        assert paths["consistent_across_hosts"] is path_agreement
        assert lines["measured_shard_by_host"]["host1"]["names_any_gold_file"] == 1
        totals = lines["all_corpus"]
        if line_agreement:
            assert totals["gold_added_lines_total"] == 2
            assert totals["gold_added_lines_in_prompt_total"] == 1
            assert totals["disclosed_pct_overall"] == 50.0
            if path_agreement:
                assert totals["names_any_gold_file"] == 1
            else:
                assert "names_any_gold_file" not in totals
        else:
            assert totals is None
        if path_agreement:
            assert paths["definition"] == "strict"
            assert paths["prompts_by_files_named"] == {"0": 0, "1": 1, "2": 0, "3+": 0}
        else:
            assert paths["prompts_by_files_named"] is None


@pytest.mark.parametrize(
    ("text", "path", "full_path", "expected"),
    [
        ("diff --git a/src/parser.py b/src/parser.py", "src/parser.py", True, True),
        ("--- a/src/parser.py", "src/parser.py", True, True),
        ("+++ b/src/parser.py", "src/parser.py", True, True),
        ("    --- a/src/parser.py", "src/parser.py", True, True),
        ("> +++ b/src/parser.py", "src/parser.py", True, True),
        ("  > -src/parser.py", "src/parser.py", True, True),
        ("\t+src/parser.py", "src/parser.py", True, True),
        ("> docs/example -patch.md", "docs/example -patch.md", True, True),
        ("Edit a/setup.py", "setup.py", True, False),
        ("Edit a/setup.py", "setup.py", False, True),
        ('See "/my work/src/parser.py"', "src/parser.py", True, True),
        ("See /tmp/foo and other/src/parser.py", "src/parser.py", True, False),
        ("请检查src/parser.py的实现", "src/parser.py", True, True),
        ("https://github.com/org/repo/blob/main/src/parser.py", "src/parser.py", True, True),
        ("src/parser.py", "", True, False),
    ],
)
def test_mentions_path_direct_helper_cases(
    audit: ModuleType, text: str, path: str, full_path: bool, expected: bool
) -> None:
    norm = audit._normalize_prompt_for_paths(text)
    assert audit._mentions_path(norm, path, full_path=full_path) is expected
