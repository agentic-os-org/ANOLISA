"""Compare recorded task outcomes without agents, datasets or judge calls."""

import csv
import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts/compare_batch_results.py"
COLUMNS = [
    "task_id",
    "outcome_change",
    "baseline_status",
    "candidate_status",
    "baseline_score",
    "candidate_score",
    "score_delta",
    "baseline_trials",
    "candidate_trials",
    "baseline_error_trials",
    "candidate_error_trials",
]


def task(task_id, passed=None, score=None, error=None, trials=None):
    return {
        "task_id": task_id,
        "avg_passed": passed,
        "avg_score": score,
        "error": error,
        "trials": trials,
    }


def invoke(tmp_path: Path, baseline, candidate, *args: str, ascii_io=False):
    before, after = tmp_path / "baseline.json", tmp_path / "candidate.json"
    before.write_text(json.dumps(baseline, ensure_ascii=False), encoding="utf-8")
    after.write_text(json.dumps(candidate, ensure_ascii=False), encoding="utf-8")
    return run_comparison(before, after, *args, ascii_io=ascii_io), before, after


def run_comparison(
    before: Path, after: Path, *args: str, ascii_io: bool = False
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--baseline",
            str(before),
            "--candidate",
            str(after),
            *args,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        env={**os.environ, **({"PYTHONIOENCODING": "ascii"} if ascii_io else {})},
    )


@pytest.mark.parametrize("side", ["baseline", "candidate"])
def test_deep_metadata_names_the_input_and_preserves_output(
    tmp_path, comparison, monkeypatch, capsys, side
):
    before, after = tmp_path / "baseline.json", tmp_path / "candidate.json"
    bad, good = (before, after) if side == "baseline" else (after, before)
    good.write_text("[]", encoding="utf-8")
    bad.write_text('[{"task_id":"a","metadata":[]}]', encoding="utf-8")
    output = tmp_path / "results.csv"
    output.write_bytes(b"previous")
    # Simulate the decoder limit without relying on a platform-specific depth.
    monkeypatch.setattr(
        json.JSONDecoder, "raw_decode", Mock(side_effect=RecursionError)
    )

    for flags in ([], ["-o", str(output)]):
        args = ["--baseline", str(before), "--candidate", str(after), *flags]
        assert comparison.main(args) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert bad.name in captured.err
        assert "nesting" in captured.err
        assert output.read_bytes() == b"previous"


@pytest.mark.parametrize(
    "record",
    [
        '{"task_id":"a","task_id":"b"}',
        '{"task_id":"a","avg_passed":false,"avg_passed":true}',
        '{"task_id":"a","trials":[{"error":"failed","error":null}]}',
    ],
)
def test_duplicate_fields_reject_ambiguous_results(tmp_path: Path, record: str) -> None:
    before, after = tmp_path / "baseline.json", tmp_path / "candidate.json"
    before.write_text('[{"task_id":"a","avg_passed":false}]', encoding="utf-8")
    after.write_text(f'[{{"task_id":"other"}},{record}]', encoding="utf-8")
    output = tmp_path / "comparison.csv"
    output.write_bytes(b"previous")

    for args in ((), ("--output", str(output))):
        result = run_comparison(before, after, *args)
        assert result.returncode == 1, result.stderr
        assert "candidate.json" in result.stderr
        assert "duplicate" in result.stderr
        assert result.stdout == ""
        assert output.read_bytes() == b"previous"


