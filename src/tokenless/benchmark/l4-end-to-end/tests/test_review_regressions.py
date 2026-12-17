# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import hashlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).parents[1] / "assets" / "scripts"
TOKENLESS = Path(__file__).parents[3]
SWE_RUNNER_SRC = Path(__file__).parents[5] / "benchmark" / "swe-runner" / "src"
# Scripts that execute on the shared benchmark host. remote_sync.sh runs on the
# operator's machine and is checked separately.
HOST_SCRIPTS = [
    "remote_setup.sh",
    "remote_verify.sh",
    "remote_run.sh",
    "evaluate_all.sh",
    "clean_between_repeats.sh",
    "run_pilot.sh",
]


def load_analysis(name: str = "analyze_runs") -> ModuleType:
    # analyze_reproducibility imports analyze_runs from the same directory.
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        f"l4_{name}_review", SCRIPTS / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_flagged_repeat(tmp_path: Path, notice: str, *, bad_agrees: bool) -> Path:
    repeat = tmp_path / "host1" / "out" / "repeat-1"
    repeat.mkdir(parents=True)
    (repeat / "sweep-summary.txt").write_text(
        "[sweep] sweep repeat=1 arms=a,b instances=2\n"
        "[sweep] --- arm a ---\n[sweep] runner rc=0\n"
        f"[sweep] --- arm b  config=b.json flags=none port=8100\n[sweep] {notice}\n"
        "[sweep] arms whose evidence did not hold: b\n",
        encoding="utf-8",
    )
    for arm, tokens in (("a", 100), ("b", 50)):
        root = repeat / f"arm-{arm}"
        (root / "run" / "results").mkdir(parents=True)
        (root / "report.json").write_text(
            json.dumps(
                {
                    "instances": {
                        "good": {
                            "prompt_tokens": tokens,
                            "requests": 2,
                            "aggregate_agrees": True,
                        },
                        "bad": {
                            "prompt_tokens": tokens,
                            "aggregate_agrees": bad_agrees,
                        },
                    }
                }
            )
        )
        for instance in ("good", "bad"):
            (root / "run" / "results" / f"{instance}.json").write_text(
                json.dumps(
                    {
                        "instance_id": instance,
                        "success": True,
                        "patch_produced": True,
                        "openclaw_returncode": 0,
                    }
                )
            )
    return repeat


@pytest.mark.parametrize(
    ("note", "expected"),
    [
        pytest.param("runner rc=0", None, id="no-notice"),
        pytest.param(
            "token-report instance exclusions (per-turn vs aggregate mismatch): bad",
            {"good"},
            id="notice-overrides-clean-report",
        ),
    ],
)
def test_flagged_repeat_requires_explicit_exclusions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    note: str,
    expected: set[str] | None,
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    repro = load_analysis("analyze_reproducibility")
    analysis = load_analysis()
    analysis.ARMS = ["a", "b"]
    write_flagged_repeat(tmp_path, note, bad_agrees=True)
    clean = analysis.guard_clean(str(tmp_path), {"host1": "host1"}, 1)
    assert clean["host1"]["b"] == 1
    cell = repro.read_cell(str(tmp_path), "host1", 1, "b")
    if expected is None:
        assert cell is None
    else:
        assert set(cell) == expected


@pytest.mark.parametrize("legacy", [False, True])
def test_failed_publication_rejects_retained_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    repro = load_analysis("analyze_reproducibility")
    first = write_flagged_repeat(
        tmp_path, f"{repro.EXCLUSION_NOTICE} bad", bad_agrees=False
    )
    second = shutil.copytree(first, first.with_name("repeat-2"))
    summary = second / "sweep-summary.txt"
    attempt = summary.read_text().replace("repeat=1", "repeat=2")
    summary.write_text(attempt)
    arm = second / "arm-b"
    report = arm / "report.json"
    old = json.loads(report.read_text())
    old["instances"]["good"]["prompt_tokens"] = 999
    report.write_text(json.dumps(old))
    assert (
        repro.read_cell(str(tmp_path), "host1", 2, "b")["good"]["prompt_tokens"] == 999
    )

    # A second collect updates the retry evidence but leaves the destination-only
    # report in place when the remote mv failed after logging the notice.
    summary.write_text(attempt + attempt)
    if legacy:
        (arm / ".token-report.abc123").write_text("{}")
    else:
        (arm / "selection.json").write_text(
            json.dumps(
                {
                    "instance_ids": ["good", "bad"],
                    "attempt_complete": True,
                    "attempt_exit": 1,
                }
            )
        )
    (arm / "run/results/good.json").write_text(
        json.dumps({"instance_id": "good", "success": False})
    )
    output = tmp_path / "repro.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["repro", "--runs", str(tmp_path), "--repeats", "1,2", "-o", str(output)],
    )
    repro.main()
    result = json.loads(output.read_text())
    assert result["by_arm"]["b"]["instances_compared"] == 0
    assert result["repeats_present_by_arm_host"]["b"]["host1"] == [1]
    assert repro.read_cell(str(tmp_path), "host1", 2, "b") is None


def test_empty_repeat_explains_zero_comparisons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    repro = load_analysis("analyze_reproducibility")
    first = write_flagged_repeat(
        tmp_path, f"{repro.EXCLUSION_NOTICE} bad", bad_agrees=True
    )
    for index in (2, 3):
        repeat = shutil.copytree(first, first.with_name(f"repeat-{index}"))
        summary = repeat / "sweep-summary.txt"
        text = summary.read_text().replace("repeat=1", f"repeat={index}")
        if index == 3:
            text = text.replace(" bad\n", " bad good\n")
        summary.write_text(text)
    output = tmp_path / "repro.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["repro", "--runs", str(tmp_path), "--repeats", "1,2,3", "-o", str(output)],
    )
    repro.main()
    report = json.loads(output.read_text())
    assert report["repeats_present_by_arm_host"]["b"]["host1"] == [1, 2, 3]
    assert report["by_arm"]["b"]["instances_compared"] == 0
    assert report["by_arm"]["a"]["instances_compared"] == 2
    assert report["excluded_cells"] == [
        {
            "host": "host1",
            "arm": "b",
            "repeat": 3,
            "reason": "all instances excluded or no results",
        }
    ]


def test_exclusion_notice_matches_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    repro = load_analysis("analyze_reproducibility")
    runner = (SCRIPTS / "remote_run.sh").read_text(encoding="utf-8")
    assert repro.EXCLUSION_NOTICE in runner


@pytest.mark.parametrize("refused", [True, False])
def test_failed_report_is_not_an_instance_only_exclusion(
    tmp_path: Path, refused: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    analysis = load_analysis()
    analysis.ARMS = ["a", "b"]
    notice = (
        "token-report refused arm b"
        if refused
        else "token-report instance exclusions (per-turn vs aggregate mismatch): bad"
    )
    repeat = write_flagged_repeat(tmp_path, notice, bad_agrees=False)
    clean = analysis.guard_clean(str(tmp_path), {"host1": "host1"}, 1)
    pool = analysis.paired(str(tmp_path), {"host1": "host1"}, clean, "b", True)
    assert clean["host1"]["b"] == (0 if refused else 1)
    assert pool["n"] == (0 if refused else 1)

    monkeypatch.syspath_prepend(str(SCRIPTS))
    repro = load_analysis("analyze_reproducibility")
    first = repro.read_cell(str(tmp_path), "host1", 1, "b")
    if refused:
        assert first is None
    else:
        assert set(first) == {"good"}
    second = shutil.copytree(repeat, repeat.with_name("repeat-2"))
    summary = second / "sweep-summary.txt"
    text = summary.read_text(encoding="utf-8").replace("repeat=1", "repeat=2")
    summary.write_text(text, encoding="utf-8")
    output = tmp_path / "repro.json"
    subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "analyze_reproducibility.py"),
            "--runs",
            str(tmp_path),
            "--repeats",
            "1,2",
            "--out",
            str(output),
        ],
        check=True,
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["by_arm"]["b"]["instances_compared"] == (0 if refused else 1)
    assert report["repeats_present_by_arm_host"]["b"]["host1"] == (
        [] if refused else [1, 2]
    )
    if not refused:
        summary.write_text(
            text.replace(notice, f"GUARD FAILED\n[sweep] {notice}"), encoding="utf-8"
        )
        assert repro.read_cell(str(tmp_path), "host1", 2, "b") is None


def test_analyze_runs_tolerates_missing_report_only_for_refused_arms(
    tmp_path: Path,
) -> None:
    def write_host(
        runs_root: Path,
        host_name: str,
        *,
        refused_arm: str | None,
        durations: dict[str, int],
        drop_report_arm: str | None = None,
    ) -> Path:
        repeat = runs_root / host_name / "out" / "repeat-1"
        repeat.mkdir(parents=True)
        lines = ["[sweep] sweep repeat=1 arms=a,b instances=1"]
        for arm in ("a", "b"):
            lines.append(f"[sweep] --- arm {arm} ---")
            if arm == refused_arm:
                lines.append(
                    f"[sweep] token-report refused arm {arm}; see arm-{arm}/report.json"
                )
            else:
                lines.append("[sweep] runner rc=0")
        if refused_arm is not None:
            lines.append(f"[sweep] arms whose evidence did not hold: {refused_arm}")
        else:
            lines.append("[sweep] all arms produced evidence-backed results")
        (repeat / "sweep-summary.txt").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )
        for arm, tokens in (("a", 100), ("b", 50)):
            arm_root = repeat / f"arm-{arm}"
            (arm_root / "run" / "results").mkdir(parents=True)
            (arm_root / "run" / "results" / "case.json").write_text(
                json.dumps(
                    {
                        "instance_id": "case",
                        "success": True,
                        "patch_produced": True,
                        "openclaw_returncode": 0,
                        "duration_seconds": durations[arm],
                    }
                ),
                encoding="utf-8",
            )
            (arm_root / "run" / "run_metadata.json").write_text(
                json.dumps(
                    {
                        "started_at": "2026-12-28T00:00:00Z",
                        "ended_at": "2026-12-28T00:01:00Z",
                    }
                ),
                encoding="utf-8",
            )
            if arm != drop_report_arm:
                (arm_root / "report.json").write_text(
                    json.dumps(
                        {
                            "instances": {
                                "case": {
                                    "requests": 1,
                                    "prompt_tokens": tokens,
                                    "input_tokens": tokens,
                                    "cache_read_tokens": 0,
                                    "output_tokens": 10,
                                    "aggregate_agrees": True,
                                }
                            },
                            "totals": {
                                "instances": 1,
                                "requests": 1,
                                "prompt_tokens": tokens,
                                "input_tokens": tokens,
                                "cache_read_tokens": 0,
                                "output_tokens": 10,
                                "instances_with_disagreeing_aggregate": [],
                            },
                        }
                    ),
                    encoding="utf-8",
                )
        return repeat

    def run_analyze(runs_root: Path, out_path: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "analyze_runs.py"),
                "--runs",
                str(runs_root),
                "--out",
                str(out_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    # 1. Single host: refused arm b lacks report.json -> succeeds with null token totals.
    runs_b = tmp_path / "refused-b"
    repeat_b = write_host(
        runs_b, "host1", refused_arm="b", durations={"a": 10, "b": 15}, drop_report_arm="b"
    )
    out_b = tmp_path / "report-b.json"
    res_b = run_analyze(runs_b, out_b)
    assert res_b.returncode == 0, res_b.stderr
    doc_b = json.loads(out_b.read_text(encoding="utf-8"))
    assert doc_b["guard_clean_map"]["host1"] == {"a": 1, "b": 0}
    assert doc_b["paired_prompt_tokens"]["guard_clean_pool"]["b"]["n"] == 0
    assert doc_b["paired_prompt_tokens"]["salvage_all_hosts_pool"]["b"]["n"] == 0
    assert doc_b["totals_by_arm"]["a"]["prompt_tokens"] == 100
    assert doc_b["totals_by_arm"]["a"]["host_cells_without_report"] == []
    assert doc_b["totals_by_arm"]["b"]["instances"] is None
    assert doc_b["totals_by_arm"]["b"]["prompt_tokens"] is None
    assert doc_b["totals_by_arm"]["b"]["fresh_input_share"] is None
    assert doc_b["totals_by_arm"]["b"]["cache_read_share"] is None
    assert doc_b["totals_by_arm"]["b"]["host_cells_without_report"] == ["host1"]
    assert doc_b["totals_by_arm"]["b"]["median_duration_seconds"] == 15
    assert doc_b["agent_self_report_only_not_solve_rate"]["b"]["instances"] == 1

    # 2. Negative control: clean arm a missing report.json still fails loudly.
    (repeat_b / "arm-a" / "report.json").unlink()
    failed_out = tmp_path / "failed-report.json"
    failed = run_analyze(runs_b, failed_out)
    assert failed.returncode != 0
    assert "report.json" in failed.stderr
    assert "FileNotFoundError" in failed.stderr
    assert not failed_out.exists()

    # 3. Baseline arm a refused without report.json -> arep is None branch covered.
    runs_a = tmp_path / "refused-a"
    write_host(
        runs_a, "host1", refused_arm="a", durations={"a": 10, "b": 15}, drop_report_arm="a"
    )
    out_a = tmp_path / "report-a.json"
    res_a = run_analyze(runs_a, out_a)
    assert res_a.returncode == 0, res_a.stderr
    doc_a = json.loads(out_a.read_text(encoding="utf-8"))
    assert doc_a["guard_clean_map"]["host1"] == {"a": 0, "b": 1}
    assert doc_a["totals_by_arm"]["a"]["prompt_tokens"] is None
    assert doc_a["totals_by_arm"]["a"]["host_cells_without_report"] == ["host1"]
    assert doc_a["totals_by_arm"]["a"]["median_duration_seconds"] == 10.0
    assert doc_a["paired_prompt_tokens"]["guard_clean_pool"]["b"]["n"] == 0
    assert doc_a["paired_prompt_tokens"]["salvage_all_hosts_pool"]["b"]["n"] == 0

    # 4. Two-host fleet: arm b refused on host1 (no report), clean on host2 -> partial totals + host_cells_without_report.
    runs_two = tmp_path / "two-hosts"
    write_host(
        runs_two, "host1", refused_arm="b", durations={"a": 10, "b": 15}, drop_report_arm="b"
    )
    write_host(
        runs_two, "host2", refused_arm=None, durations={"a": 12, "b": 20}, drop_report_arm=None
    )
    out_two = tmp_path / "report-two.json"
    res_two = run_analyze(runs_two, out_two)
    assert res_two.returncode == 0, res_two.stderr
    doc_two = json.loads(out_two.read_text(encoding="utf-8"))
    assert doc_two["guard_clean_map"] == {
        "host1": {"a": 1, "b": 0},
        "host2": {"a": 1, "b": 1},
    }
    assert doc_two["totals_by_arm"]["b"]["instances"] == 1
    assert doc_two["totals_by_arm"]["b"]["prompt_tokens"] == 50
    assert doc_two["totals_by_arm"]["b"]["host_cells_without_report"] == ["host1"]
    assert doc_two["totals_by_arm"]["b"]["median_duration_seconds"] == 17.5
    assert doc_two["agent_self_report_only_not_solve_rate"]["b"]["instances"] == 2
    assert doc_two["paired_prompt_tokens"]["guard_clean_pool"]["b"]["n"] == 1
    assert doc_two["paired_prompt_tokens"]["salvage_all_hosts_pool"]["b"]["n"] == 1

    # 5. Negative control: present report.json containing JSON null fails loudly instead of looking missing.
    runs_null = tmp_path / "null-report"
    repeat_null = write_host(
        runs_null, "host1", refused_arm=None, durations={"a": 10, "b": 15}, drop_report_arm=None
    )
    (repeat_null / "arm-b" / "report.json").write_text("null\n", encoding="utf-8")
    null_out = tmp_path / "null-report.json"
    null_res = run_analyze(runs_null, null_out)
    assert null_res.returncode != 0
    assert "report.json" in null_res.stderr
    assert "ValueError" in null_res.stderr
    assert not null_out.exists()


def test_provisioned_tokenless_binary_is_rebuilt_incrementally(tmp_path: Path) -> None:
    work = tmp_path / "work"
    binary = work / "tokenless" / "target" / "release" / "tokenless"
    binary.parent.mkdir(parents=True)
    binary.write_text("old-artifact")
    binary.chmod(0o755)
    (work / "logs").mkdir()
    tools = tmp_path / "tools"
    tools.mkdir()
    cargo = tools / "cargo"
    cargo.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$WORK/cargo-calls"\nprintf new-artifact > target/release/tokenless\n'
    )
    cargo.chmod(0o755)
    # The RTK checkout is a path dependency, so the recipe that provisions it has
    # to run before the build; the stub records the order.
    just = tools / "just"
    just.write_text('#!/bin/sh\nprintf "just %s\\n" "$*" >> "$WORK/cargo-calls"\n')
    just.chmod(0o755)
    rtk_manifest = work / "tokenless" / "third_party" / "rtk" / "Cargo.toml"
    rtk_manifest.parent.mkdir(parents=True)
    rtk_manifest.write_text("[package]\n")
    source = (SCRIPTS / "remote_setup.sh").read_text()
    begin = source.index('step "tokenless"')
    end = source.index("# --- 8. headroom venv", begin)
    env = dict(
        os.environ,
        WORK=str(work),
        LOG=str(work / "logs"),
        PATH=f"{tools}:{os.environ['PATH']}",
    )
    result = subprocess.run(
        ["bash", "-c", "step() { :; }; fail() { exit 1; };\n" + source[begin:end]],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert binary.read_text() == "new-artifact"
    calls = (work / "cargo-calls").read_text().splitlines()
    assert calls.index("just setup-rtk") < calls.index("build --release --locked")
    # RTK and TOON are linked in, so nothing else is built or installed.
    assert not [call for call in calls if "manifest-path" in call or "toon" in call]


@pytest.mark.parametrize(
    "refusal,replaced",
    [
        (
            "RTK checkout does not match pinned commit b1c0dc0; run just clean-rtk and retry",
            True,
        ),
        ("fatal: unable to access 'https://github.com/rtk-ai/rtk.git/'", False),
    ],
)
def test_setup_replaces_an_rtk_checkout_only_when_the_recipe_asks(
    tmp_path: Path,
    refusal: str,
    replaced: bool,
) -> None:
    work, tools = tmp_path / "work", tmp_path / "tools"
    (work / "logs").mkdir(parents=True)
    (work / "tokenless" / "third_party" / "rtk").mkdir(parents=True)
    (work / "tokenless" / "third_party" / "rtk" / "Cargo.toml").write_text(
        "[package]\n"
    )
    tools.mkdir()
    (tools / "cargo").write_text(
        "#!/bin/sh\nmkdir -p target/release && : > target/release/tokenless\n"
    )
    # The first setup-rtk refuses; a clean-rtk makes the next one succeed.
    (tools / "just").write_text(
        '#!/bin/sh\nprintf "%s\\n" "$1" >> "$WORK/just-calls"\n'
        'case $1 in clean-rtk) : > "$WORK/cleaned";;\n'
        'setup-rtk) [ -e "$WORK/cleaned" ] || { echo "ERROR: $REFUSAL" >&2; exit 1; };; esac\n'
    )
    for stub in (tools / "cargo", tools / "just"):
        stub.chmod(0o755)
    source = (SCRIPTS / "remote_setup.sh").read_text()
    begin = source.index('step "tokenless"')
    end = source.index("# --- 8. headroom venv", begin)
    env = dict(
        os.environ,
        WORK=str(work),
        LOG=str(work / "logs"),
        REFUSAL=refusal,
        CARGO_HOME=str(tools.parent),
        PATH=f"{tools}:{os.environ['PATH']}",
    )
    result = subprocess.run(
        [
            "bash",
            "-c",
            'step() { :; }; fail() { echo "FAIL:$1"; exit 1; };\n' + source[begin:end],
        ],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    calls = (work / "just-calls").read_text().split()
    if replaced:
        assert result.returncode == 0, result.stdout + result.stderr
        assert calls == ["setup-rtk", "clean-rtk", "setup-rtk"]
    else:
        assert result.returncode != 0 and "FAIL:setup_rtk" in result.stdout
        assert calls == ["setup-rtk"]


def test_evaluation_completion_tracks_predictions(tmp_path: Path) -> None:
    work = tmp_path / "work"
    preds = work / "out" / "repeat-1" / "arm-a" / "run" / "preds.json"
    preds.parent.mkdir(parents=True)
    (preds.parents[2] / "arm-a.backup").mkdir()
    preds.write_text('{"revision":1}')
    (preds.parent / "run_metadata.json").write_text('{"instance_ids":["fixture"]}')
    runner = work / "venv-swe" / "bin" / "swe-runner"
    runner.parent.mkdir(parents=True)
    runner.write_text("""#!/bin/sh
while [ "$#" -gt 0 ]; do
    case "$1" in
        --predictions) predictions=$2; shift 2 ;;
        --output) output=$2; shift 2 ;;
        --run-id) run_id=$2; shift 2 ;;
        *) shift ;;
    esac
done
cat "$predictions" > "$output/scored.json"
mkdir -p "$output/evaluate"
printf '{"submitted_instances":1,"resolved_ids":["fixture"]}\n' > "$output/evaluate/fixture.$run_id.json"
printf '%s\n' called >> "$L4_REMOTE_WORK/evaluation-calls"
exit "${STUB_EVAL_RC:-0}"
""")
    runner.chmod(0o755)
    env = dict(
        os.environ, L4_REMOTE_WORK=str(work), L4_EVAL_REPEATS="1", L4_EVAL_ARMS=""
    )

    def evaluate(rc: str = "0") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SCRIPTS / "evaluate_all.sh")],
            env=dict(env, STUB_EVAL_RC=rc),
            check=False,
            capture_output=True,
            text=True,
        )

    assert evaluate().returncode == 0
    assert evaluate().returncode == 0
    assert (work / "evaluation-calls").read_text().splitlines() == ["called"]
    preds.write_text('{"revision":2}')
    assert evaluate().returncode == 0
    assert json.loads(
        (work / "eval" / "repeat-1-arm-a" / "scored.json").read_text()
    ) == {"revision": 2}
    assert len((work / "evaluation-calls").read_text().splitlines()) == 2
    spec = importlib.util.spec_from_file_location(
        "l4_solve_review", SCRIPTS / "analyze_solve_rate.py"
    )
    solve = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(solve)
    assert len(solve.load_reports(str(work / "eval"))) == 1
    preds.write_text('{"revision":3}')
    pending, = solve.load_reports(str(work / "eval"))
    assert pending["evaluation_status"] == "unscored"
    assert pending["resolved"] == [] and pending["unscored"] == ["fixture"]
    assert evaluate("1").returncode != 0
    assert solve.load_reports(str(work / "eval")) == [pending]
    assert evaluate().returncode == 0
    assert len(solve.load_reports(str(work / "eval"))) == 1
    assert len((work / "evaluation-calls").read_text().splitlines()) == 4