@pytest.fixture
def comparison(monkeypatch):
    spec = importlib.util.spec_from_file_location("batch_comparison_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("read_size", [1, 5, 37])
def test_compare_with_short_reads(tmp_path, monkeypatch, comparison, read_size):
    source = tmp_path / "batch.json"
    source.touch()
    raw = (
        ' \r\n[{"task_id":"中\\u6587","avg_score":1.23e-12,'
        '"trials":[{"error":"escaped \\"},["},{}]},\t'
        '{"task_id":"b","avg_passed":true}] \n'
    )
    original = Path.open

    class ShortReads(io.StringIO):
        def read(self, size=-1):
            assert size > 0, "comparison should not read the entire file"
            return super().read(min(read_size, size))

    def limited_open(path, *args, **kwargs):
        if path == source:
            return ShortReads(raw)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", limited_open)
    results = comparison.load_batch(source)
    rows = comparison.comparison_rows({}, results)
    assert [row["task_id"] for row in rows] == ["b", "中文"]
    assert rows[0]["candidate_status"] == "pass"
    assert rows[1]["candidate_score"] == "1.23e-12"
    assert rows[1]["candidate_error_trials"] == "1"


def test_large_comparison_task_and_streamed_csv(tmp_path, comparison, monkeypatch):
    source = tmp_path / "batch.json"
    output = tmp_path / "comparison.csv"
    data = [task("a", True, 1, trials=[{"note": "中" * 160000}]), task("b")]
    source.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8-sig")
    write = comparison._write_rows

    def check_rows(stream, rows):
        assert iter(rows) is rows
        write(stream, rows)

    monkeypatch.setattr(comparison, "_write_rows", check_rows)
    args = ["--baseline", str(source), "--candidate", str(source), "-o", str(output)]
    assert comparison.main(args) == 0
    with output.open(encoding="utf-8", newline="") as stream:
        a, b = csv.DictReader(stream)
    assert (a["task_id"], a["baseline_trials"], a["score_delta"]) == ("a", "1", "0")
    assert (b["task_id"], b["candidate_trials"]) == ("b", "")


@pytest.mark.parametrize(
    "tail",
    [
        "",
        ",]",
        "] {}",
        "\u00a0]",
        '{"task_id":"missing comma"}]',
        ',{"task_id":"unfinished',
        ',{"task_id":"late","trials":[{"error":null,"error":"x"}]}]',
    ],
)
def test_invalid_comparison_tail_never_publishes(tmp_path, comparison, capsys, tail):
    source = tmp_path / "baseline.json"
    candidate = tmp_path / "candidate.json"
    output = tmp_path / "comparison.csv"
    source.write_text("[]", encoding="utf-8")
    candidate.write_text(
        "[" + json.dumps({"task_id": "a", "detail": "x" * 75000}) + tail,
        encoding="utf-8",
    )
    output.write_bytes(b"previous")
    for flags in ([], ["-o", str(output)]):
        args = ["--baseline", str(source), "--candidate", str(candidate), *flags]
        assert comparison.main(args) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert candidate.name in captured.err
        assert output.read_bytes() == b"previous"


def test_union_outcomes_and_score_deltas_are_stable(tmp_path: Path):
    baseline = [
        task("regress", True, 0.8),
        task("improve", False, 0.5),
        task("same", True, 0.9),
        task("removed", True, 1),
        task("unknown", None, None),
    ]
    candidate = [
        task("same", True, 0.8),
        task("improve", True, 0.9),
        task("regress", False, 0.6),
        task("added", False, 0.2),
        task("unknown", None, None),
    ]
    result, _, _ = invoke(tmp_path, baseline, candidate)
    assert result.returncode == 0, result.stderr
    rows = list(csv.DictReader(io.StringIO(result.stdout)))
    assert list(rows[0]) == COLUMNS
    assert [row["task_id"] for row in rows] == [
        "added",
        "improve",
        "regress",
        "removed",
        "same",
        "unknown",
    ]
    changes = {row["task_id"]: row["outcome_change"] for row in rows}
    assert changes == {
        "added": "added",
        "improve": "improved",
        "regress": "regressed",
        "removed": "removed",
        "same": "unchanged",
        "unknown": "unknown",
    }
    assert (
        next(row for row in rows if row["task_id"] == "regress")["score_delta"]
        == "-0.2"
    )
    assert (
        next(row for row in rows if row["task_id"] == "same")["score_delta"] == "-0.1"
    )
    assert rows[-1]["score_delta"] == ""


def test_overall_errors_and_trial_error_counts_are_distinguished(tmp_path: Path):
    before = task(
        "t", True, 0.9, trials=[{"error": None}, {"error": "old trial failed"}]
    )
    after = task(
        "t", True, 0.7, error="all trials failed", trials=[{"error": "new failure"}]
    )
    result, _, _ = invoke(tmp_path, [before], [after])
    assert result.returncode == 0, result.stderr
    row = next(csv.DictReader(io.StringIO(result.stdout)))
    assert row["baseline_status"] == "pass"
    assert row["candidate_status"] == "error"
    assert row["outcome_change"] == "regressed"
    assert row["baseline_trials"] == "2"
    assert row["baseline_error_trials"] == "1"
    assert row["candidate_trials"] == row["candidate_error_trials"] == "1"


@pytest.mark.parametrize("side", ["baseline", "candidate"])
@pytest.mark.parametrize("bad", [False, 0, ["failed"], {"reason": "timeout"}])
def test_invalid_trial_error_preserves_comparison(
    tmp_path: Path, side: str, bad: object
) -> None:
    valid = [task("first", True)]
    invalid = [*valid, task("last", True, trials=[{}, {"error": bad}])]
    before, after = (invalid, valid) if side == "baseline" else (valid, invalid)
    output = tmp_path / "comparison.csv"
    output.write_bytes(b"previous comparison")

    for args in ((), ("--output", str(output))):
        result, _, _ = invoke(tmp_path, before, after, *args)
        assert result.returncode == 1, result.stderr
        assert f"{side}.json" in result.stderr
        assert "last" in result.stderr and "trials[1].error" in result.stderr
        assert result.stdout == ""
        assert output.read_bytes() == b"previous comparison"


def test_only_nonempty_trial_error_strings_count(tmp_path: Path) -> None:
    trials = [{}, {"error": None}, {"error": ""}, {"error": "timeout"}]
    result, _, _ = invoke(tmp_path, [], [task("t", True, trials=trials)])
    assert result.returncode == 0, result.stderr
    row = next(csv.DictReader(io.StringIO(result.stdout)))
    assert row["candidate_trials"] == "4"
    assert row["candidate_error_trials"] == "1"
    assert row["candidate_status"] == "pass"


@pytest.mark.parametrize("trial_error", [None, "new failure"])
def test_summary_matches_comparison_on_task_errors_with_trials(
    tmp_path: Path, trial_error: str | None
) -> None:
    trials = [{"passed": False, "error": trial_error}, {"passed": True}]
    batch = [
        task("a", True, 0.7, trials=trials),
        task("b", True, 0.7, error="worker failed", trials=trials),
    ]
    result, _, candidate = invoke(tmp_path, [], batch)
    assert result.returncode == 0, result.stderr
    outcomes = list(csv.DictReader(io.StringIO(result.stdout)))
    assert [row["candidate_status"] for row in outcomes] == ["pass", "error"]

    def summarize(output_format: str) -> str:
        summary = subprocess.run(
            [
                sys.executable,
                str(SCRIPT.with_name("summarize_results.py")),
                "--input",
                str(candidate),
                "--format",
                output_format,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert summary.returncode == 0, summary.stderr
        return summary.stdout

    rows = list(csv.DictReader(io.StringIO(summarize("csv"))))
    assert [row["Task ID"] for row in rows] == ["a", "", "b", ""]
    assert [row["Overall"] for row in rows] == ["Y", "", "ERROR", ""]
    assert [row["Passed"] for row in rows] == ["N", "Y", "N", "Y"]
    assert rows[2]["Avg Score"] == "0.70"
    assert rows[0]["Failure Reason"] == (trial_error or "N/A")
    assert rows[2]["Failure Reason"] == (
        "worker failed | new failure" if trial_error else "worker failed"
    )
    assert rows[3]["Failure Reason"] == "N/A"

    table = summarize("table")
    assert "Summary: 2 tasks, 1 passed (50.0%)" in table
    assert "Trials: 4 total, 2 passed (50.0%)" in table
    assert json.loads(candidate.read_text(encoding="utf-8")) == batch


@pytest.fixture
def analyze_module(monkeypatch):
    # Import the reporting code without constructing a real judge client.
    openai = Mock()
    monkeypatch.setitem(sys.modules, "openai", openai)
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location(
        "batch_analysis_test", SCRIPT.with_name("analyze.py")
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    yield module
    openai.OpenAI.assert_not_called()


def test_analyze_archived_batch_summaries(
    tmp_path: Path, monkeypatch, analyze_module
) -> None:
    trace_dir = tmp_path / "archived"
    trace_dir.mkdir()
    output_dir = tmp_path / "results"
    batch = [
        task("a", True, 0.7, trials=[{"passed": True}]),
        task("b", True, 0.8, error="worker failed", trials=[{"passed": True}]),
    ]
    source = trace_dir / "batch_results.json"
    source.write_text(json.dumps(batch), encoding="utf-8")

    # Only raw .jsonl traces enable report generation and judge checks.
    generate_reports = Mock()
    monkeypatch.setattr(analyze_module, "generate_reports", generate_reports)
    monkeypatch.setattr(
        analyze_module,
        "load_config",
        Mock(return_value={"trace_dir": str(trace_dir)}),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "analyze.py",
            "--trace-dir",
            str(trace_dir),
            "--output-dir",
            str(output_dir),
        ],
    )
    analyze_module.main()
    generate_reports.assert_not_called()

    results = output_dir / trace_dir.name
    table = (results / "summary.txt").read_text(encoding="utf-8")
    assert "Summary: 2 tasks, 1 passed (50.0%)" in table
    assert "Trials: 2 total, 2 passed (100.0%)" in table
    assert "ERROR" in table
    assert "worker failed" in table

    with (results / "summary.csv").open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    assert [row["Overall"] for row in rows] == ["Y", "ERROR"]
    assert [row["Passed"] for row in rows] == ["Y", "Y"]
    assert rows[1]["Failure Reason"] == "worker failed"
    assert rows[1]["Avg Score"] == "0.80"

    report = json.loads((results / "report.json").read_text(encoding="utf-8"))
    assert report["summary"]["passed_tasks"] == 1
    assert report["summary"]["pass_rate"] == 50.0
    assert report["summary"]["passed_trials"] == 2
    assert report["tasks"][1]["overall_passed"] is None
    assert report["tasks"][1]["error"] == "worker failed"
    assert report["tasks"][1]["trials"][0]["passed"] is True
    assert json.loads(source.read_text(encoding="utf-8")) == batch


def test_recorded_pass_status_is_not_recomputed_from_score(tmp_path: Path):
    result, _, _ = invoke(tmp_path, [task("t", True, 0.1)], [task("t", False, 0.99)])
    assert result.returncode == 0, result.stderr
    row = next(csv.DictReader(io.StringIO(result.stdout)))
    assert row["outcome_change"] == "regressed"
    assert row["score_delta"] == "0.89"


def test_csv_quotes_unicode_and_multiline_ids_under_ascii_default(tmp_path: Path):
    identifier = '任务🚀,"quoted"\nsecond line'
    result, _, _ = invoke(
        tmp_path,
        [task(identifier, False, 0.2)],
        [task(identifier, True, 0.8)],
        ascii_io=True,
    )
    assert result.returncode == 0, result.stderr
    assert next(csv.DictReader(io.StringIO(result.stdout)))["task_id"] == identifier


def test_empty_batches_emit_headers(tmp_path: Path):
    result, _, _ = invoke(tmp_path, [], [])
    assert result.returncode == 0, result.stderr
    assert list(csv.reader(io.StringIO(result.stdout))) == [COLUMNS]


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        [None],
        [task("")],
        [task("x"), task("x")],
        [task("x", "yes", 0.2)],
        [task("x", True, True)],
        [task("x", True, -1)],
        [task("x", True, float("nan"))],
        [task("x", True, float("inf"))],
        [task("x", True, 0.2, error=True)],
        [task("x", True, 0.2, trials={})],
        [task("x", True, 0.2, trials=[None])],
    ],
)
def test_invalid_source_preserves_previous_output(tmp_path: Path, bad):
    output = tmp_path / "comparison.csv"
    output.write_text("previous comparison", encoding="utf-8")
    result, _, _ = invoke(
        tmp_path, bad, [task("x", True, 0.2)], "--output", str(output)
    )
    assert result.returncode == 1, result.stderr
    assert result.stdout == ""
    assert output.read_text(encoding="utf-8") == "previous comparison"
    assert "baseline.json" in result.stderr


@pytest.mark.parametrize("side", ["baseline", "candidate"])
def test_nested_trial_metadata_reports_the_input_on_decoder_limit(
    tmp_path: Path, side: str
) -> None:
    before, after = tmp_path / "baseline.json", tmp_path / "candidate.json"
    before.write_text("[]", encoding="utf-8")
    after.write_text("[]", encoding="utf-8")
    source = before if side == "baseline" else after
    depth = sys.getrecursionlimit() + 100
    nested = "[" * depth + "0" + "]" * depth
    source.write_text(
        '[{"task_id":"a","avg_passed":true,"trials":[{"detail":' + nested + "}]}]",
        encoding="utf-8",
    )
    output = tmp_path / "comparison.csv"
    output.write_bytes(b"previous")
    result = run_comparison(before, after, "--output", str(output))

    # Some Python versions can decode this input without exhausting the stack.
    if result.returncode == 0:
        rows = list(csv.DictReader(io.StringIO(output.read_text(encoding="utf-8"))))
        assert rows[0]["task_id"] == "a"
        return
    assert result.returncode == 1
    assert result.stdout == ""
    assert source.name in result.stderr
    assert "Cannot compare batches:" in result.stderr
    assert "Traceback" not in result.stderr
    assert output.read_bytes() == b"previous"


def test_file_export_is_utf8_and_input_bytes_remain_unchanged(tmp_path: Path):
    output = tmp_path / "nested/comparison.csv"
    before = [task("任务", False, 0.1, trials=[])]
    after = [task("任务", True, 0.8, trials=[])]
    result, baseline, candidate = invoke(
        tmp_path, before, after, "--output", str(output), ascii_io=True
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert (
        next(csv.DictReader(io.StringIO(output.read_text(encoding="utf-8"))))["task_id"]
        == "任务"
    )
    assert json.loads(baseline.read_text(encoding="utf-8")) == before
    assert json.loads(candidate.read_text(encoding="utf-8")) == after
    assert list(output.parent.iterdir()) == [output]


def tree(root: Path) -> dict[str, bytes | None]:
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


@pytest.mark.parametrize("option", ["--baseline", "--candidate", "--output", "-o"])
@pytest.mark.parametrize("suffix", ["/", "//", "/.", "/./", "/.."])
def test_directory_style_paths_are_rejected(
    tmp_path: Path, option: str, suffix: str
) -> None:
    output = tmp_path / "report.csv"
    output.write_bytes(b"previous")
    paths = {
        "--baseline": str(tmp_path / "baseline.json"),
        "--candidate": str(tmp_path / "candidate.json"),
        "--output": str(output),
    }
    for path in ("--baseline", "--candidate"):
        Path(paths[path]).write_text(json.dumps([task("t", True, 0.8)]))
    long_option = "--output" if option == "-o" else option
    # A missing output must not be created as a file, nor its parent directory.
    targets = [paths[long_option]]
    if long_option == "--output":
        targets += [str(tmp_path / "missing.csv"), str(tmp_path / "missing/report.csv")]
    before = tree(tmp_path)

    for target in targets:
        arguments = {**paths, long_option: target + suffix}
        if option == "-o":
            arguments["-o"] = arguments.pop("--output")
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *(x for kv in arguments.items() for x in kv)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert result.returncode == 2, result.stderr
        assert "must name a file, not a directory" in result.stderr
        assert option in result.stderr.splitlines()[-1]
        assert "Traceback" not in result.stderr
        assert result.stdout == ""
        assert tree(tmp_path) == before


@pytest.mark.parametrize(
    "name",
    [
        "report.csv",
        "./report.csv",
        "../report.csv",
        "new/nested/report.csv",
        "./new/./report.csv",
        ".report",
        "report.",
        "..report..csv",
        " report 1.csv ",
    ],
)
def test_file_paths_with_dots_and_spaces_are_used_as_given(
    tmp_path: Path, name: str
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    for source in (" base.json", "cand..json"):
        (work / source).write_text(json.dumps([task("t", True, 0.8)]))
    normalized = name.rstrip(" .")
    ambiguous = os.name == "nt" and normalized != name
    if ambiguous:
        (work / normalized).write_bytes(b"previous report")
    before = tree(tmp_path)
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--baseline",
            "./ base.json",
            "--candidate",
            "../work/cand..json",
            "--output",
            name,
        ],
        cwd=work,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if ambiguous:
        assert result.returncode == 2
        assert "trailing space or dot" in result.stderr
        assert tree(tmp_path) == before
        return
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    output = Path(os.path.normpath(work / name))
    assert output.read_text(encoding="utf-8").startswith("task_id,")
    after = tree(tmp_path)
    assert {path for path, data in after.items() if data is not None} == {
        *(path for path, data in before.items() if data is not None),
        str(output.relative_to(tmp_path)),
    }
    assert before.items() <= after.items()


def test_output_cannot_replace_an_input(tmp_path: Path):
    result, baseline, _ = invoke(
        tmp_path,
        [task("t", True, 0.8)],
        [],
        "--output",
        str(tmp_path / "baseline.json"),
    )
    assert result.returncode == 1
    assert json.loads(baseline.read_text(encoding="utf-8"))[0]["task_id"] == "t"


def test_large_finite_scores_do_not_create_nonfinite_deltas(tmp_path: Path):
    result, _, _ = invoke(tmp_path, [task("t", True, 1e308)], [task("t", True, 0)])
    assert result.returncode == 0, result.stderr
    assert next(csv.DictReader(io.StringIO(result.stdout)))["score_delta"] == "-1e+308"


def test_integer_score_difference_above_float_precision_is_retained(tmp_path: Path):
    result, _, _ = invoke(
        tmp_path, [task("t", True, 2**53 + 1)], [task("t", True, 2**53)]
    )
    assert result.returncode == 0, result.stderr
    assert next(csv.DictReader(io.StringIO(result.stdout)))["score_delta"] == "-1"


def test_decimal_scores_are_subtracted_before_rounding(tmp_path: Path) -> None:
    # Keep the original JSON tokens intact through the subprocess boundary.
    before, after = tmp_path / "baseline.json", tmp_path / "candidate.json"
    before.write_text(
        '[{"task_id":"a","avg_score":9007199254740992.0},'
        '{"task_id":"b","avg_score":0.30000000000000001}]',
        encoding="utf-8",
    )
    after.write_text(
        '[{"task_id":"a","avg_score":9007199254740993.0},'
        '{"task_id":"b","avg_score":0.3}]',
        encoding="utf-8",
    )
    result = run_comparison(before, after)
    assert result.returncode == 0, result.stderr
    rows = csv.DictReader(io.StringIO(result.stdout))
    assert [row["score_delta"] for row in rows] == ["1", "-1e-17"]


@pytest.mark.parametrize(
    "score", ["-1e-400", "1e-400", "1e400", "1e9999999999999999999"]
)
def test_out_of_range_score_preserves_output(tmp_path: Path, score: str) -> None:
    before, after = tmp_path / "baseline.json", tmp_path / "candidate.json"
    before.write_text("[]", encoding="utf-8")
    after.write_text(f'[{{"task_id":"t","avg_score":{score}}}]', encoding="utf-8")
    output = tmp_path / "comparison.csv"
    output.write_bytes(b"previous")

    result = run_comparison(before, after, "--output", str(output))
    assert result.returncode == 1, result.stderr
    assert "candidate.json" in result.stderr
    assert "Traceback" not in result.stderr
    assert result.stdout == ""
    assert output.read_bytes() == b"previous"


def test_equal_and_subnormal_score_deltas_are_canonical(tmp_path: Path):
    result, _, _ = invoke(
        tmp_path,
        [task("same", True, 0.8), task("tiny", True, 0)],
        [task("same", True, 0.8), task("tiny", True, 5e-324)],
    )
    assert result.returncode == 0, result.stderr
    rows = list(csv.DictReader(io.StringIO(result.stdout)))
    assert rows[0]["score_delta"] == "0"
    assert rows[1]["score_delta"] == "5e-324"


def test_invalid_late_candidate_has_no_partial_publication(tmp_path: Path):
    output = tmp_path / "comparison.csv"
    output.write_text("previous", encoding="utf-8")
    before = [task("a", True, 0.8)]
    after = [task("a", False, 0.5), task("bad", "yes", 0.2)]
    result, _, _ = invoke(tmp_path, before, after, "--output", str(output))
    assert result.returncode == 1
    assert result.stdout == ""
    assert output.read_text(encoding="utf-8") == "previous"
    assert "candidate.json" in result.stderr
    result, _, _ = invoke(tmp_path, before, after)
    assert result.returncode == 1
    assert result.stdout == ""


@pytest.mark.parametrize("link_type", ["hard", "symbolic"])
def test_output_alias_to_candidate_preserves_input(tmp_path: Path, link_type):
    baseline, candidate, output = (
        tmp_path / name for name in ("baseline.json", "candidate.json", "alias.csv")
    )
    baseline.write_text("[]", encoding="utf-8")
    candidate.write_text(json.dumps([task("t", True, 0.8)]), encoding="utf-8")
    try:
        if link_type == "hard":
            os.link(candidate, output)
        else:
            output.symlink_to(candidate)
    except OSError as error:
        pytest.skip(f"link fixture unavailable: {error}")
    original = candidate.read_bytes()
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--baseline",
            str(baseline),
            "--candidate",
            str(candidate),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 1
    assert "aliases" in result.stderr
    assert candidate.read_bytes() == original


def test_output_follows_relative_symlink_and_preserves_access(tmp_path: Path):
    reports = tmp_path / "reports"
    reports.mkdir()
    target = reports / "daily.csv"
    target.write_bytes(b"previous")
    target.chmod(0o640)
    output = tmp_path / "latest.csv"
    try:
        output.symlink_to(target.relative_to(tmp_path))
    except OSError as error:
        pytest.skip(f"symlink fixture unavailable: {error}")

    result, _, _ = invoke(tmp_path, [], [task("new", True, 1)], "-o", str(output))

    assert result.returncode == 0, result.stderr
    assert output.is_symlink()
    assert output.samefile(target)
    with target.open(encoding="utf-8", newline="") as stream:
        assert [row["task_id"] for row in csv.DictReader(stream)] == ["new"]
    if os.name == "posix":
        assert target.stat().st_mode & 0o777 == 0o640
    assert not list(reports.glob(".batch-comparison-*"))


@pytest.mark.parametrize("kind", ["hardlink", "dangling"])
def test_comparison_does_not_split_output_links(tmp_path: Path, kind):
    target = tmp_path / "daily.csv"
    output = tmp_path / "latest.csv"
    try:
        if kind == "hardlink":
            target.write_bytes(b"previous")
            os.link(target, output)
        else:
            output.symlink_to(target)
    except OSError as error:
        pytest.skip(f"link fixture unavailable: {error}")

    result, _, _ = invoke(tmp_path, [], [], "-o", str(output))

    assert result.returncode == 1
    assert str(output) in result.stderr
    assert "Traceback" not in result.stderr
    if kind == "hardlink":
        assert output.samefile(target)
        assert target.read_bytes() == b"previous"
    else:
        assert output.is_symlink()
        assert not target.exists()


@pytest.mark.parametrize("linked", [False, True])
def test_publication_failure_preserves_previous_output_and_cleans_temp(
    tmp_path: Path, monkeypatch, capsys, comparison, linked
):
    module = comparison
    baseline, candidate = tmp_path / "baseline.json", tmp_path / "candidate.json"
    baseline.write_text("[]", encoding="utf-8")
    candidate.write_text("[]", encoding="utf-8")
    output = tmp_path / "comparison.csv"
    output.write_text("previous", encoding="utf-8")
    destination = output
    if linked:
        (tmp_path / "links").mkdir()
        output = tmp_path / "links" / "latest.csv"
        try:
            output.symlink_to(destination)
        except OSError as error:
            pytest.skip(f"symlink fixture unavailable: {error}")

    def failed(source, target):
        assert source.parent == target.parent == destination.resolve().parent
        assert target == destination.resolve()
        raise OSError("cannot publish comparison")

    monkeypatch.setattr(module.os, "replace", failed)
    assert (
        module.main(
            [
                "--baseline",
                str(baseline),
                "--candidate",
                str(candidate),
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert output.read_text(encoding="utf-8") == "previous"
    assert output.is_symlink() == linked
    assert not list(tmp_path.rglob(".batch-comparison-*.tmp"))
    assert "cannot publish" in capsys.readouterr().err


def test_unpaired_surrogate_id_is_rejected_before_stdout(tmp_path: Path):
    baseline, candidate = tmp_path / "baseline.json", tmp_path / "candidate.json"
    baseline.write_text("[]", encoding="utf-8")
    candidate.write_text('[{"task_id":"\\ud800"}]', encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--baseline",
            str(baseline),
            "--candidate",
            str(candidate),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 1
    assert result.stdout == ""


def test_rounded_scientific_delta_omits_insignificant_zeros(tmp_path: Path):
    result, _, _ = invoke(tmp_path, [task("t", True, 1e308)], [task("t", True, 5e-324)])
    assert result.returncode == 0, result.stderr
    assert next(csv.DictReader(io.StringIO(result.stdout)))["score_delta"] == "-1e+308"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires named pipes")
def test_csv_publish_does_not_replace_a_pipe(tmp_path: Path) -> None:
    pipe = tmp_path / "stream.csv"
    os.mkfifo(pipe)
    original = pipe.stat()
    result, _, _ = invoke(tmp_path, [], [], "-o", str(pipe))
    assert result.returncode == 1
    assert "not a regular file" in result.stderr
    assert pipe.is_fifo()
    assert os.path.samestat(original, pipe.stat())
    assert not list(tmp_path.glob(".batch-comparison-*"))


@pytest.mark.parametrize("option", ["--baseline", "--candidate", "--output"])
@pytest.mark.parametrize("bad", ["", "   ", "bad\n.csv", "bad\x7f.csv", "bad\x85.csv"])
def test_blank_and_control_char_paths_are_rejected(tmp_path: Path, option: str, bad: str) -> None:
    args = {"--baseline": str(tmp_path / "b.json"), "--candidate": str(tmp_path / "c.json"), "--output": str(tmp_path / "o.csv")}
    args[option] = bad
    res = subprocess.run([sys.executable, str(SCRIPT), *(x for kv in args.items() for x in kv)],
                         capture_output=True, text=True, encoding="utf-8", check=False)
    assert res.returncode == 2 and option in res.stderr


def test_tilde_home_validation_and_dot_tilde_anchoring(tmp_path: Path) -> None:
    home, work = tmp_path / "home", tmp_path / "work"
    for d in (home, work / "~"):
        d.mkdir(parents=True)
        for name in ("b.json", "c.json"):
            (d / name).write_text("[]", encoding="utf-8")
    env_ok = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    cmd = [sys.executable, str(SCRIPT)]
    assert subprocess.run([*cmd, "--baseline", "~/b.json", "--candidate", "~/c.json", "-o", "~/out.csv"],
                          cwd=work, env=env_ok, capture_output=True, text=True, encoding="utf-8", check=False).returncode == 0
    assert (home / "out.csv").is_file() and not (work / "~" / "out.csv").exists()
    env_blank = {k: v for k, v in os.environ.items() if k not in ("HOME", "USERPROFILE", "HOMEPATH", "HOMEDRIVE")}
    env_blank.update({"HOME": "  ", "USERPROFILE": "  "})
    bad = subprocess.run([*cmd, "--baseline", "~/b.json", "--candidate", "~/c.json"],
                         cwd=work, env=env_blank, capture_output=True, text=True, encoding="utf-8", check=False)
    assert bad.returncode == 2 and "home directory" in bad.stderr
    lit = subprocess.run([*cmd, "--baseline", "./~/b.json", "--candidate", "./~/c.json", "-o", "./~/out.csv"],
                         cwd=work, env=env_blank, capture_output=True, text=True, encoding="utf-8", check=False)
    assert lit.returncode == 0 and (work / "~" / "out.csv").is_file()


def test_invalid_output_preflights_before_reading_inputs(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="utf-8")
    res = run_comparison(tmp_path / "missing_a.json", tmp_path / "missing_b.json", "-o", str(blocker / "out.csv"))
    assert res.returncode == 1 and "non-directory ancestor" in res.stderr and "missing_a.json" not in res.stderr