@pytest.mark.parametrize(
    ("verdict", "retry"),
    [
        ("error_ids", True),
        ("omitted", True),
        ("missing", True),
        ("malformed", True),
        ("unresolved_ids", False),
        ("empty_patch_ids", False),
        ("resolved_ids", False),
    ],
)
def test_evaluation_retry_checks_the_marked_report(
    tmp_path: Path, verdict: str, retry: bool
) -> None:
    work = tmp_path / "work"
    arm = work / "out" / "repeat-1" / "arm-a"
    (arm / "run").mkdir(parents=True)
    # An unsubmitted timeout must not keep a complete evaluation retrying.
    (arm / "selection.json").write_text('{"instance_ids":["case","timeout"]}')
    (arm / "run" / "preds.json").write_text('[{"instance_id":"case"}]')
    runner = work / "venv-swe" / "bin" / "swe-runner"
    runner.parent.mkdir(parents=True)
    runner.write_text("""#!/bin/sh
while [ "$#" -gt 0 ]; do
    case "$1" in
        --output) output=$2; shift 2 ;;
        --run-id) run_id=$2; shift 2 ;;
        *) shift ;;
    esac
done
mkdir -p "$output/evaluate"
echo '{"resolved_ids":["case"]}' > "$output/evaluate/fixture.$run_id.json"
echo "$run_id" >> "$output/calls"
""")
    runner.chmod(0o755)
    env = dict(os.environ, L4_REMOTE_WORK=str(work), L4_EVAL_REPEATS="1", L4_EVAL_ARMS="a")
    cell = work / "eval" / "repeat-1-arm-a"

    def evaluate() -> list[str]:
        subprocess.run(["bash", SCRIPTS / "evaluate_all.sh"], env=env, check=True)
        return (cell / "calls").read_text().splitlines()

    (first,) = evaluate()
    report = cell / "evaluate" / f"fixture.{first}.json"
    # Only a report matching the marker can authorize the skip.
    (report.parent / "fixture.stale.json").write_text('{"resolved_ids":["case"]}')
    if verdict == "missing":
        report.unlink()
    elif verdict == "malformed":
        report.write_text("{")
    else:
        report.write_text(json.dumps({} if verdict == "omitted" else {verdict: ["case"]}))

    calls = evaluate()
    assert len(calls) == (2 if retry else 1)
    assert (cell / ".eval-complete").read_text().split()[1] == calls[-1]
    assert evaluate() == calls


def test_evaluation_complete_treats_null_outcome_lists_as_empty(
    tmp_path: Path,
) -> None:
    run_dir = tmp_path / "out" / "repeat-1" / "arm-a" / "run"
    run_dir.mkdir(parents=True)
    (run_dir.parent / "selection.json").write_text(
        '{"instance_ids":["case"],"attempt_complete":true}'
    )
    (run_dir / "preds.json").write_text('[{"instance_id":"case"}]')
    cell_root = tmp_path / "eval" / "repeat-1-arm-a"
    evaluate = cell_root / "evaluate"
    evaluate.mkdir(parents=True)
    (evaluate / "fixture.run-1.json").write_text(
        json.dumps(
            {
                "resolved_ids": ["case"],
                "unresolved_ids": None,
                "empty_patch_ids": None,
                "error_ids": None,
            }
        )
    )

    solve = load_analysis("analyze_solve_rate")
    assert solve.evaluation_complete(str(run_dir), str(cell_root), "run-1")


@pytest.mark.parametrize(
    "mode",
    ["unreadable", "mismatch", "success", "mktemp-failed", "mv-failed", "directory"],
)
def test_report_retry_cannot_reuse_old_report(tmp_path: Path, mode: str) -> None:
    out = tmp_path / "arm-b"
    out.mkdir()
    stale = {
        "totals": {"instances_with_disagreeing_aggregate": ["stale"]},
        "revision": "old",
    }
    report = out / "report.json"
    if mode == "directory":
        report.mkdir()
    else:
        report.write_text(json.dumps(stale))
    runner = tmp_path / "runner"
    runner.write_text("""#!/bin/sh
while [ "$#" -gt 0 ]; do
    case "$1" in --output) output=$2; shift 2 ;; *) shift ;; esac
done
[ "$REPORT_MODE" = unreadable ] && exit 1
printf '{"totals":{"instances_with_disagreeing_aggregate":["current"]},"revision":"new"}' > "$output"
case "$REPORT_MODE" in mismatch|mv-failed) exit 1 ;; esac
exit 0
""")
    runner.chmod(0o755)
    source = (SCRIPTS / "remote_run.sh").read_text()
    begin = re.search(r"    local report_(?:started|candidate)\n", source).start()
    end = source.index("\n}", begin)
    harness = (
        'if [ "$REPORT_MODE" = mktemp-failed ]; then mktemp() { return 1; }; fi\n'
        'if [ "$REPORT_MODE" = mv-failed ]; then mv() { return 1; }; fi\n'
        'note() { printf "%s\\n" "$*"; }; run_report() { local ok=1 arm=b;\n'
        + source[begin:end]
        + "\n}; run_report"
    )
    result = subprocess.run(
        ["bash", "-c", harness],
        check=False,
        capture_output=True,
        text=True,
        env=dict(
            os.environ,
            out=str(out),
            RUNNER=str(runner),
            SUMMARY=str(tmp_path / "summary"),
            REPORT_MODE=mode,
        ),
    )
    publication_failed = mode in ("mktemp-failed", "mv-failed", "directory")
    failed = mode == "unreadable" or publication_failed
    assert result.returncode == int(failed), result.stderr
    assert ("token-report instance exclusions" in result.stdout) == (mode == "mismatch")
    if publication_failed:
        if mode == "directory":
            assert not list(report.iterdir())
        else:
            assert json.loads(report.read_text()) == stale
        # Feed the real writer's notice to the reader, as in a failed sweep.
        repeat = write_flagged_repeat(tmp_path, result.stdout.strip(), bad_agrees=True)
        rejected = repeat / "arm-b" / "report.json"
        rejected.unlink()
        if mode == "directory":
            rejected.mkdir()
        analysis = load_analysis()
        analysis.ARMS = ["a", "b"]
        runs, hosts = str(tmp_path), {"host1": "host1"}
        clean = analysis.guard_clean(runs, hosts, 1)
        assert clean["host1"] == {"a": 1, "b": 0}
        pools = analysis.paired_pools(runs, hosts, clean, ["b"])
        assert pools["guard_clean_pool"]["b"]["n"] == 0
        assert pools["salvage_all_hosts_pool"]["b"]["n"] == 0
        totals = analysis.totals(runs, hosts, clean)
        assert totals["b"]["host_cells_without_report"] == ["host1"]
        assert totals["b"]["prompt_tokens"] is None
        if mode == "directory":
            with pytest.raises(IsADirectoryError):
                analysis.load_arm(runs, hosts, "host1", "b")
        assert not list(out.glob(".token-report.*"))
    elif mode == "unreadable":
        assert json.loads(report.read_text()) == stale
        assert (
            f"token-report refused arm b; see {tmp_path / 'summary'}" in result.stdout
        )
    else:
        assert json.loads(report.read_text())["revision"] == "new"


@pytest.mark.parametrize(
    "script",
    ["remote_sync.sh", "remote_setup.sh", "remote_verify.sh", "remote_fleet.sh"],
)
@pytest.mark.parametrize("explicit", [False, True])
def test_ssh_uses_default_identity_unless_key_is_explicit(
    tmp_path: Path, script: str, explicit: bool
) -> None:
    source = (SCRIPTS / script).read_text()
    start = source.index("SSH_OPTS=(")
    end = source.index("\nfi", start) + len("\nfi")
    key = tmp_path / "explicit-key"
    key.write_text("fixture-not-a-real-private-key")
    env = dict(os.environ)
    env.pop("L4_SSH_KEY", None)
    if explicit:
        env["L4_SSH_KEY"] = str(key)
    result = subprocess.run(
        [
            "bash",
            "-c",
            source[start:end]
            + '\nprintf "%s\\n" "${SSH_OPTS[@]}"; printf "pw_count=%s\\n" "${#SSH_PW[@]}"',
        ],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "StrictHostKeyChecking=yes" in result.stdout
    assert "BatchMode=yes" in result.stdout
    assert "pw_count=0" in result.stdout
    assert "UserKnownHostsFile=/dev/null" not in result.stdout
    assert ("IdentitiesOnly=yes" in result.stdout) == explicit
    assert (str(key) in result.stdout) == explicit


def test_model_snapshot_and_memory_isolation_are_shared_by_every_arm() -> None:
    configs = SCRIPTS.parent / "configs"
    for path in configs.glob("arm-*.json"):
        document = json.loads(path.read_text())
        assert (
            document["agents"]["defaults"]["model"]["primary"]
            == "bench-qwen/qwen3.8-max-0902"
        )
        provider = document["models"]["providers"]["bench-qwen"]
        assert provider["apiKey"] == "${DASHSCOPE_API_KEY}"
        assert provider["models"][0]["id"] == "qwen3.8-max-0902"
        assert "cost" not in provider["models"][0]
        assert document["plugins"]["slots"]["memory"] == "none"
    assert len(list(configs.glob("arm-*.json"))) == 6


@pytest.mark.parametrize("channel,expected", [("stable", 1), ("canary", 0), ("dev", 0)])
def test_interceptor_arm_does_not_silently_run_on_a_disabled_rollout(
    channel: str, expected: int
) -> None:
    source = (SCRIPTS / "remote_run.sh").read_text()
    start = source.index("arm_spec() {")
    end = source.index("\n}", start) + len("\n}")
    result = subprocess.run(
        [
            "bash",
            "-c",
            'die() { printf "%s\\n" "$*" >&2; exit 1; };\n'
            + source[start:end]
            + '\narm_spec d; printf "%s\\n" "${PFLAGS[@]}"',
        ],
        env=dict(os.environ, HEADROOM_ROLLOUT_CHANNEL=channel),
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == expected, result.stderr
    if expected == 0:
        assert "--intercept-tool-results" in result.stdout


def test_proxy_default_mode_expectation_matches_current_cache_default() -> None:
    source = (SCRIPTS / "remote_run.sh").read_text()
    harness = ""
    for name in ("arm_expect_present", "arm_expect_absent"):
        start = source.index(f"{name}() {{")
        harness += source[start : source.index("\n}", start) + len("\n}")] + "\n"
    for arm in "cdef":
        result = subprocess.run(
            [
                "bash",
                "-c",
                harness
                + f"arm_expect_present {arm}; echo ---; arm_expect_absent {arm}",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0
        present, absent = (part.split() for part in result.stdout.split("---"))
        # The refreshed proxy defaults to cache mode with code-aware compression on.
        assert (
            "Mode:[[:space:]]+token" in absent
            and "Code-Aware:[[:space:]]+DISABLED" in absent
        )
        assert not set(present) & set(absent)
        if arm == "c":
            assert set(present) == {
                "Mode:[[:space:]]+cache",
                "Code-Aware:[[:space:]]+ENABLED",
            }


def code_lines(script: str) -> list[str]:
    return [
        line
        for line in (SCRIPTS / script).read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


@pytest.mark.parametrize("script", HOST_SCRIPTS)
def test_host_scripts_never_touch_the_host_users_installation(script: str) -> None:
    # The benchmark shares its host with a user's own OpenClaw and tokenless.
    # Comments may name these locations (to say they are left alone); code may not.
    forbidden = (
        "/root/.openclaw",
        "/root/.tokenless",
        "/root/.cargo",
        "/root/.bashrc",
        "/root/.local",
        "/opt/node",
        "/usr/local/bin/",
        "dnf install",
        "yum install",
        "npm install -g --prefix /usr",
    )
    offending = [
        line for line in code_lines(script) for item in forbidden if item in line
    ]
    assert offending == []
    assert any("l4_env.sh" in line for line in code_lines(script)), (
        "must source the shared environment"
    )


def test_shared_environment_resolves_only_workspace_binaries_and_state(
    tmp_path: Path,
) -> None:
    work = tmp_path / "w"
    result = subprocess.run(
        ["bash", "-c", f'. "{SCRIPTS / "l4_env.sh"}" "{work}"; env'],
        env={
            "PATH": "/root/.local/bin:/root/.nvm/versions/node/v26.1.0/bin:/usr/bin:/bin",
            "HOME": "/root",
        },
        check=True,
        capture_output=True,
        text=True,
    )
    env = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    home = f"{work}/home"
    assert env["HOME"] == home
    path = env["PATH"].split(":")
    assert path[:2] == [f"{home}/.local/bin", f"{work}/node/bin"]
    assert not any(entry.startswith("/root") for entry in path)
    assert env["TOKENLESS_DATA_DIR"] == f"{home}/.tokenless"
    share = f"{home}/.local/share/anolisa/adapters/tokenless"
    assert env["TOKENLESS_TOOL_READY_SPEC"] == f"{share}/common/tool-ready-spec.json"
    assert env["TOKENLESS_ENV_FIX_SCRIPT"] == f"{share}/common/tokenless-env-fix.sh"
    assert (
        env["TOKENLESS_COMPRESSION_ENABLED"],
        env["TOKENLESS_STATS_ENABLED"],
        env["TOKENLESS_SLS_ENABLED"],
    ) == ("1", "1", "0")
    assert (env["CARGO_HOME"], env["RUSTUP_HOME"]) == (
        f"{work}/cargo",
        f"{work}/rustup",
    )
    assert env["L4_OPENCLAW_VERSION"] == "2026.8.2"


@pytest.mark.parametrize("makeflags", ["", "w"])
def test_shared_environment_matches_where_the_component_installs(
    tmp_path: Path,
    makeflags: str,
) -> None:
    # l4_env.sh hard-codes the user-profile layout; this ties it to the Makefile
    # the setup actually runs, so a layout change cannot silently send the
    # plugin to a host-wide binary.
    home = tmp_path / "home"
    home.mkdir()
    printer = tmp_path / "print.mk"
    printer.write_text("print-layout:\n\t@echo $(SHARE_DIR) $(BINDIR)\n")
    # 嵌套 make 会继承 -w；机器可读 stdout 必须显式关闭目录提示。
    result = subprocess.run(
        [
            "make",
            "-s",
            "-f",
            "Makefile",
            "-f",
            str(printer),
            "--no-print-directory",
            "print-layout",
            f"HOME={home}",
            "INSTALL_PROFILE=user",
        ],
        cwd=TOKENLESS,
        env=dict(os.environ, MAKEFLAGS=makeflags),
        check=True,
        capture_output=True,
        text=True,
    )
    share, bindir = result.stdout.split()
    assert share == f"{home}/.local/share/anolisa/adapters/tokenless"
    assert bindir == f"{home}/.local/bin"
    for name in ("tool-ready-spec.json", "tokenless-env-fix.sh"):
        assert (TOKENLESS / "adapters" / "tokenless" / "common" / name).is_file()


@pytest.mark.parametrize("switch,expected", [("1", ["--log-messages"]), ("0", [])])
def test_proxy_message_logging_follows_the_capture_switch(
    switch: str, expected: list[str]
) -> None:
    source = (SCRIPTS / "remote_run.sh").read_text()
    start = source.index("L4_CAPTURE_TOOL_RESULTS=${")
    end = source.index("SWEEP=$W/out/repeat-", start)
    result = subprocess.run(
        [
            "bash",
            "-c",
            source[start:end]
            + 'printf "%s\\n" ${CAPTURE_FLAGS[@]+"${CAPTURE_FLAGS[@]}"}',
        ],
        env=dict(os.environ, L4_CAPTURE_TOOL_RESULTS=switch),
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.split() == expected


def run_capture(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "extract_tool_results.py"), *args],
        check=False,
        capture_output=True,
        text=True,
    )


def test_tokenless_capture_keeps_changed_results_from_this_arm_only(
    tmp_path: Path,
) -> None:
    db = tmp_path / "stats.db"
    connection = sqlite3.connect(db)
    connection.execute(
        "CREATE TABLE stats (id INTEGER PRIMARY KEY, timestamp_ns INTEGER, operation TEXT, session_id TEXT, "
        "tool_use_id TEXT, before_text TEXT, after_text TEXT, content_type TEXT, recoverability TEXT, "
        "applied_operations TEXT, before_tokens INTEGER, after_tokens INTEGER)"
    )
    long = "x" * 300
    since_ns = 1_800_000_000 * 10**9
    rows = [
        (
            since_ns - 1,
            "compress-response",
            "django__django-13158-1a2b3c4d",
            "call_old",
            long,
            "short",
        ),
        (
            since_ns + 1,
            "compress-response",
            "django__django-13158-12ab34cd",
            "call_new",
            long,
            "short",
        ),
        (
            since_ns + 2,
            "rewrite-command",
            "django__django-13158-12ab34cd",
            "call_cmd",
            long,
            "short",
        ),
        (
            since_ns + 3,
            "compress-response",
            "django__django-13158-12ab34cd",
            "call_tiny",
            "tiny",
            "t",
        ),
    ]
    connection.executemany(
        "INSERT INTO stats (timestamp_ns, operation, session_id, tool_use_id, before_text, after_text, "
        "content_type, recoverability, applied_operations, before_tokens, after_tokens) "
        "VALUES (?, ?, ?, ?, ?, ?, 'text', 'recoverable', '[]', 75, 1)",
        rows,
    )
    connection.commit()
    instances = tmp_path / "instances.txt"
    instances.write_text("django__django-1315\ndjango__django-13158\n")
    output = tmp_path / "tool-results.json"
    result = run_capture(
        "--arm",
        "b",
        "--since",
        "2027-01-15T08:00:00Z",
        "--output",
        str(output),
        "--stats-db",
        str(db),
        "--instance-list",
        str(instances),
    )
    assert result.returncode == 0, result.stderr
    document = json.loads(output.read_text())
    assert document["changed_results"] == 2
    assert [(row["call_id"], row["instance"]) for row in document["rows"]] == [
        ("call_new", "django__django-13158")
    ]
    assert document["rows"][0]["original"] == long


def test_proxy_capture_pairs_tool_results_by_call_id(tmp_path: Path) -> None:
    original = "line\n" * 80
    request = [
        {"role": "user", "content": "fix the bug"},
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "call_keep", "function": {"name": "exec"}},
                {"id": "call_same", "function": {"name": "read"}},
                {"id": {"invalid": True}, "function": {"name": "read"}},
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_keep",
            "content": [{"type": "text", "text": original}],
        },
        {"role": "tool", "tool_call_id": "call_same", "content": original},
    ]
    # The proxy dropped the user message, so pairing by position would misalign.
    compressed = [
        request[1],
        {
            "role": "tool",
            "tool_call_id": "call_keep",
            "content": "line\n[78 lines omitted, hash=abc]",
        },
        request[3],
    ]
    log = tmp_path / "proxy.jsonl"
    log.write_text(
        "\n".join(
            json.dumps(entry)
            for entry in (
                {
                    "timestamp": "2027-01-15T07:59:00+00:00",
                    "request_messages": request,
                    "compressed_messages": compressed,
                },
                {
                    "timestamp": "2027-01-15T08:01:00+00:00",
                    "request_messages": request,
                    "compressed_messages": compressed,
                    "transforms_applied": ["smart_crusher"],
                },
                "not json",
            )
        )
        + "\nnot json\n"
    )
    store = (
        tmp_path
        / "profiles"
        / "astropy__astropy-12907"
        / "agents"
        / "main"
        / "agent"
        / "openclaw-agent.sqlite"
    )
    store.parent.mkdir(parents=True)
    connection = sqlite3.connect(store)
    connection.execute(
        "CREATE TABLE transcript_events (session_id TEXT, seq INTEGER, event_json TEXT)"
    )
    connection.execute(
        "INSERT INTO transcript_events VALUES ('s', 1, ?)",
        (json.dumps({"message": {"role": "toolResult", "toolCallId": "call_keep"}}),),
    )
    connection.commit()
    instances = tmp_path / "instances.txt"
    instances.write_text("astropy__astropy-12907\n")
    output = tmp_path / "tool-results.json"
    result = run_capture(
        "--arm",
        "c",
        "--since",
        "2027-01-15T08:00:00Z",
        "--output",
        str(output),
        "--proxy-log",
        str(log),
        "--instance-list",
        str(instances),
        "--profiles-dir",
        str(tmp_path / "profiles"),
    )
    assert result.returncode == 0, result.stderr
    rows = json.loads(output.read_text())["rows"]
    assert [(row["call_id"], row["tool_name"], row["instance"]) for row in rows] == [
        ("call_keep", "exec", "astropy__astropy-12907")
    ]
    assert rows[0]["original"] == original and "omitted" in rows[0]["compressed"]
    assert rows[0]["transforms_applied"] == ["smart_crusher"]


@pytest.mark.parametrize(
    ("before", "after", "expected", "unpaired"),
    [
        (
            [("shared", "same"), ("shared", "another"), ("unique", "full")],
            [("unique", "short"), ("shared", "same")],
            [("full", "short")],
            2,
        ),
        (
            [("shared", "same"), ("unique", "full")],
            [("unique", "short"), ("shared", "same"), ("shared", "another")],
            [("full", "short")],
            1,
        ),
        (
            [("shared", "first"), ("unique", "full"), ("shared", "second")],
            [("unique", "short"), ("shared", "first"), ("shared", "second")],
            [("full", "short")],
            2,
        ),
        ([("unique", "full")], [(None, "short")], [], 1),
        ([(None, "full")], [("unique", "short")], [], 1),
        ([(None, "full")], [(None, "short")], [("full", "short")], 0),
        ([({"invalid": True}, "full")], [(None, "short")], [], 1),
        (
            [(None, "ambiguous"), ("unique", "full")],
            [(["invalid"], "unrelated"), ("unique", "short")],
            [("full", "short")],
            1,
        ),
        ([(None, "first"), (None, "second")], [(None, "short")], [], 2),
    ],
    ids=[
        "duplicate-in-request",
        "duplicate-in-compressed",
        "duplicate-in-both",
        "request-id-only",
        "compressed-id-only",
        "positional-without-ids",
        "malformed-request-id",
        "malformed-compressed-id-with-valid-pair",
        "unequal-lengths-without-ids",
    ],
)
def test_proxy_capture_requires_unambiguous_tool_result_pairs(
    tmp_path: Path,
    before: list[tuple[object, str]],
    after: list[tuple[object, str]],
    expected: list[tuple[str, str]],
    unpaired: int,
) -> None:
    def messages(entries: list[tuple[object, str]]) -> list[dict]:
        return [
            {"role": "tool", "tool_call_id": call_id, "content": text}
            for call_id, text in entries
        ]

    log = tmp_path / "proxy.jsonl"
    log.write_text(
        json.dumps(
            {
                "timestamp": "2027-01-15T08:01:00Z",
                "request_messages": messages(before),
                "compressed_messages": messages(after),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    output = tmp_path / "tool-results.json"
    result = run_capture(
        "--arm",
        "c",
        "--since",
        "2027-01-15T08:00:00Z",
        "--output",
        str(output),
        "--proxy-log",
        str(log),
        "--min-chars",
        "0",
    )
    assert result.returncode == 0, result.stderr
    captured = json.loads(output.read_text(encoding="utf-8"))
    pairs = [(row["original"], row["compressed"]) for row in captured["rows"]]
    assert pairs == expected
    assert captured["changed_results"] == len(expected)
    assert captured["unpaired_tool_results"] == unpaired
    assert f"{unpaired} original tool results unpaired" in result.stdout


def test_capture_reports_a_missing_source_instead_of_an_empty_sample(
    tmp_path: Path,
) -> None:
    result = run_capture(
        "--arm",
        "b",
        "--since",
        "2027-01-15T08:00:00Z",
        "--output",
        str(tmp_path / "out.json"),
        "--stats-db",
        str(tmp_path / "absent.db"),
    )
    assert result.returncode == 1
    assert not (tmp_path / "out.json").exists()


def write_agent_store(profile: Path, turns: list[tuple[int, int, int]]) -> None:
    store = profile / "agents" / "main" / "agent" / "openclaw-agent.sqlite"
    store.parent.mkdir(parents=True)
    connection = sqlite3.connect(store)
    connection.execute(
        "CREATE TABLE transcript_events (session_id TEXT, seq INTEGER, event_json TEXT)"
    )
    connection.execute("CREATE TABLE trajectory_runtime_events (event_json TEXT)")
    for seq, (fresh, cached, out) in enumerate(turns):
        usage = {"input": fresh, "cacheRead": cached, "output": out}
        connection.execute(
            "INSERT INTO transcript_events VALUES ('s', ?, ?)",
            (seq, json.dumps({"message": {"role": "assistant", "usage": usage}})),
        )
    connection.commit()


@pytest.mark.parametrize(
    ("disputed", "listed", "retained"),
    [
        pytest.param(set(), set(), {"first", "second"}, id="clean"),
        pytest.param({"second"}, {"second"}, {"first"}, id="partial"),
        pytest.param(
            {"first", "second"}, {"first", "second"}, set(), id="all-excluded"
        ),
        pytest.param({"second"}, None, {"first"}, id="missing-list"),
        pytest.param({"second"}, set(), {"first"}, id="empty-list"),
        pytest.param({"second"}, {"first"}, set(), id="independent-exclusions"),
    ],
)
@pytest.mark.parametrize("shared_host", [False, True], ids=["two-hosts", "one-host"])
def test_absolute_arm_usage_excludes_disagreeing_transcripts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    disputed: set[str],
    listed: set[str] | None,
    retained: set[str],
    shared_host: bool,
) -> None:
    monkeypatch.syspath_prepend(str(SWE_RUNNER_SRC))
    from swe_runner.trace_extraction.openclaw_sqlite import build_usage_report

    runs = tmp_path / "runs"
    measurements = {"first": (10, 30, 4), "second": (800, 0, 20)}
    for index, (case, (fresh, cached, output)) in enumerate(measurements.items(), 1):
        repeat = runs / f"host{1 if shared_host else index}" / "out/repeat-1"
        arm = repeat / "arm-a"
        profile = arm / "run/openclaw-profiles" / case
        write_agent_store(profile, [(fresh, cached, output)])
        store = profile / "agents/main/agent/openclaw-agent.sqlite"
        if case in disputed or case == "second":
            usage = {
                "input": fresh + int(case in disputed),
                "cacheRead": cached,
                "output": output,
            }
            with sqlite3.connect(store) as connection:
                connection.execute(
                    "INSERT INTO trajectory_runtime_events VALUES (?)",
                    (json.dumps({"type": "model.completed", "data": {"usage": usage}}),),
                )
        results = arm / "run/results"
        results.mkdir(exist_ok=True)
        (results / f"{case}.json").write_text(
            json.dumps({"instance_id": case, "duration_seconds": 12}), encoding="utf-8"
        )

    dispute_key = "instances_with_disagreeing_aggregate"
    for arm in runs.glob("*/out/repeat-1/arm-a"):
        raw = build_usage_report(arm="a", profiles_root=arm / "run/openclaw-profiles")
        cases = set(raw["instances"])
        assert raw["totals"]["prompt_tokens"] == sum(sum(measurements[case][:2]) for case in cases)
        assert raw["totals"][dispute_key] == sorted(cases & disputed)
        # A collected snapshot can omit the summary list or disagree with the rows.
        if listed is None:
            del raw["totals"][dispute_key]
        else:
            raw["totals"][dispute_key] = sorted(cases & listed)
        (arm / "report.json").write_text(json.dumps(raw), encoding="utf-8")
        (arm.parent / "sweep-summary.txt").write_text(
            f"[sweep] sweep repeat=1 arms=a instances={len(cases)}\n"
            "[sweep] all arms produced evidence-backed results\n",
            encoding="utf-8",
        )

    destination = tmp_path / "analysis.json"
    subprocess.run(
        [
            sys.executable, str(SCRIPTS / "analyze_runs.py"),
            "--runs", str(runs), "--out", str(destination),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    measured = json.loads(destination.read_text(encoding="utf-8"))["totals_by_arm"]["a"]
    valid = [measurements[case] for case in retained]
    fresh = sum(values[0] for values in valid)
    cached = sum(values[1] for values in valid)
    assert measured["prompt_tokens"] == fresh + cached
    assert measured["requests"] == measured["instances"] == len(valid)
    assert measured["input_tokens"] == fresh
    assert measured["cache_read_tokens"] == cached
    assert measured["output_tokens"] == sum(values[2] for values in valid)
    assert measured["excluded_billing_instances"] == len(measurements) - len(retained)
    assert measured["cache_read_share"] == (round(cached / (fresh + cached), 4) if valid else None)
    assert measured["median_duration_seconds"] == 12


@pytest.mark.parametrize("cap,expected_rc", [("100", 0), ("6.4", 3)])
def test_pilot_ledger_prices_live_stores_and_stops_below_the_cap(
    tmp_path: Path, cap: str, expected_rc: int
) -> None:
    assert (SWE_RUNNER_SRC / "swe_runner").is_dir(), (
        "billing regression needs the real runner"
    )
    sys.path.insert(0, str(SWE_RUNNER_SRC))
    importlib.import_module("swe_runner.trace_extraction.openclaw_sqlite")
    sweep = tmp_path / "out" / "repeat-1"
    profiles = sweep / "arm-a" / "run" / "openclaw-profiles"
    write_agent_store(
        profiles / "django__django-13158",
        [(60_000, 240_000, 4_000), (40_000, 160_000, 6_000)],
    )
    # An instance that has only just started has a profile but no store yet.
    (sweep / "arm-b" / "run" / "openclaw-profiles" / "django__django-12284").mkdir(
        parents=True
    )
    source = (SCRIPTS / "run_pilot.sh").read_text()
    start = source.index("ledger() {")
    end = source.index("\nPY\n}", start) + len("\nPY\n}")
    result = subprocess.run(
        ["bash", "-c", source[start:end] + '\nledger; echo "rc=$?"'],
        env=dict(
            os.environ,
            SWEEP=str(sweep),
            CAP=cap,
            MARGIN="0.1",
            L4_ARMS="a,b,c",
            PY_SWE=sys.executable,
            PYTHONPATH=str(SWE_RUNNER_SRC),
        ),
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.stdout.splitlines()[-1] == f"rc={expected_rc}", result.stderr
    ledger = json.loads((sweep / "pilot-cost.json").read_text())
    arm_a = ledger["arms"]["a"]
    # (100k fresh + 400k cached) at 12/M plus 10k output at 36/M; cached at 1.5/M in the discounted view.
    assert arm_a["cost_upper_bound"] == pytest.approx(6.36)
    assert arm_a["cost_with_published_cache_price"] == pytest.approx(2.16)
    assert ledger["arms"]["b"]["instances_started"] == 0
    assert "c" not in ledger["arms"]
    # Arms not reached are estimated at the mean of the measured ones: 6.36 x 3 arms x 48 x 5.
    assert ledger["full_scale_estimate"]["upper_bound"] == pytest.approx(
        6.36 * 3 * 48 * 5
    )


def test_headroom_clone_on_the_host_is_pinned_and_refuses_foreign_trees(
    tmp_path: Path,
) -> None:
    source = (SCRIPTS / "remote_sync.sh").read_text()
    start = source.index("clone_script=$(cat <<'SH'\n") + len(
        "clone_script=$(cat <<'SH'\n"
    )
    script = source[start : source.index("\nSH\n)", start)]
    repo = tmp_path / "headroom-src"
    git = [
        "git",
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "-C",
        str(repo),
    ]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "rust-toolchain.toml").write_text('channel = "1.95.0"\n')
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "pin"], check=True)
    pinned = subprocess.run(
        [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    (repo / "later.txt").write_text("later\n")
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "later"], check=True)

    def clone(dest: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", script, "clone", str(repo), pinned, str(dest)],
            check=False,
            capture_output=True,
            text=True,
        )

    dest = tmp_path / "work" / "headroom"
    first = clone(dest)
    assert first.returncode == 0, first.stderr
    assert pinned in first.stdout and not (dest / "later.txt").exists()
    assert clone(dest).returncode == 0
    (dest / "rust-toolchain.toml").write_text('channel = "stable"\n')
    assert clone(dest).returncode != 0
    foreign = tmp_path / "work" / "foreign"
    foreign.mkdir()
    assert clone(foreign).returncode != 0


@pytest.mark.parametrize("constrained", [False, True])
@pytest.mark.parametrize("revision_known", [False, True])
def test_headroom_venv_honours_the_reference_constraints(
    tmp_path: Path, constrained: bool, revision_known: bool
) -> None:
    work, log, tools, stubs = (
        tmp_path / "work",
        tmp_path / "work" / "logs",
        tmp_path / "tools",
        tmp_path / "stubs",
    )
    log.mkdir(parents=True)
    tools.mkdir()
    stubs.mkdir()
    # `python3 -m venv DIR` yields a venv whose pip records its arguments and whose
    # python fails every import probe, so each install step runs.
    (stubs / "pip").write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\n')
    (stubs / "python").write_text("#!/bin/sh\nexit 1\n")
    (tools / "python3").write_text(
        '#!/bin/sh\nmkdir -p "$3/bin" && cp "$STUBS/pip" "$STUBS/python" "$3/bin/"\n'
    )
    for path in (stubs / "pip", stubs / "python", tools / "python3"):
        path.chmod(0o755)
    (tools / "git").write_text(
        "#!/bin/sh\necho fixture-revision\n"
        if revision_known
        else "#!/bin/sh\nexit 1\n"
    )
    (tools / "git").chmod(0o755)
    constraints = tmp_path / "reference-freeze.txt"
    constraints.write_text("litellm==1.103.10\n")
    source = (SCRIPTS / "remote_setup.sh").read_text()
    begin = source.index('step "headroom venv"')
    end = source.index("# --- 9. swe-runner venv", begin)
    harness = (
        'step() { :; }; fail() { echo "FAIL:$1"; exit 1; };\n'
        'pip_bootstrap() { "$1/bin/pip" install --no-cache-dir --upgrade pip setuptools wheel; };\n'
        + source[begin:end]
    )
    env = dict(
        os.environ,
        WORK=str(work),
        LOG=str(log),
        CALLS=str(tmp_path / "calls"),
        STUBS=str(stubs),
        PATH=f"{tools}:{os.environ['PATH']}",
    )
    env.pop("L4_HEADROOM_CONSTRAINTS", None)
    if constrained:
        env["L4_HEADROOM_CONSTRAINTS"] = str(constraints)
    result = subprocess.run(
        ["bash", "-c", harness], env=env, check=False, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr
    calls = (tmp_path / "calls").read_text().splitlines()
    installs = [
        call
        for call in calls
        if "headroom[proxy]" in call or "tree-sitter-language-pack" in call
    ]
    assert len(installs) == 2
    flag = f"-c {log}/headroom_constraints.txt"
    assert all((flag in call) == constrained for call in installs)
    assert (log / "headroom_constraints.txt").exists() == constrained
    assert calls[-1] == "freeze"
    # 已有 native 模块也不能覆盖新的约束；第二次变更必须重新安装。
    (work / "venv-headroom" / "bin" / "python").write_text("#!/bin/sh\nexit 0\n")
    if constrained:
        constraints.write_text("litellm==1.103.11\n")
    else:
        (work / "venv-headroom" / ".l4-reference").write_text("other revision\n")
    retry = subprocess.run(
        ["bash", "-c", harness], env=env, check=False, capture_output=True, text=True
    )
    assert retry.returncode == 0, retry.stdout + retry.stderr
    assert (tmp_path / "calls").read_text().count("headroom[proxy]") == 2
    (work / "venv-headroom" / "bin" / "python").write_text("#!/bin/sh\nexit 0\n")
    stable = subprocess.run(
        ["bash", "-c", harness], env=env, capture_output=True, text=True
    )
    assert stable.returncode == 0, stable.stdout + stable.stderr
    assert (tmp_path / "calls").read_text().count("headroom[proxy]") == (
        2 if revision_known else 3
    )


@pytest.mark.parametrize(
    "installed,config_stamp,npm_spec,failure",
    [
        ("2026.11.1", None, "openclaw@2026.8.2", None),
        ("2026.8.2", "2026.8.2", None, None),
        ("2026.8.2", "2026.11.1", None, "FAIL:openclaw_config_from_other_release"),
    ],
)
def test_setup_installs_the_pinned_openclaw_and_refuses_a_foreign_config(
    tmp_path: Path,
    installed: str,
    config_stamp: str | None,
    npm_spec: str | None,
    failure: str | None,
) -> None:
    node_bin, log, home = (
        tmp_path / "node" / "bin",
        tmp_path / "logs",
        tmp_path / "home",
    )
    for path in (node_bin, log, home / ".openclaw"):
        path.mkdir(parents=True)
    release = tmp_path / "release"
    release.write_text(installed)
    # The stub npm installs whatever release it is asked for; the stub openclaw
    # reports it in the real banner format.
    (node_bin / "openclaw").write_text(
        '#!/bin/sh\necho "OpenClaw $(cat "$RELEASE") (0965053)"\n'
    )
    (node_bin / "npm").write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\n'
        'for arg; do case $arg in openclaw@*) printf "%s" "${arg#openclaw@}" > "$RELEASE";; esac; done\n'
    )
    for stub in (node_bin / "openclaw", node_bin / "npm"):
        stub.chmod(0o755)
    if config_stamp:
        (home / ".openclaw" / "openclaw.json").write_text(
            json.dumps({"meta": {"lastTouchedVersion": config_stamp}})
        )
    source = (SCRIPTS / "remote_setup.sh").read_text()
    begin = source.index('step "openclaw $L4_OPENCLAW_VERSION"')
    end = source.index("# headroom's openclaw plugin keeps", begin)
    harness = 'step() { :; }; fail() { echo "FAIL:$1"; exit 1; };\n' + source[begin:end]
    env = dict(
        os.environ,
        NODE_DIR=str(node_bin.parent),
        LOG=str(log),
        HOME=str(home),
        RELEASE=str(release),
        CALLS=str(tmp_path / "calls"),
        L4_OPENCLAW_VERSION="2026.8.2",
        PATH=f"{node_bin}:{os.environ['PATH']}",
    )
    result = subprocess.run(
        ["bash", "-c", harness], env=env, check=False, capture_output=True, text=True
    )
    calls = (
        (tmp_path / "calls").read_text().split()
        if (tmp_path / "calls").exists()
        else []
    )
    assert (npm_spec in calls) if npm_spec else calls == []
    if failure:
        assert result.returncode != 0 and failure in result.stdout
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert (log / "openclaw_version.txt").read_text().split()[1] == "2026.8.2"


def test_headroom_clone_requires_an_explicit_revision(tmp_path: Path) -> None:
    result = subprocess.run(
        ["bash", str(SCRIPTS / "remote_sync.sh")],
        env=dict(
            os.environ,
            L4_SSH_HOST="host.invalid",
            HEADROOM_REMOTE_CLONE="/opt/headroom",
            HEADROOM_REV="",
        ),
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1
    assert "HEADROOM_REV" in result.stderr


@pytest.mark.parametrize("partial", ["b", "a,b"])
def test_interrupted_sweep_revokes_previous_clean_verdict(
    tmp_path: Path, partial: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    analysis = load_analysis()
    analysis.ARMS = ["a", "b"]
    repeat = tmp_path / "host1" / "out" / "repeat-1"
    repeat.mkdir(parents=True)
    (repeat / "sweep-summary.txt").write_text(
        "[sweep] sweep repeat=1 arms=a,b instances=1\n"
        "[sweep] all arms produced evidence-backed results\n"
        f"[sweep] sweep repeat=1 arms={partial} instances=1\n"
        "[sweep] --- arm b config=arm-b.json\n"
    )
    with pytest.raises(SystemExit, match="no verdict"):
        analysis.guard_clean(str(tmp_path), {"host1": "host1"}, 1)
    base = repeat / "arm-b"
    (base / "run" / "results").mkdir(parents=True)
    (base / "report.json").write_text(
        json.dumps({"instances": {"case": {"prompt_tokens": 50}}})
    )
    (base / "run" / "results" / "case.json").write_text(
        json.dumps({"instance_id": "case", "success": True})
    )
    repro = load_analysis("analyze_reproducibility")
    assert repro.read_cell(str(tmp_path), "host1", 1, "b") is None


@pytest.mark.parametrize(
    ("root_name", "host", "arm", "decoy_root"),
    [
        ("runs[ab]", "host1-X", "a", "runsa"),
        ("runs", "host1-[Y]", "b", None),
    ],
)
def test_reproducibility_reads_literal_run_paths(
    tmp_path: Path, root_name: str, host: str, arm: str, decoy_root: str | None
) -> None:
    def write_runs(root: Path, host_name: str, arm_name: str, tokens: int) -> None:
        for repeat in (1, 2):
            run = root / host_name / "out" / f"repeat-{repeat}"
            base = run / f"arm-{arm_name}"
            results = base / "run" / "results"
            results.mkdir(parents=True)
            (run / "sweep-summary.txt").write_text(
                f"[sweep] sweep repeat={repeat} arms={arm},{arm}.backup,b[z] instances=1\n"
                "[sweep] all arms produced evidence-backed results\n",
                encoding="utf-8",
            )
            (base / "report.json").write_text(
                json.dumps({"instances": {"case": {"prompt_tokens": tokens}}}),
                encoding="utf-8",
            )
            (results / "case.json").write_text(
                json.dumps(
                    {"instance_id": "case", "success": True, "patch_produced": True}
                ),
                encoding="utf-8",
            )

    runs = tmp_path / root_name
    write_runs(runs, host, arm, 100)
    write_runs(runs, host, arm + ".backup", 200)
    write_runs(runs, host, "b[z]", 300)
    # Explicit paths still treat glob characters literally.
    repro = load_analysis("analyze_reproducibility")
    assert repro.read_cell(str(runs), host, 1, "b[z]")["case"]["prompt_tokens"] == 300
    assert load_analysis().discover_arms(str(runs), {"host": host}) == [arm]
    if decoy_root is not None:
        write_runs(tmp_path / decoy_root, "host2-DECOY", "decoy", 999)

    output = tmp_path / "output" / "reproducibility.json"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "analyze_reproducibility.py"),
            "--runs",
            str(runs),
            "--repeats",
            "1,2",
            "--out",
            str(output),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(output.read_text(encoding="utf-8"))
    host_key = host.split("-", 1)[0]
    assert report["repeats_present_by_arm_host"] == {arm: {host_key: [1, 2]}}
    assert set(report["by_arm"]) == {arm}
    assert report["by_arm"][arm]["instances_compared"] == 1
    assert report["by_arm"][arm]["instances_bit_identical_prompt_tokens"] == 1


@pytest.mark.parametrize("broken", ["mismatch", "unreadable"])
def test_pilot_ledger_refuses_unreliable_usage(tmp_path: Path, broken: str) -> None:
    sweep = tmp_path / "out" / "repeat-1"
    profile = sweep / "arm-a" / "run" / "openclaw-profiles" / "case"
    write_agent_store(profile, [(1_000_000, 0, 0)])
    store = profile / "agents" / "main" / "agent" / "openclaw-agent.sqlite"
    with sqlite3.connect(store) as connection:
        if broken == "mismatch":
            event = {
                "type": "model.completed",
                "data": {"usage": {"input": 5_000_000, "output": 0, "cacheRead": 0}},
            }
            connection.execute(
                "INSERT INTO trajectory_runtime_events VALUES (?)", (json.dumps(event),)
            )
        else:
            connection.execute("DROP TABLE transcript_events")
    source = (SCRIPTS / "run_pilot.sh").read_text()
    begin = source.index("ledger() {")
    end = source.index("\nPY\n}", begin) + len("\nPY\n}")
    result = subprocess.run(
        ["bash", "-c", source[begin:end] + "\nledger"],
        env=dict(
            os.environ,
            SWEEP=str(sweep),
            CAP="300",
            MARGIN="20",
            L4_ARMS="a",
            PY_SWE=sys.executable,
            PYTHONPATH=str(SWE_RUNNER_SRC),
        ),
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode not in (0, 3), result.stdout + result.stderr


@pytest.mark.parametrize("dry", ["0", "1"])
def test_proxy_readiness_never_sends_unmetered_completion(dry: str) -> None:
    source = (SCRIPTS / "remote_run.sh").read_text()
    begin = source.index("start_proxy() {")
    end = source.index("\nstop_proxy()", begin)
    block = source[begin:end]
    assert "/chat/completions" not in block
    assert ': > "$jsonl"' not in block


@pytest.mark.parametrize("rc", [0, 7])
def test_pilot_preserves_sweep_exit_status(tmp_path: Path, rc: int) -> None:
    source = (SCRIPTS / "run_pilot.sh").read_text()
    begin = source.index('\nwait "$SWEEP_PID"')
    ledger_stub = 'ledger() { printf "{}\\n" > "$SWEEP/pilot-cost.json"; echo 1; };\n'
    harness = (
        ledger_stub
        + f"(exit {rc}) &\nSWEEP_PID=$!\nstop_reason=completed\n"
        + source[begin:]
    )
    result = subprocess.run(
        ["bash", "-c", harness],
        env=dict(os.environ, SWEEP=str(tmp_path), PY_SWE=sys.executable),
        check=False,
        capture_output=True,
        text=True,
    )
    # 使用桩账本避免任何真实模型或主机操作。
    assert result.returncode == rc, result.stdout + result.stderr


def test_sync_never_installs_system_packages() -> None:
    code = "\n".join(code_lines("remote_sync.sh"))
    assert "dnf install" not in code and "yum install" not in code


def test_l4_default_workers_preserve_per_instance_proxy_attribution() -> None:
    source = (SCRIPTS / "remote_run.sh").read_text()
    assert "L4_WORKERS=${L4_WORKERS:-1}" in source
    assert "proxy attribution requires L4_WORKERS=1" in source


@pytest.mark.parametrize("phase", ["pre-clean", "run", "post-clean"])
def test_repeats_propagate_failure_without_starting_after_failed_cleanup(
    tmp_path: Path, phase: str
) -> None:
    script = tmp_path / "run_repeats.sh"
    script.write_text((SCRIPTS / "run_repeats.sh").read_text())
    cleaner = tmp_path / "clean_between_repeats.sh"
    cleaner.write_text("""#!/bin/bash
count=0; [ -e "$ROOT/count" ] && count=$(< "$ROOT/count")
count=$((count + 1)); echo "$count" > "$ROOT/count"
[ "$FAIL_PHASE" = pre-clean ] && [ "$count" -eq 1 ] && exit 5
[ "$FAIL_PHASE" = post-clean ] && [ "$count" -eq 2 ] && exit 5
exit 0
""")
    (tmp_path / "remote_run.sh").write_text("""#!/bin/bash
: > "$ROOT/called"
[ "$FAIL_PHASE" = run ] && exit 7
exit 0
""")
    result = subprocess.run(
        ["bash", str(script), "1"],
        env=dict(
            os.environ,
            ROOT=str(tmp_path),
            FAIL_PHASE=phase,
            DASHSCOPE_API_KEY="fixture",
        ),
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert (tmp_path / "called").exists() == (phase != "pre-clean")


def test_capture_includes_toon_and_marks_missing_recovery_as_unobservable(
    tmp_path: Path,
) -> None:
    capture = load_analysis("extract_tool_results")
    db = tmp_path / "stats.db"
    with sqlite3.connect(db) as connection:
        connection.execute(
            "CREATE TABLE stats (id INTEGER, session_id TEXT, tool_use_id TEXT, "
            "before_text TEXT, after_text TEXT, content_type TEXT, recoverability TEXT, "
            "applied_operations TEXT, before_tokens INTEGER, after_tokens INTEGER, "
            "operation TEXT, timestamp_ns INTEGER)"
        )
        connection.execute(
            "INSERT INTO stats VALUES (1, 'case', 'call-1', 'original', 'compact', "
            "'json', 'retrievable', '[\"toon_encoding\"]', 100, 10, 'compress-toon', 20)"
        )
    rows = capture.from_stats(db, 0, "b", capture.Attribution(["case"], None))
    assert len(rows) == 1
    assert rows[0]["original"] == "original"
    assert rows[0]["retrieval"] is None
    assert rows[0]["recovery_observation"] == "unobservable"
    with sqlite3.connect(db) as connection:
        connection.execute(
            "CREATE TABLE retrieve_events (hash TEXT, outcome TEXT, tool_use_id TEXT, "
            "session_id TEXT, timestamp TEXT)"
        )
        connection.execute(
            "INSERT INTO retrieve_events VALUES ('key-1', 'hit', 'retrieve-1', 'case', "
            "'2027-01-15T08:00:00+00:00')"
        )
        connection.execute(
            "INSERT INTO retrieve_events VALUES ('key-2', 'hit', 'retrieve-2', 'other', "
            "'2027-01-15T08:00:00+00:00')"
        )
    rows = capture.from_stats(db, 0, "b", capture.Attribution(["case"], None))
    assert rows[0]["recovery_observation"] == "events_only"
    assert rows[0]["recovery_events"] == [
        {"key": "key-1", "outcome": "hit", "call_id": "retrieve-1"}
    ]
    assert rows[0]["retrieval"] is None


@pytest.mark.parametrize("launched", [True, False])
def test_fleet_reports_launch_failure_to_its_caller(launched: bool) -> None:
    source = (SCRIPTS / "remote_fleet.sh").read_text()
    begin = source.index("phase_run() {")
    end = source.index("\nphase_status()", begin)
    stubs = (
        "HOSTS=(host.invalid); require_keys() { :; }; key_for() { echo fixture; }; "
        "sleep() { :; }; say() { printf '%s\\n' \"$*\"; };\n"
    )
    stubs += (
        "launch_one() { echo LAUNCHED; };\n"
        if launched
        else "launch_one() { return 1; };\n"
    )
    result = subprocess.run(
        ["bash", "-c", stubs + source[begin:end] + "\nphase_run"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == launched


@pytest.mark.parametrize("log_failure", [False, True])
def test_log_collection_failure_cannot_be_hidden(
    tmp_path: Path, log_failure: bool
) -> None:
    source = (SCRIPTS / "remote_fleet.sh").read_text()
    begin = source.index("phase_collect() {")
    end = source.index(
        "\n# ---------------------------------------------------------------------------",
        begin,
    )
    harness = 'HOSTS=(fixture); SSH_PW=(); SSH_OPTS=(); say() { echo "$*"; }; rsh() { return 1; }; scp() { :; };\n'
    harness += (
        'rsync() { case "$*" in *logs/*) return "$LOG_RC";; *) return 0;; esac; };\n'
    )
    result = subprocess.run(
        ["bash", "-c", harness + source[begin:end] + "\nphase_collect"],
        env=dict(
            os.environ,
            WORKSPACE=str(tmp_path),
            L4_REMOTE_WORK="fixture",
            L4_SSH_USER="fixture",
            LOG_RC="1" if log_failure else "0",
        ),
        capture_output=True,
        text=True,
    )
    assert (result.returncode != 0) is log_failure
    assert ("provenance is incomplete" in result.stdout) is log_failure


@pytest.mark.parametrize(
    "arms,workers,expected", [("a,b,c", "4", 1), ("a,b,c", "1", 0), ("a,b", "4", 0)]
)
def test_parallel_counter_attribution_is_rejected_before_any_request(
    arms: str, workers: str, expected: int
) -> None:
    source = (SCRIPTS / "remote_run.sh").read_text()
    begin = source.index('case ",$L4_ARMS," in')
    end = source.index('[ -n "${DASHSCOPE_API_KEY:-}" ]', begin)
    result = subprocess.run(
        ["bash", "-c", "die() { exit 1; };\n" + source[begin:end]],
        env=dict(os.environ, L4_ARMS=arms, L4_WORKERS=workers),
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == expected


def test_capture_maximum_one_never_divides_by_zero() -> None:
    capture = load_analysis("extract_tool_results")
    rows = [
        {"original": "first", "compressed": "a"},
        {"original": "second", "compressed": "b"},
    ]
    assert capture.thin(rows, 1, 0) == rows[:1]


def test_capture_thin_keeps_nul_distinct_tool_result_pairs() -> None:
    capture = load_analysis("extract_tool_results")
    prefix = "path/" * 50
    pairs = [(prefix, "a\0b"), (prefix + "\0a", "b"), (prefix, "a\0b")]
    rows = [
        {"original": original, "compressed": compressed, "call_id": "call_0"}
        for original, compressed in pairs
    ]
    assert [
        (row["original"], row["compressed"]) for row in capture.thin(rows, 400, 200)
    ] == pairs[:2]


def test_proxy_capture_keeps_distinct_calls_with_identical_content(
    tmp_path: Path,
) -> None:
    payload = "x" * 250
    turn1 = {
        "timestamp": "2027-01-15T08:01:00Z",
        "request_messages": [
            {"role": "tool", "tool_call_id": "call_a", "content": payload},
            {"role": "tool", "tool_call_id": "call_b", "content": payload},
        ],
        "compressed_messages": [
            {"role": "tool", "tool_call_id": "call_a", "content": "short"},
            {"role": "tool", "tool_call_id": "call_b", "content": "short"},
        ],
    }
    turn2 = {
        "timestamp": "2027-01-15T08:02:00Z",
        "request_messages": [
            {"role": "tool", "tool_call_id": "call_a", "content": payload},
        ],
        "compressed_messages": [
            {"role": "tool", "tool_call_id": "call_a", "content": "short"},
        ],
    }
    log = tmp_path / "proxy.jsonl"
    log.write_text(
        "\n".join(json.dumps(entry) for entry in (turn1, turn2)) + "\n",
        encoding="utf-8",
    )
    output = tmp_path / "tool-results.json"
    result = run_capture(
        "--arm",
        "c",
        "--since",
        "2027-01-15T08:00:00Z",
        "--output",
        str(output),
        "--proxy-log",
        str(log),
    )
    assert result.returncode == 0, result.stderr
    captured = json.loads(output.read_text(encoding="utf-8"))
    assert captured["changed_results"] == 3
    assert [row["call_id"] for row in captured["rows"]] == ["call_a", "call_b"]


def test_stats_capture_keeps_distinct_sessions_and_calls_with_identical_content(
    tmp_path: Path,
) -> None:
    db = tmp_path / "stats.db"
    payload = "y" * 250
    since_ns = 1_800_000_000 * 10**9
    with sqlite3.connect(db) as connection:
        connection.execute(
            "CREATE TABLE stats (id INTEGER PRIMARY KEY, timestamp_ns INTEGER, operation TEXT, "
            "session_id TEXT, tool_use_id TEXT, before_text TEXT, after_text TEXT, "
            "content_type TEXT, recoverability TEXT, applied_operations TEXT, "
            "before_tokens INTEGER, after_tokens INTEGER)"
        )
        connection.executemany(
            "INSERT INTO stats (timestamp_ns, operation, session_id, tool_use_id, "
            "before_text, after_text, content_type, recoverability, applied_operations, "
            "before_tokens, after_tokens) "
            "VALUES (?, 'compress-response', ?, ?, ?, 'short', 'text', 'recoverable', '[]', 75, 1)",
            [
                (since_ns + 1, "sess-a", "call_1", payload),
                (since_ns + 2, "sess-a", "call_2", payload),
                (since_ns + 3, "sess-b", "call_1", payload),
                (since_ns + 4, "sess-a", "call_1", payload),
            ],
        )
    output = tmp_path / "tool-results.json"
    result = run_capture(
        "--arm",
        "b",
        "--since",
        "2027-01-15T08:00:00Z",
        "--output",
        str(output),
        "--stats-db",
        str(db),
    )
    assert result.returncode == 0, result.stderr
    captured = json.loads(output.read_text(encoding="utf-8"))
    assert captured["changed_results"] == 4
    assert [row["call_id"] for row in captured["rows"]] == ["call_1", "call_2", "call_1"]
    assert all("_session_id" not in row for row in captured["rows"])


@pytest.mark.parametrize("dry", ["0", "1"])
def test_dry_run_never_creates_an_experiment_success_verdict(dry: str) -> None:
    source = (SCRIPTS / "remote_run.sh").read_text()
    begin = source.index('[ "$drift_ok" -eq 1 ] || exit 1')
    result = subprocess.run(
        ["bash", "-c", 'note() { printf "%s\\n" "$*"; };\n' + source[begin:]],
        env=dict(os.environ, drift_ok="1", L4_DRY_RUN=dry, SWEEP="fixture"),
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert ("all arms produced evidence-backed results" in result.stdout) == (
        dry == "0"
    )


def test_report_shared_config_matches_the_snapshot_and_rejects_drift(
    tmp_path: Path,
) -> None:
    analysis = load_analysis()
    config_dir = SCRIPTS.parents[0] / "configs"
    shared = analysis.shared_configuration(str(config_dir))
    assert shared["model"] == "qwen3.8-max-0902"
    assert "cost" not in shared
    assert shared["provider_timeout_seconds"] == 300
    for path in config_dir.glob("arm-*.json"):
        (tmp_path / path.name).write_bytes(path.read_bytes())
    baseline = tmp_path / "arm-a-baseline.json"
    config = json.loads(baseline.read_text())
    config["models"]["providers"]["bench-qwen"]["timeoutSeconds"] = 1
    baseline.write_text(json.dumps(config))
    with pytest.raises(SystemExit, match="disagree"):
        analysis.shared_configuration(str(tmp_path))


@pytest.mark.parametrize(
    ("gap_seconds", "displayed_gaps", "contiguous"),
    [
        pytest.param(-2700, [-2700], False, id="overlap"),
        pytest.param(-0.1, [0], False, id="subsecond-overlap"),
        pytest.param(0, [0], True, id="touching"),
        pytest.param(1800, [1800], True, id="thirty-minute-gap"),
        pytest.param(1800.25, [1800], True, id="rounded-thirty-minute-gap"),
        pytest.param(1801, [1801], False, id="long-gap"),
        pytest.param(None, [], None, id="single-arm"),
    ],
)
def test_run_integrity_contiguity(
    tmp_path: Path,
    gap_seconds: float | None,
    displayed_gaps: list[int],
    contiguous: bool | None,
) -> None:
    analysis = load_analysis()
    first_start = datetime.fromisoformat("2026-11-15T09:00:00+00:00")
    duration = timedelta(hours=1)
    starts = {"a": first_start}
    if gap_seconds is not None:
        starts["b"] = first_start + duration + timedelta(seconds=gap_seconds)

    for arm, started_at in starts.items():
        run_dir = tmp_path / "host1" / "out" / "repeat-1" / f"arm-{arm}" / "run"
        run_dir.mkdir(parents=True)
        (run_dir / "run_metadata.json").write_text(
            json.dumps(
                {
                    "started_at": started_at.isoformat(),
                    "ended_at": (started_at + duration).isoformat(),
                }
            ),
            encoding="utf-8",
        )

    host = analysis.run_integrity(str(tmp_path), {"host1": "host1"})["by_host"]["host1"]
    assert host["inter_arm_gap_seconds"] == displayed_gaps
    assert host["contiguous"] is contiguous


def test_report_runtime_facts_do_not_inherit_authored_defaults(tmp_path: Path) -> None:
    analysis = load_analysis()
    summary = tmp_path / "host1" / "out" / "repeat-1" / "sweep-summary.txt"
    summary.parent.mkdir(parents=True)
    summary.write_text("[sweep] sweep repeat=1 arms=a,b\n")
    assert analysis.invocation_facts(str(tmp_path), {"host1": "host1"})["incomplete"]
    summary.write_text(
        "[sweep] runtime workers=1 timeout=30 pull_registry=registry.invalid\n"
    )
    facts = analysis.invocation_facts(str(tmp_path), {"host1": "host1"})
    assert facts["observed_by_host"]["host1"] == [
        {"workers": 1, "timeout_seconds": 30, "pull_registry": "registry.invalid"}
    ]


def _write_report_host(host: Path, arms: str = "ab", failed: str | None = None) -> None:
    repeat = host / "out" / "repeat-1"
    repeat.mkdir(parents=True)
    verdict = "all arms produced evidence-backed results"
    if failed:
        verdict = f"arms whose evidence did not hold: {failed}"
    (repeat / "sweep-summary.txt").write_text(
        f"[sweep] sweep repeat=1 arms={','.join(arms)} instances=1\n[sweep] {verdict}\n",
        encoding="utf-8",
    )
    case = f"case-{host.name}"
    for arm in arms:
        run = repeat / f"arm-{arm}" / "run"
        (run / "results").mkdir(parents=True)
        tokens = {"a": 100, "b": 50, "c": 75}[arm]
        usage = {"prompt_tokens": tokens, "requests": 1}
        (run.parent / "report.json").write_text(
            json.dumps({"instances": {case: usage}}), encoding="utf-8"
        )
        (run / "results" / f"{case}.json").write_text(
            json.dumps({"instance_id": case, "success": True, "patch_produced": True}),
            encoding="utf-8",
        )
        (run / "run_metadata.json").write_text(
            '{"started_at":"2025-01-01T23:59:00Z","ended_at":"2025-01-02T00:00:00Z"}',
            encoding="utf-8",
        )
    evidence = repeat / "arm-b" / "run" / "openclaw-tokenless-evidence"
    evidence.mkdir()
    (evidence / f"{case}.json").write_text('{"strong":true}', encoding="utf-8")


@pytest.mark.parametrize("arm", ["a", "b"])
def test_failed_retry_before_arm_marker_revokes_previous_evidence(
    tmp_path: Path, arm: str
) -> None:
    analysis = load_analysis()
    analysis.ARMS = ["a", "b"]
    hosts = {"host1": "host1", "host2": "host2"}
    for host in hosts:
        _write_report_host(tmp_path / host)
    # Archiving run/ can fail before remote_run.sh logs the new arm marker.
    summary = tmp_path / "host1/out/repeat-1/sweep-summary.txt"
    summary.write_text(
        "[sweep] sweep repeat=1 arms=a,b instances=1\n"
        "[sweep] --- arm a config=a.json\n"
        "[sweep] --- arm b config=b.json\n"
        "[sweep] all arms produced evidence-backed results\n"
        f"[sweep] sweep repeat=1 arms={arm} instances=1\n"
        f"[sweep] arms whose evidence did not hold: {arm}\n",
        encoding="utf-8",
    )

    clean = analysis.guard_clean(str(tmp_path), hosts, 1)
    assert clean["host1"] == {"a": 1, "b": 1} | {arm: 0}
    assert clean["host2"] == {"a": 1, "b": 1}
    pools = analysis.paired_pools(str(tmp_path), hosts, clean, ["b"])
    assert pools["guard_clean_pool"]["b"]["n"] == 1
    assert pools["salvage_all_hosts_pool"]["b"]["n"] == 2


@pytest.mark.parametrize(
    "totals",
    [
        None,
        {"instances_with_disagreeing_aggregate": "bad"},
        {"instances_with_disagreeing_aggregate": [None]},
        {"instances_with_disagreeing_aggregate": [""]},
    ],
)
def test_malformed_disputes_cannot_select_billing_rows(totals: object) -> None:
    analysis = load_analysis()
    with pytest.raises(ValueError, match="totals"):
        analysis.disputed_instances({"totals": totals})


@pytest.mark.parametrize("instances", [None, [], "x"])
def test_malformed_instances_cannot_select_billing_rows(instances: object) -> None:
    analysis = load_analysis()
    with pytest.raises(ValueError, match="instances"):
        analysis.disputed_instances({"instances": instances})


def test_recomputing_disputed_totals_requires_instance_rows(tmp_path: Path) -> None:
    analysis = load_analysis()
    analysis.ARMS[:] = ["a"]
    arm = tmp_path / "host1/out/repeat-1/arm-a"
    arm.mkdir(parents=True)
    report = arm / "report.json"
    totals = {"instances": 1, "prompt_tokens": 120}
    report.write_text(json.dumps({"totals": totals}))
    measured = analysis.totals(str(tmp_path), {"host1": "host1"})["a"]
    assert measured["prompt_tokens"] == 120
    assert measured["excluded_billing_instances"] == 0

    totals["instances_with_disagreeing_aggregate"] = ["bad"]
    report.write_text(json.dumps({"totals": totals}))
    with pytest.raises(ValueError, match="instances"):
        analysis.totals(str(tmp_path), {"host1": "host1"})


@pytest.mark.parametrize("flagged", [False, True])
def test_excluded_count_ignores_absent_ids(tmp_path: Path, flagged: bool) -> None:
    analysis = load_analysis()
    analysis.ARMS[:] = ["a"]
    arm = tmp_path / "host1/out/repeat-1/arm-a"
    arm.mkdir(parents=True)
    rows = {
        "good": {
            "requests": 2,
            "prompt_tokens": 120,
            "input_tokens": 30,
            "cache_read_tokens": 90,
            "output_tokens": 16,
        }
    }
    if flagged:
        rows["bad"] = {"aggregate_agrees": False}
    totals = {
        "instances_with_disagreeing_aggregate": ["bad", "absent"],
        "prompt_tokens": 900,
    }
    (arm / "report.json").write_text(json.dumps({"instances": rows, "totals": totals}))
    measured = analysis.totals(str(tmp_path), {"host1": "host1"})["a"]
    assert measured["instances"] == 1
    assert measured["prompt_tokens"] == 120
    assert measured["excluded_billing_instances"] == len(rows) - 1


def test_only_explicit_false_marks_a_row_disputed() -> None:
    analysis = load_analysis()
    rows = {
        "missing": {},
        "unmeasured": None,
        "no-aggregate": {"aggregate_agrees": None},
        "zero": {"aggregate_agrees": 0},
        "disputed": {"aggregate_agrees": False},
    }
    assert analysis.disputed_instances({"instances": rows}) == {"disputed"}


@pytest.mark.parametrize("disputed_arm", ["a", "b"])
@pytest.mark.parametrize("source", ["bad", "other", "row"])
def test_dispute_signals_filter_only_named_pairs_and_repeats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disputed_arm: str, source: str
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    analysis = load_analysis()
    repro = load_analysis("analyze_reproducibility")
    _write_report_host(tmp_path / "host1")
    repeat = tmp_path / "host1" / "out" / "repeat-1"
    for arm, tokens in (("a", 100), ("b", 800)):
        base = repeat / f"arm-{arm}"
        report = base / "report.json"
        doc = json.loads(report.read_text())
        doc["instances"]["bad"] = {"prompt_tokens": tokens, "requests": tokens // 10}
        if arm == disputed_arm:
            if source == "row":
                doc["totals"] = {}
                doc["instances"]["bad"]["aggregate_agrees"] = False
            else:
                doc["totals"] = {"instances_with_disagreeing_aggregate": [source]}
        report.write_text(json.dumps(doc))
        (base / "run/results/bad.json").write_text(
            '{"instance_id":"bad","success":true,"patch_produced":true}'
        )

    runs = str(tmp_path)
    hosts = {"host1": "host1"}
    clean = {"host1": {"a": 1, "b": 1}}
    pair = analysis.paired(runs, hosts, clean, "b", True)
    cell = repro.read_cell(runs, "host1", 1, disputed_arm)
    if source in ("bad", "row"):
        assert pair["n"] == 1
        assert pair["prompt_token_ratio_median"] == 0.5
        assert pair["requests_ratio_median"] == 1
        assert set(cell) == {"case-host1"}
    else:
        assert pair["n"] == 2
        assert pair["prompt_token_ratio_median"] == 4.25
        assert pair["requests_ratio_median"] == 4.5
        assert set(cell) == {"case-host1", "bad"}


@pytest.mark.parametrize("failed", [None, "b", "a"])
def test_paired_report_reuses_only_identical_host_pools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed: str | None
) -> None:
    analysis = load_analysis()
    _write_report_host(tmp_path / "host1", "abc")
    _write_report_host(tmp_path / "host2", "abc", failed)

    samples = []
    boot_ci = analysis.boot_ci

    def record_interval(values):
        samples.append(len(values))
        return boot_ci(values)

    out = tmp_path / "report.json"
    monkeypatch.setattr(analysis, "boot_ci", record_interval)
    args = ["analyze_runs", "--runs", str(tmp_path), "-o", str(out)]
    monkeypatch.setattr(sys, "argv", args)
    analysis.main()
    pools = json.loads(out.read_text())["paired_prompt_tokens"]
    for target, ratio in (("b", 0.5), ("c", 0.75)):
        guarded = pools["guard_clean_pool"][target]
        all_hosts = pools["salvage_all_hosts_pool"][target]
        assert all_hosts["n"] == 2
        assert all_hosts["prompt_token_ratio_median"] == ratio
        if failed in ("a", target):
            assert guarded["n"] == 1
        else:
            assert guarded == all_hosts
    # One token interval and one request interval per target for the full fleet.
    assert samples.count(2) == 4


@pytest.mark.parametrize("directory", ("runs", "configs", "host"))
def test_run_report_treats_input_directories_as_literal_paths(
    tmp_path: Path, directory: str
) -> None:
    runs = tmp_path / "runs"
    _write_report_host(runs / "host1")
    configs = shutil.copytree(SCRIPTS.parent / "configs", tmp_path / "configs")

    def report(run_dir: Path, config_dir: Path) -> dict:
        out = tmp_path / "report.json"
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "analyze_runs.py"),
                "--runs",
                str(run_dir),
                "--configs-dir",
                str(config_dir),
                "--out",
                str(out),
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(out.read_text(encoding="utf-8"))

    plain = report(runs, configs)
    assert plain["arms_analysed"] == ["a", "b"]
    assert plain["date"] == "2025-01-02"
    assert plain["tokenless_activation_by_host"]["host1"] == {"instances": 1, "strong": 1}
    assert plain["paired_prompt_tokens"]["guard_clean_pool"]["b"]["n"] == 1
    if directory == "runs":
        runs = runs.rename(tmp_path / "runs[copy]")
    elif directory == "configs":
        configs = configs.rename(tmp_path / "configs[copy]")
    else:
        (runs / "host1").rename(runs / "host1-[copy]")
    assert report(runs, configs) == plain


def test_collected_evaluation_keeps_completion_and_predictions(tmp_path: Path) -> None:
    solve = load_analysis("analyze_solve_rate")
    host = tmp_path / "host1"
    preds = host / "out" / "repeat-1" / "arm-a" / "run" / "preds.json"
    preds.parent.mkdir(parents=True)
    preds.write_text('{"case":{"model_patch":"old"}}')
    import hashlib

    digest = hashlib.sha256(preds.read_bytes()).hexdigest()
    evaluation = host / "eval" / "repeat-1-arm-a"
    (evaluation / "evaluate").mkdir(parents=True)
    (evaluation / ".eval-complete").write_text(f"{digest} run-1\n")
    (preds.parent / "run_metadata.json").write_text('{"instance_ids":["case"]}')
    (evaluation / "evaluate" / "model.run-1.json").write_text(
        '{"submitted_instances":1,"resolved_ids":["case"]}'
    )
    assert len(solve.load_reports(str(tmp_path), str(tmp_path))) == 1
    preds.write_text('{"case":{"model_patch":"new"}}')
    pending, = solve.load_reports(str(tmp_path), str(tmp_path))
    assert pending["evaluation_status"] == "unscored"
    assert pending["unscored"] == ["case"] and pending["resolved"] == []
    source = (SCRIPTS / "remote_fleet.sh").read_text()
    assert "$L4_REMOTE_WORK/eval/" in source and '"$dest/eval/"' in source


@pytest.mark.parametrize("changed", [True, False])
def test_preflight_verifies_deployed_plugin_bundle(
    tmp_path: Path, changed: bool
) -> None:
    source = (SCRIPTS / "remote_verify.sh").read_text()
    begin = source.index("plugin_built=$(sha256sum")
    end = source.index("# RTK is linked", begin)
    built = (
        tmp_path
        / "tokenless"
        / "adapters"
        / "tokenless"
        / "openclaw"
        / "dist"
        / "index.js"
    )
    deployed = (
        tmp_path
        / "home"
        / ".openclaw"
        / "extensions"
        / "tokenless"
        / "dist"
        / "index.js"
    )
    for path in (built, deployed):
        path.parent.mkdir(parents=True)
        path.write_text("current bundle")
    if changed:
        deployed.write_text("old bundle")
    result = subprocess.run(
        ["bash", "-c", "pass() { :; }; fail() { exit 1; };\n" + source[begin:end]],
        env=dict(os.environ, WORK=str(tmp_path), HOME=str(tmp_path / "home")),
        check=False,
        capture_output=True,
        text=True,
    )
    assert (result.returncode != 0) == changed


def test_repeat_cleanup_refuses_dirty_containers_without_opt_in(tmp_path: Path) -> None:
    source = (SCRIPTS / "clean_between_repeats.sh").read_text()
    begin = source.index("cids=$(docker ps")
    end = source.index("# Record the volumes", begin)
    result = subprocess.run(
        ["bash", "-c", "docker() { echo existing-container; };\n" + source[begin:end]],
        env=dict(os.environ, W=str(tmp_path), L4_CLEAN_CONTAINERS="0"),
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "cleanup_enabled=0" in (tmp_path / "logs" / "cleanup.provenance").read_text()


def test_l4_regressions_have_an_explicit_ci_entry() -> None:
    makefile = (TOKENLESS / "Makefile").read_text()
    workflow = (TOKENLESS.parents[1] / ".github" / "workflows" / "ci-tokenless.yaml").read_text()
    assert "test-benchmark-l4:" in makefile
    assert "make -C src/tokenless test-benchmark-l4" in workflow


@pytest.mark.parametrize("explicit_runs", (False, True))
def test_solve_rate_retains_collected_host_identity(tmp_path: Path, explicit_runs: bool) -> None:
    solve = load_analysis("analyze_solve_rate")
    # The collection's parent name may contain text that looks like a host ID.
    collected = tmp_path / "archive-host7"
    for host_id in (1, 10):
        host = collected / f"host{host_id}-192.0.2.{host_id}"
        repeat = host / "out" / "repeat-1"
        run = repeat / "arm-a" / "run"
        run.mkdir(parents=True)
        (run.parent / "selection.json").write_text(json.dumps({"instance_ids":[f"case-{host_id}"]}), encoding="utf-8")
        predictions = b"{}"
        (run / "preds.json").write_bytes(predictions)
        evaluation = host / "eval" / "repeat-1-arm-a"
        (evaluation / "evaluate").mkdir(parents=True)
        (evaluation / ".eval-complete").write_text(
            f"{hashlib.sha256(predictions).hexdigest()} run-1\n", encoding="utf-8"
        )
        (evaluation / "evaluate" / "model.run-1.json").write_text(
            json.dumps({"submitted_instances":1,"resolved_ids":[f"case-{host_id}"]}), encoding="utf-8"
        )
        unfinished = repeat / "arm-b"
        unfinished.mkdir()
        (unfinished / "selection.json").write_text(
            json.dumps({"instance_ids":[f"waiting-{host_id}"]}), encoding="utf-8"
        )

    reports = solve.load_reports(str(collected), str(collected) if explicit_runs else None)
    assert sorted((row["host"], row["evaluation_status"]) for row in reports) == [
        ("host1", "scored"),
        ("host1", "unscored"),
        ("host10", "scored"),
        ("host10", "unscored"),
    ]


def test_solve_rate_counts_selected_tasks_without_predictions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    solve = load_analysis("analyze_solve_rate")
    run = tmp_path / "host1" / "out" / "repeat-1" / "arm-a" / "run"
    run.mkdir(parents=True)
    preds = run / "preds.json"
    preds.write_text('{"solved":{"instance_id":"solved","model_patch":"patch"}}')
    (run / "run_metadata.json").write_text('{"instance_ids":["solved","timeout"]}')
    evaluation = tmp_path / "host1" / "eval" / "repeat-1-arm-a"
    (evaluation / "evaluate").mkdir(parents=True)
    digest = hashlib.sha256(preds.read_bytes()).hexdigest()
    (evaluation / ".eval-complete").write_text(f"{digest} run-1\n")
    (evaluation / "evaluate" / "model.run-1.json").write_text(
        '{"submitted_instances":1,"resolved_ids":["solved"]}'
    )
    output = tmp_path / "solve.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "solve",
            "--evals",
            str(tmp_path),
            "--runs",
            str(tmp_path),
            "--out",
            str(output),
        ],
    )
    solve.main()
    result = json.loads(output.read_text())["pooled_by_arm_over_repeats"]["a"]
    assert result["selected"] == 2
    assert result["solve_rate_pct"] == 50.0
    cell = json.loads(output.read_text())["per_repeat_arm"]["repeat1-arma"]
    assert "timeout" in cell["unresolved_ids"]


def test_retry_archives_the_previous_prediction_tree(tmp_path: Path) -> None:
    source = (SCRIPTS / "remote_run.sh").read_text()
    retry = source[
        source.index("run_arm() {") : source.index(
            '    note "--- arm', source.index("run_arm() {")
        )
    ]
    arm_dir = tmp_path / "out" / "repeat-1" / "arm-a"
    prior = arm_dir / "run"
    (prior / "results").mkdir(parents=True)
    (prior / "openclaw-profiles").mkdir()
    (prior / "preds.json").write_text('{"case":{"model_patch":"old-success"}}')
    (prior / "results" / "case.json").write_text('{"success":true}')
    harness = "arm_spec() { CFGNAME=fixture; };\n" + retry + "\n}; run_arm a"
    result = subprocess.run(
        ["bash", "-c", harness],
        capture_output=True,
        text=True,
        env=dict(
            os.environ,
            SWEEP=str(arm_dir.parent),
            W=str(tmp_path),
            LOG=str(tmp_path),
            CFGDIR=str(tmp_path),
            L4_REPEAT="1",
            INSTANCE_IDS="case",
            L4_DRY_RUN="0",
        ),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    archives = list((arm_dir / "previous-attempts").iterdir())
    assert len(archives) == 1
    assert "old-success" in (archives[0] / "preds.json").read_text()
    assert (archives[0] / "results" / "case.json").exists()
    assert (archives[0] / "openclaw-profiles").exists()
    (prior / "results").mkdir(parents=True)
    (prior / "results" / "case.json").write_text(
        '{"success":false,"error":"preparation failed"}'
    )
    assert not (prior / "preds.json").exists()
    assert not (prior / "openclaw-profiles").exists()
    assert (
        tmp_path / "eval" / "repeat-1-arm-a" / ".eval-complete"
    ).read_text().strip() == "pending"
    assert (
        json.loads((arm_dir / "selection.json").read_text())["attempt_complete"]
        is False
    )


@pytest.mark.parametrize("signal_name", ["SIGTERM", "SIGINT"])
def test_cancelled_pilot_reaps_its_detached_sweep(
    tmp_path: Path, signal_name: str
) -> None:
    import signal
    import time

    source = (SCRIPTS / "run_pilot.sh").read_text()
    block = source[source.index('echo "[pilot] $(date -u +%FT%TZ) arms=') :]
    setup = 'ledger() { echo 0; printf "{}" > "$SWEEP/pilot-cost.json"; };\n'
    setup += 'setsid() { exec "$PY_SWE" -c \'import os,sys; os.setsid(); os.execvp(sys.argv[1],sys.argv[1:])\' "$@"; };\n'
    stub = tmp_path / "remote_run.sh"
    stub.write_text("""#!/bin/bash
trap 'exit 0' TERM INT
sleep 60 & child=$!
echo "$BASHPID $child" > "$HERE/pids"
wait "$child"
""")
    (tmp_path / "logs").mkdir()
    instance_list = tmp_path / "instances"
    instance_list.write_text("case\n")
    process = subprocess.Popen(
        ["bash", "-c", setup + block],
        env=dict(
            os.environ,
            HERE=str(tmp_path),
            W=str(tmp_path),
            SWEEP=str(tmp_path),
            POLL="1",
            CAP="100",
            MARGIN="1",
            L4_ARMS="a",
            L4_INSTANCE_LIST=str(instance_list),
            PY_SWE=sys.executable,
            L4_STOP_GRACE_SECS="0.1",
        ),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pids = []
    try:
        deadline = time.monotonic() + 5
        while not (tmp_path / "pids").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (tmp_path / "pids").exists()
        pids = [int(value) for value in (tmp_path / "pids").read_text().split()]
        process.send_signal(getattr(signal, signal_name))
        assert process.wait(timeout=5) != 0
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.killpg(pids[0], 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            pytest.fail("sweep process group survived pilot cancellation")
    finally:
        if process.poll() is None:
            process.kill()
        if pids:
            try:
                os.killpg(pids[0], signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize(
    "finished,predictions,expected",
    [
        (True, None, 0.0),
        (True, {}, 0.0),
        (False, None, None),
        (True, {"case": {}}, None),
    ],
)
def test_zero_prediction_and_unscored_cells_do_not_disappear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    finished: bool,
    predictions: object,
    expected: object,
) -> None:
    solve = load_analysis("analyze_solve_rate")
    arm = tmp_path / "host1" / "out" / "repeat-1" / "arm-a"
    (arm / "run").mkdir(parents=True)
    (arm / "selection.json").write_text(
        json.dumps({"instance_ids": ["case", "timeout"], "attempt_complete": finished})
    )
    if predictions is not None:
        (arm / "run" / "preds.json").write_text(json.dumps(predictions))
    output = tmp_path / "solve.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "solve",
            "--evals",
            str(tmp_path),
            "--runs",
            str(tmp_path),
            "--out",
            str(output),
        ],
    )
    solve.main()
    doc = json.loads(output.read_text())
    assert doc["pooled_by_arm_over_repeats"]["a"]["selected"] == 2
    assert doc["pooled_by_arm_over_repeats"]["a"]["solve_rate_pct"] == expected
    cell = doc["per_repeat_arm"]["repeat1-arma"]
    assert cell["hosts_attempted"] == 1 and cell["hosts_scored"] == 0
    assert cell["unscored_ids"] == (["case", "timeout"] if expected is None else [])


@pytest.mark.parametrize("phase", ["missing", "prior_repeat", "started", "completed"])
def test_cleanup_provenance_is_bound_to_the_current_repeat(
    tmp_path: Path, phase: str
) -> None:
    analysis = load_analysis()
    analysis.REPEAT = 2
    log = tmp_path / "host1" / "logs" / "cleanup.provenance"
    log.parent.mkdir(parents=True)
    if phase != "missing":
        repeat = 1 if phase == "prior_repeat" else 2
        outcome = "started" if phase == "started" else "completed"
        log.write_text(
            f"fixture repeat={repeat} phase=pre outcome=completed\nfixture repeat={repeat} phase=post outcome={outcome}\n"
        )
    prov = analysis.provenance(str(tmp_path), {"host1": "host1"}, {})
    assert prov["cleanup_incomplete"] is (phase != "completed")


def test_config_snapshot_requires_all_executed_arms_and_marks_authored_fields(
    tmp_path: Path,
) -> None:
    analysis = load_analysis()
    analysis.ARMS = ["a", "b"]
    configs = SCRIPTS.parent / "configs"
    baseline = tmp_path / "arm-a-baseline.json"
    baseline.write_bytes((configs / baseline.name).read_bytes())
    with pytest.raises(SystemExit, match="missing executed arms"):
        analysis.shared_configuration(str(tmp_path))
    other = tmp_path / "arm-b-tokenless.json"
    other.write_bytes((configs / other.name).read_bytes())
    for path in (baseline, other):
        doc = json.loads(path.read_text())
        doc["models"]["providers"]["bench-qwen"]["models"][0].pop("contextWindow", None)
        path.write_text(json.dumps(doc))
    shared = analysis.shared_configuration(str(tmp_path))
    assert shared["context_window"] is None
    assert shared["context_window_authored"] is False


def test_disclosure_audit_uses_the_cached_runner_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audit = load_analysis("audit_prompt_disclosure")
    registry_spec = importlib.util.spec_from_file_location(
        "dataset_registry_test",
        SWE_RUNNER_SRC / "swe_runner/common/dataset_registry.py",
    )
    registry = importlib.util.module_from_spec(registry_spec)
    registry_spec.loader.exec_module(registry)
    dataset_stub = ModuleType("datasets")
    requested = []

    def load_dataset(name: str, split: str):
        assert name == registry.get_dataset_name("lite")
        requested.append(name)
        return [
            {
                "instance_id": "case",
                "patch": "diff --git a/file.py b/file.py\n+++ b/file.py\n@@ -0,0 +1 @@\n+fixed",
            }
        ]

    dataset_stub.load_dataset = load_dataset
    monkeypatch.setitem(sys.modules, "datasets", dataset_stub)
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "case").write_text("file.py fixed")
    (tmp_path / "instances").write_text("case\n")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "audit",
            "--instances",
            str(tmp_path / "instances"),
            "--prompts",
            str(tmp_path / "prompts"),
        ],
    )
    audit.main()
    assert requested == ["SWE-bench/SWE-bench_Lite"]


def test_solve_rate_treats_harness_error_ids_as_unscored_not_model_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    solve = load_analysis("analyze_solve_rate")
    selected = ["resolved", "graded_fail", "harness_err", "empty_patch", "timeout"]
    preds_doc = {
        "resolved": {"instance_id": "resolved", "model_patch": "diff --git a/a b/a"},
        "graded_fail": {
            "instance_id": "graded_fail",
            "model_patch": "diff --git a/b b/b",
        },
        "harness_err": {
            "instance_id": "harness_err",
            "model_patch": "diff --git a/c b/c",
        },
        "empty_patch": {"instance_id": "empty_patch", "model_patch": ""},
    }

    def write_repeat(repeat: int, run_id: str, report: dict[str, object]) -> Path:
        run = tmp_path / "host1" / "out" / f"repeat-{repeat}" / "arm-a" / "run"
        run.mkdir(parents=True, exist_ok=True)
        preds = run / "preds.json"
        preds.write_text(json.dumps(preds_doc), encoding="utf-8")
        (run / "run_metadata.json").write_text(
            json.dumps({"instance_ids": selected}), encoding="utf-8"
        )
        evaluation = tmp_path / "host1" / "eval" / f"repeat-{repeat}-arm-a"
        (evaluation / "evaluate").mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(preds.read_bytes()).hexdigest()
        (evaluation / ".eval-complete").write_text(
            f"{digest} {run_id}\n", encoding="utf-8"
        )
        report_path = evaluation / "evaluate" / f"model.{run_id}.json"
        report_path.write_text(json.dumps(report), encoding="utf-8")
        return report_path

    # Repeat 1 has a submitted patch in error_ids (harness obtained no verdict).
    write_repeat(
        1,
        "run-1",
        {
            "submitted_instances": 4,
            "completed_instances": 2,
            "resolved_ids": ["resolved"],
            "unresolved_ids": ["graded_fail"],
            "empty_patch_ids": ["empty_patch"],
            "error_ids": ["harness_err"],
        },
    )
    # Repeat 2 is unaffected and fully graded.
    write_repeat(
        2,
        "run-2",
        {
            "submitted_instances": 4,
            "completed_instances": 3,
            "resolved_ids": ["resolved"],
            "unresolved_ids": ["graded_fail", "harness_err"],
            "empty_patch_ids": ["empty_patch"],
            "error_ids": [],
        },
    )

    output = tmp_path / "solve.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "solve",
            "--evals",
            str(tmp_path),
            "--runs",
            str(tmp_path),
            "--out",
            str(output),
        ],
    )
    solve.main()
    doc = json.loads(output.read_text(encoding="utf-8"))

    r1 = doc["per_repeat_arm"]["repeat1-arma"]
    r2 = doc["per_repeat_arm"]["repeat2-arma"]
    pooled = doc["pooled_by_arm_over_repeats"]["a"]
    failures = {
        row["instance_id"]: row["failed_cells"]
        for row in doc["instances_failing_most_often"]
    }

    assert r1["evaluation_complete"] is False
    assert r1["solve_rate_pct"] is None
    assert r1["hosts_scored"] == 0
    assert r1["unscored_ids"] == ["harness_err"]
    assert r1["error_ids"] == ["harness_err"]
    assert r1["unresolved_ids"] == ["empty_patch", "graded_fail", "timeout"]
    assert r2["evaluation_complete"] is True
    assert r2["solve_rate_pct"] == 20.0
    assert r2["hosts_scored"] == 1
    assert pooled["evaluation_complete"] is False
    assert pooled["solve_rate_pct"] is None
    assert doc["prediction_verification"] == "incomplete"
    assert failures == {
        "empty_patch": 2,
        "graded_fail": 2,
        "timeout": 2,
        "harness_err": 1,
    }

    # A subsequent successful re-grading of repeat 1 restores the normal 20% rate.
    write_repeat(
        1,
        "run-1-retry",
        {
            "submitted_instances": 4,
            "completed_instances": 3,
            "resolved_ids": ["resolved"],
            "unresolved_ids": ["graded_fail", "harness_err"],
            "empty_patch_ids": ["empty_patch"],
            "error_ids": [],
        },
    )
    solve.main()
    restored = json.loads(output.read_text(encoding="utf-8"))
    assert restored["per_repeat_arm"]["repeat1-arma"]["evaluation_complete"] is True
    assert restored["per_repeat_arm"]["repeat1-arma"]["solve_rate_pct"] == 20.0
    assert restored["per_repeat_arm"]["repeat1-arma"]["unscored_ids"] == []
    assert restored["pooled_by_arm_over_repeats"]["a"]["evaluation_complete"] is True
    assert restored["pooled_by_arm_over_repeats"]["a"]["solve_rate_pct"] == 20.0
    assert restored["prediction_verification"] == "current"
    restored_failures = {
        row["instance_id"]: row["failed_cells"]
        for row in restored["instances_failing_most_often"]
    }
    assert restored_failures["harness_err"] == 2


def test_solve_rate_marks_submitted_patch_missing_from_verdicts_as_unscored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    solve = load_analysis("analyze_solve_rate")
    run = tmp_path / "host1" / "out" / "repeat-1" / "arm-a" / "run"
    run.mkdir(parents=True)
    preds = run / "preds.json"
    preds.write_text(
        json.dumps(
            [
                {"instance_id": "resolved", "model_patch": "diff"},
                {"instance_id": "dropped", "model_patch": "diff"},
            ]
        ),
        encoding="utf-8",
    )
    (run / "run_metadata.json").write_text(
        json.dumps({"instance_ids": ["resolved", "dropped", "timeout"]}),
        encoding="utf-8",
    )
    evaluation = tmp_path / "host1" / "eval" / "repeat-1-arm-a"
    (evaluation / "evaluate").mkdir(parents=True)
    digest = hashlib.sha256(preds.read_bytes()).hexdigest()
    (evaluation / ".eval-complete").write_text(f"{digest} run-1\n", encoding="utf-8")
    (evaluation / "evaluate" / "model.run-1.json").write_text(
        json.dumps(
            {
                "submitted_instances": 2,
                "completed_instances": 1,
                "resolved_ids": ["resolved"],
                "error_ids": ["timeout"],
            }
        ),
        encoding="utf-8",
    )
    output = tmp_path / "solve.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "solve",
            "--evals",
            str(tmp_path),
            "--runs",
            str(tmp_path),
            "--out",
            str(output),
        ],
    )
    solve.main()
    doc = json.loads(output.read_text(encoding="utf-8"))
    cell = doc["per_repeat_arm"]["repeat1-arma"]
    assert cell["evaluation_complete"] is False
    assert cell["solve_rate_pct"] is None
    # Submitted patch missing from verdicts is unscored even when unresolved_ids is
    # omitted, while unsubmitted timeout stays unresolved even if listed in error_ids.
    assert cell["unscored_ids"] == ["dropped"]
    assert cell["unresolved_ids"] == ["timeout"]
    assert doc["instances_failing_most_often"] == [
        {"instance_id": "timeout", "failed_cells": 1}
    ]


MISSING = object()


@pytest.mark.parametrize("field", ["success", "patch_produced"])
@pytest.mark.parametrize("value", [True, False, "false", 1, None, MISSING])
@pytest.mark.parametrize("target_arm", ["a", "b"])
def test_result_flags(tmp_path: Path, target_arm: str, field: str, value: object) -> None:
    analysis = load_analysis()
    analysis.ARMS = ["a", "b"]
    repro = load_analysis("analyze_reproducibility")
    hosts = {"host1": "host1"}
    runs = str(tmp_path)
    repeat = tmp_path / "host1/out/repeat-1"
    result = {"instance_id": "case", "success": True, "patch_produced": True}
    for arm in analysis.ARMS:
        base = repeat / f"arm-{arm}"
        (base / "run/results").mkdir(parents=True)
        (base / "report.json").write_text(
            '{"instances":{"case":{"prompt_tokens":10,"requests":1}}}'
        )
        path = base / "run/results/case.json"
        path.write_text(json.dumps(result))
    (repeat / "sweep-summary.txt").write_text(
        "sweep repeat=1 arms=a,b instances=1\nall arms produced evidence-backed results\n"
    )
    path = repeat / f"arm-{target_arm}/run/results/case.json"
    if value is MISSING:
        del result[field]
    else:
        result[field] = value
    path.write_text(json.dumps(result))
    if value is not MISSING and not isinstance(value, bool):
        message = rf"case\.json.*{field}.*boolean, got {value!r}"
        with pytest.raises(SystemExit, match=message):
            analysis.self_report(runs, hosts)
        with pytest.raises(SystemExit, match=message):
            analysis.paired(runs, hosts, None, "b", False)
        with pytest.raises(SystemExit, match=message):
            repro.read_cell(runs, "host1", 1, target_arm)
        return
    expected = value is True
    assert analysis.ok_instance(result) is expected
    assert analysis.self_report(runs, hosts)[target_arm][field + "_self_report"] == int(
        expected
    )
    assert analysis.paired(runs, hosts, None, "b", False)["n"] == int(expected)
    assert repro.read_cell(runs, "host1", 1, target_arm)["case"]["ok"] is expected
    result["openclaw_returncode"] = 1
    path.write_text(json.dumps(result))
    assert analysis.paired(runs, hosts, None, "b", False)["n"] == 0


def summary_output(tmp_path: Path) -> str:
    source = (SCRIPTS / "remote_run.sh").read_text()
    code = source.split('python3 - "$out/run/results"', 1)[1].split("\n", 1)[1].split("\nPY")[0]
    return subprocess.check_output([sys.executable, "-c", code, str(tmp_path)], text=True)


def test_sweep_summary_warns_on_invalid_flags(tmp_path: Path) -> None:
    (tmp_path / "bad.json").write_text('{"success":"false","patch_produced":1}')
    (tmp_path / "good.json").write_text('{"success":true}')
    output = summary_output(tmp_path)
    assert output.count("WARNING") == 2
    assert "instances_completed=1 harness_failures=1" in output


@pytest.mark.parametrize("raw, message", [('{"success":', "unparseable"), ("[]", "expected a JSON object")])
def test_sweep_summary_continues_after_bad_document(tmp_path, raw, message):
    results = tmp_path / "run/results"
    results.mkdir(parents=True)
    (results / "a.json").write_text(raw)
    (results / "b.json").write_text('{"success":true,"patch_produced":1}')
    source = (SCRIPTS / "remote_run.sh").read_text()
    start = source.index('python3 - "$out/run/results"')
    end = source.index('    if [ -n "$PORT" ]', start)
    script = (
        'out=. SUMMARY=summary ok=1\npython3() { "$PYTHON" "$@"; }\n'
        + source[start:end] + '\necho "ok=$ok"'
    )
    output = subprocess.check_output(
        [shutil.which("bash") or "bash", "-c", script], cwd=tmp_path, text=True,
        env={**os.environ, "PYTHON": Path(sys.executable).as_posix()},
    )
    summary = (tmp_path / "summary").read_text()
    assert "[result] ERROR " in summary and f"a.json': {message}" in summary
    assert "[result] WARNING " in summary and "patch_produced" in summary
    assert "instances_completed=1 harness_failures=1" in summary
    assert "ok=0" in output


def write_result(root: Path, arm: str, **fields) -> Path:
    base = root / f"arm-{arm}"
    (base / "run/results").mkdir(parents=True)
    path = base / "run/results/case.json"
    path.write_text(json.dumps({"instance_id": "case", "success": True,
                                "patch_produced": True, **fields}))
    return path


@pytest.mark.parametrize("marker", [
    "all arms produced evidence-backed results",
    "arms whose evidence did not hold: b",
])
def test_unfinished_warning(tmp_path: Path, marker: str) -> None:
    for repeat in (1, 2):
        root = tmp_path / f"host1/out/repeat-{repeat}"
        write_result(root, "a")
        (root / "arm-a/report.json").write_text('{"instances":{"case":{"prompt_tokens":10}}}')
        summary = f"[sweep] sweep repeat={repeat} arms=a,b instances=1\n"
        if repeat == 1:
            bad = write_result(root, "b", patch_produced=marker)
            summary += summary_output(bad.parent)
        else:
            summary += "[sweep] all arms produced evidence-backed results under out\n"
        (root / "sweep-summary.txt").write_text(summary)
    report = tmp_path / "repro.json"
    subprocess.run([sys.executable, str(SCRIPTS / "analyze_reproducibility.py"),
                    "--runs", str(tmp_path), "--repeats", "1,2", "--out", str(report)],
                   check=True, timeout=15)
    doc = json.loads(report.read_text())
    assert doc["repeats_present_by_arm_host"]["a"]["host1"] == [2]
    assert doc["by_arm"]["a"]["instances_compared"] == 0
    analysis = load_analysis()
    analysis.ARMS = ["a", "b"]
    with pytest.raises(SystemExit, match="no verdict"):
        analysis.guard_clean(str(tmp_path), {"host1": "host1"}, 1)


@pytest.mark.parametrize("script", ["analyze_runs.py", "analyze_reproducibility.py"])
@pytest.mark.parametrize("field", ["success", "patch_produced", None])
def test_flag_cli(tmp_path: Path, script: str, field: str | None) -> None:
    root = tmp_path / "host1/out/repeat-1"
    if field is None:
        write_result(root, "a").write_text('{"success":')
    else:
        write_result(root, "a", **{field: "false"})
    (root / "arm-a/report.json").write_text('{"instances":{"case":{"prompt_tokens":10}}}')
    (root / "sweep-summary.txt").write_text(
        "[sweep] sweep repeat=1 arms=a instances=1\n"
        "[sweep] all arms produced evidence-backed results\n"
    )
    report = tmp_path / "previous.json"
    report.write_bytes(b"previous\r\n")
    result = subprocess.run([sys.executable, str(SCRIPTS / script), "--runs", str(tmp_path),
                             "--out", str(report)], capture_output=True, text=True, timeout=15)
    if field is None and script == "analyze_reproducibility.py":
        # Reproducibility analysis skips unreadable result documents (main
        # behavior); only malformed flags abort it.
        assert result.returncode == 0
        assert "skipping unreadable result document" in result.stderr
        assert "case.json" in result.stderr
        return
    assert result.returncode == 1
    message = "unparseable" if field is None else f"{field} must be a JSON boolean, got 'false'"
    assert f"case.json: {message}" in result.stderr
    assert report.read_bytes() == b"previous\r\n"


@pytest.mark.parametrize("field", ["patch_produced", "error"])
@pytest.mark.parametrize("legacy", [True, False])
def test_result_diagnostics_are_not_activation_failures(tmp_path, field, legacy):
    root = tmp_path / "host1/out/repeat-1"
    bad = write_result(root, "b", success=False, **{field: "GUARD FAILED"})
    output = summary_output(bad.parent)
    assert "[result] " in output and "GUARD FAILED" in output
    if legacy:
        output = output.replace("  [result] failed ", "    failed ").replace("[result] ", "")
    summary = root / "sweep-summary.txt"
    prefix = "[sweep] sweep repeat=1 arms=b instances=1\n[sweep] --- arm b\n"
    verdict = "[sweep] arms whose evidence did not hold: b\n"
    analysis = load_analysis()
    analysis.ARMS = ["b"]
    for evidence, expected in [(output, 1), (output + "GUARD FAILED\n", 0)]:
        summary.write_text(prefix + evidence + verdict)
        assert analysis.guard_clean(str(tmp_path), {"host1": "host1"}, 1)["host1"]["b"] == expected


@pytest.mark.parametrize("separator", ["\n", "\u2028", "\x85", "\f"])
def test_evidence_diagnostics_keep_failed_arm_void(tmp_path, separator):
    root = tmp_path / "host1/out/repeat-1"
    root.mkdir(parents=True)
    iid = f"case{separator}[sweep] --- arm b"
    reason = f"probe{separator}[sweep] arms whose evidence did not hold: a"
    (root / "case.json").write_text(json.dumps({
        "instance_id": iid, "strong": False, "reasons": {reason: False},
    }))
    source = (SCRIPTS / "remote_run.sh").read_text()
    code = source.split('python3 - "$kind" "$dir" "$INSTANCE_COUNT"', 1)[1].split("\n", 1)[1].split("\nPY")[0]
    proc = subprocess.run([sys.executable, "-c", code, "tokenless", str(root), "1"],
                          capture_output=True, text=True, timeout=15)
    assert proc.returncode == 1
    assert f"  [evidence] weak because {reason!r} is false: 1" in proc.stdout.splitlines()
    assert f"  [evidence] not strong: {iid!r}" in proc.stdout.splitlines()
    (root / "sweep-summary.txt").write_text(
        "[sweep] sweep repeat=1 arms=a,b instances=1\n[sweep] --- arm a\n[sweep] --- arm b\n"
        + proc.stdout + "[sweep] arms whose evidence did not hold: b\n"
    )
    analysis = load_analysis()
    analysis.ARMS = ["a", "b"]
    assert analysis.guard_clean(str(tmp_path), {"host1": "host1"}, 1)["host1"] == {"a": 1, "b": 0}


@pytest.mark.parametrize("prefix", ["  [evidence] ", "    "])
@pytest.mark.parametrize("detail", ["weak because GUARD FAILED is false: 1", "not strong: GUARD FAILED"])
def test_evidence_diagnostics_ignore_quoted_markers(tmp_path, prefix, detail):
    root = tmp_path / "host1/out/repeat-1"
    root.mkdir(parents=True)
    (root / "sweep-summary.txt").write_text(
        "[sweep] sweep repeat=1 arms=b instances=1\n[sweep] --- arm b\n"
        f"{prefix}{detail}\n[sweep] arms whose evidence did not hold: b\n"
    )
    analysis = load_analysis()
    analysis.ARMS = ["b"]
    assert analysis.guard_clean(str(tmp_path), {"host1": "host1"}, 1)["host1"]["b"] == 1


def test_warning_cannot_start_an_attempt(tmp_path: Path) -> None:
    root = tmp_path / "host1/out/repeat-1"
    write_result(root, "a")
    (root / "arm-a/report.json").write_text('{"instances":{"case":{"prompt_tokens":10}}}')
    bad = write_result(root, "b", success="sweep repeat=1 arms=b instances=1")
    (root / "sweep-summary.txt").write_text(
        "[sweep] sweep repeat=1 arms=a,b instances=1\n" + summary_output(bad.parent)
        + "[sweep] all arms produced evidence-backed results\n"
    )
    repro = load_analysis("analyze_reproducibility")
    assert "case" in repro.read_cell(str(tmp_path), "host1", 1, "a")
    analysis = load_analysis()
    analysis.ARMS = ["a", "b"]
    assert analysis.guard_clean(str(tmp_path), {"host1": "host1"}, 1)["host1"]["a"] == 1
