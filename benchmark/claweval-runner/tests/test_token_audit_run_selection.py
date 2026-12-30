"""Exercise explicit token-audit run selection through the real CLI."""

import json
import os
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
import comparison_paths  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/compare_session_trace_tokens.py"


def invoke(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def write_pair(root: Path, name: str) -> None:
    run = root / name
    sessions = run / "sessions"
    sessions.mkdir(parents=True)
    session = {"message": {"role": "assistant", "usage": {"input": 10, "output": 3}}}
    trace = {
        "type": "message",
        "message": {"role": "assistant"},
        "usage": {"input_tokens": 10, "output_tokens": 3},
    }
    (sessions / "trial.session.jsonl").write_text(json.dumps(session) + "\n", encoding="utf-8")
    (run / "trial.jsonl").write_text(json.dumps(trace) + "\n", encoding="utf-8")


@pytest.mark.parametrize("missing", [True, False])
def test_ascii_console_preserves_unicode_audit_names(tmp_path: Path, missing: bool):
    write_pair(tmp_path, "演示")
    if missing:
        (tmp_path / "演示" / "trial.jsonl").unlink()
    report = tmp_path / "结果.csv"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--root",
            str(tmp_path),
            "--detail",
            "--csv",
            str(report),
        ],
        capture_output=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "ascii"},
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "演示/trial" in result.stdout
    assert str(report) in result.stdout
    status = "missing_trace" if missing else "ok"
    assert f"演示,trial,{status}," in report.read_text(encoding="utf-8")


@pytest.mark.parametrize("suffix", [".session.jsonl", ".SESSION.JSONL"])
@pytest.mark.parametrize("tokens", [10, 17])
def test_trace_case_alias_is_counted_once(tmp_path: Path, suffix: str, tokens: int) -> None:
    write_pair(tmp_path, "audit")
    run = tmp_path / "audit"
    original = run / "sessions" / "trial.session.jsonl"
    original.rename(original.with_name("trial" + suffix))
    trace = run / "trial.jsonl"
    rows = [{"type": "trace_start"}, json.loads(trace.read_text(encoding="utf-8"))]
    rows[1]["usage"]["input_tokens"] = tokens
    trace.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    trace.rename(run / "TRIAL.jsonl")
    if not trace.exists():
        pytest.skip("requires case-insensitive lookup")
    if suffix.isupper() and not original.with_name("trial" + suffix).match("*.session.jsonl"):
        pytest.skip("the host matches session suffixes case-sensitively")

    report = tmp_path / "audit.csv"
    result = invoke(tmp_path, "--run", "audit", "--detail", "--per-turn", "--csv", str(report))
    assert result.returncode == 0, result.stderr
    assert "total_pairs: 1" in result.stdout
    assert "missing_session: 0" in result.stdout
    assert "missing_trace: 0" in result.stdout
    assert f"matched: {int(tokens == 10)}" in result.stdout
    assert len(report.read_text(encoding="utf-8").splitlines()) == 2


def test_separate_case_variant_is_still_an_orphan(tmp_path: Path) -> None:
    write_pair(tmp_path, "audit")
    orphan = tmp_path / "audit" / "TRIAL.jsonl"
    if orphan.exists():
        pytest.skip("requires distinct case variants")
    orphan.write_text('{"type":"trace_start"}\n', encoding="utf-8")
    result = invoke(tmp_path, "--run", "audit", "--detail")
    assert result.returncode == 0, result.stderr
    assert "total_pairs: 2" in result.stdout
    assert "matched: 1" in result.stdout
    assert "missing_session: 1" in result.stdout


@pytest.mark.parametrize("kind", ["missing", "file", "empty", "empty-sessions"])
def test_invalid_selected_run_fails_before_export(tmp_path: Path, kind: str) -> None:
    selected = tmp_path / kind
    if kind == "file":
        selected.write_text("not a directory", encoding="utf-8")
    elif kind == "empty":
        selected.mkdir()
    elif kind == "empty-sessions":
        (selected / "sessions").mkdir(parents=True)
    output = tmp_path / "audit.csv"
    output.write_text("existing audit", encoding="utf-8")
    result = invoke(tmp_path, "--run", kind, "--csv", str(output))
    assert result.returncode != 0
    assert kind in result.stderr
    assert "=== Summary ===" not in result.stdout
    assert output.read_text(encoding="utf-8") == "existing audit"


@pytest.mark.parametrize("name", ["", ".", "..", "nested/run"])
def test_run_must_be_a_direct_child_name(tmp_path: Path, name: str) -> None:
    write_pair(tmp_path, "nested/run")
    result = invoke(tmp_path, "--run", name)
    assert result.returncode != 0
    assert "run" in result.stderr.lower()


def test_absolute_run_path_is_rejected(tmp_path: Path) -> None:
    write_pair(tmp_path, "run")
    result = invoke(tmp_path, "--run", str(tmp_path / "run"))
    assert result.returncode != 0
    assert "run" in result.stderr.lower()


def test_valid_selection_and_multi_run_scan(tmp_path: Path) -> None:
    write_pair(tmp_path, "run with spaces")
    write_pair(tmp_path, "other")
    (tmp_path / "empty").mkdir()
    selected = invoke(tmp_path, "--run", "run with spaces")
    assert selected.returncode == 0, selected.stderr
    assert "total_pairs: 1" in selected.stdout
    assert "matched: 1" in selected.stdout
    scanned = invoke(tmp_path)
    assert scanned.returncode == 0, scanned.stderr
    assert "total_pairs: 2" in scanned.stdout
    assert "matched: 2" in scanned.stdout


def test_default_scan_dedupes_latest_symlink_alias(tmp_path: Path) -> None:
    write_pair(tmp_path, "run")
    try:
        (tmp_path / "latest").symlink_to(tmp_path / "run", target_is_directory=True)
    except OSError as error:
        pytest.skip(f"symlink fixture unavailable: {error}")

    scanned = invoke(tmp_path)
    assert scanned.returncode == 0, scanned.stderr
    assert "total_pairs: 1" in scanned.stdout
    assert "matched: 1" in scanned.stdout

    selected = invoke(tmp_path, "--run", "latest")
    assert selected.returncode == 0, selected.stderr
    assert "total_pairs: 1" in selected.stdout
    assert "matched: 1" in selected.stdout


@pytest.mark.parametrize("directory", ["zeta", "zeta/sessions"])
@pytest.mark.parametrize("selected", [False, True])
def test_failed_directory_scan_preserves_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, directory: str, selected: bool
) -> None:
    write_pair(tmp_path, "alpha")
    write_pair(tmp_path, "zeta")
    run = tmp_path / "zeta"
    (run / "unpaired.jsonl").write_text('{"type":"trace_start"}\n', encoding="utf-8")
    blocked = tmp_path / directory
    output = tmp_path / "audit.csv"
    output.write_bytes(b"previous audit\n")
    args = [str(SCRIPT), "--root", str(tmp_path), "--csv", str(output)]
    if selected:
        args.extend(["--run", "zeta"])

    # Directory permissions vary under root and on Windows. Exercise both
    # enumeration backends used by pathlib across supported Python versions.
    def deny_listing(listing):
        def guarded(path="."):
            if isinstance(path, (str, os.PathLike)) and Path(path) == blocked:
                raise PermissionError(f"cannot list {blocked}")
            return listing(path)

        return guarded

    monkeypatch.setattr(os, "listdir", deny_listing(os.listdir))
    monkeypatch.setattr(os, "scandir", deny_listing(os.scandir))
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(SCRIPT), run_name="__main__")

    result = capsys.readouterr()
    assert exc.value.code == 2
    assert result.out == ""
    assert f"cannot list {blocked}" in result.err
    assert "Traceback" not in result.err
    assert output.read_bytes() == b"previous audit\n"


def test_unselected_empty_root_still_reports_zero(tmp_path: Path) -> None:
    result = invoke(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "total_pairs: 0" in result.stdout


@pytest.mark.parametrize("name", ["trial.jsonl", "sessions/trial.session.jsonl"])
def test_csv_preserves_selected_inputs(tmp_path: Path, name: str) -> None:
    write_pair(tmp_path, "daily")
    source = tmp_path / "daily" / name
    original = source.read_bytes()
    result = invoke(tmp_path, "--run", "daily", "--csv", str(source))
    assert source.read_bytes() == original
    assert result.returncode != 0
    assert "--csv" in result.stderr and source.name in result.stderr
    assert "CSV written" not in result.stdout


@pytest.mark.parametrize(
    "name",
    [
        "loose.jsonl",
        "missing.jsonl",
        "sessions/key.session.jsonl",
        "session_map.json",
    ],
)
def test_csv_leaves_discovery_unchanged(tmp_path: Path, name: str) -> None:
    write_pair(tmp_path, "daily")
    run = tmp_path / "daily"
    (run / "trial.jsonl").rename(run / "loose.jsonl")
    (run / "sessions/trial.session.jsonl").rename(run / "sessions/missing.session.jsonl")
    (run / "key.jsonl").write_bytes(b'{"type":"trace_start"}\n')
    args = ("--run", "daily", "--detail")
    before = invoke(tmp_path, *args)
    assert before.returncode == 0, before.stderr
    assert "missing_trace: 1" in before.stdout and "missing_session: 1" in before.stdout

    target = run / name
    original = target.read_bytes() if target.exists() else None
    result = invoke(tmp_path, *args, "--csv", str(target))
    assert result.returncode == 2 and "--csv" in result.stderr
    assert "=== Summary ===" not in result.stdout
    assert (target.read_bytes() if target.exists() else None) == original
    after = invoke(tmp_path, *args)
    assert (after.returncode, after.stdout, after.stderr) == (0, before.stdout, before.stderr)


@pytest.mark.parametrize("target", ["task_t1_copy.jsonl", "sessions/task_log.session.jsonl"])
def test_csv_cannot_split_a_mapped_worker_pair(tmp_path: Path, target: str) -> None:
    write_pair(tmp_path, "run")
    run = tmp_path / "run"
    entry = {
        "session_file": "sessions/task_t1_copy.session.jsonl",
        "trace_file": "task_log.jsonl",
        "task_id": "task",
        "trial": 1,
    }
    (run / "sessions/trial.session.jsonl").rename(run / entry["session_file"])
    trace = run / "trial.jsonl"
    trace.write_bytes(b'{"type":"trace_start"}\n' + trace.read_bytes())
    trace.rename(run / entry["trace_file"])
    (run / "session_map.json").write_text(json.dumps({"entries": [entry]}), encoding="utf-8")
    result = invoke(tmp_path, "--csv", str(run / target))
    assert result.returncode == 2 and "--csv" in result.stderr
    assert not (run / target).exists()
    report = run / "sessions/audit.csv"
    normal = invoke(tmp_path, "--csv", str(report))
    assert normal.returncode == 0, normal.stderr
    assert "matched: 1" in normal.stdout and b"run,task_log,ok" in report.read_bytes()


@pytest.mark.parametrize("link_type", ["hard", "symbolic"])
def test_csv_protects_unpaired_log_in_run_without_pairs(tmp_path: Path, link_type: str) -> None:
    write_pair(tmp_path, "daily")
    other = tmp_path / "empty"
    other.mkdir()
    log = other / "timing.jsonl"
    log.write_bytes(b'{"elapsed":10}\n')
    output = tmp_path / "out.csv"
    try:
        if link_type == "hard":
            output.hardlink_to(log)
        else:
            output.symlink_to(log)
    except OSError as exc:
        pytest.skip(f"link fixture unavailable: {exc}")
    result = invoke(tmp_path, "--csv", str(output))
    assert result.returncode == 2 and "--csv" in result.stderr
    assert log.read_bytes() == output.read_bytes() == b'{"elapsed":10}\n'


def test_csv_preserves_absent_archive_via_symlink(tmp_path: Path) -> None:
    run = tmp_path / "daily"
    run.mkdir()
    (run / "key.jsonl").write_bytes(b'{"type":"trace_start"}\n')
    target = run / "sessions/key.session.jsonl"
    output = tmp_path / "out.csv"
    try:
        output.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"link fixture unavailable: {exc}")
    result = invoke(tmp_path, "--run", "daily", "--csv", str(output))
    assert result.returncode == 2 and "--csv" in result.stderr
    assert output.is_symlink() and not target.parent.exists()


@pytest.mark.parametrize("link_type", ["hard", "symbolic"])
def test_csv_preserves_linked_input_from_earlier_run(
    tmp_path: Path, link_type: str
) -> None:
    write_pair(tmp_path, "first")
    write_pair(tmp_path, "second")
    source = tmp_path / "first/sessions/trial.session.jsonl"
    (tmp_path / "first/trial.jsonl").unlink()
    original = source.read_bytes()
    output = tmp_path / "audit.csv"
    try:
        if link_type == "hard":
            output.hardlink_to(source)
        else:
            output.symlink_to(source)
    except OSError as error:
        pytest.skip(f"link fixture unavailable: {error}")
    result = invoke(tmp_path, "--csv", str(output))
    assert source.read_bytes() == output.read_bytes() == original
    assert result.returncode != 0
    assert "--csv" in result.stderr and source.name in result.stderr


@pytest.mark.parametrize("option", ["--root", "--csv", "--run"])
@pytest.mark.parametrize("value", ["", "  ", "\0"])
def test_invalid_paths_report_cli_errors(tmp_path: Path, monkeypatch, capsys, option, value) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--root", str(tmp_path), option, value])
    with pytest.raises(SystemExit) as error:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    assert error.value.code != 0
    assert option in capsys.readouterr().err


def test_audit_skips_bad_records_and_session_directories(tmp_path: Path) -> None:
    write_pair(tmp_path, "run")
    sessions = tmp_path / "run/sessions"
    (sessions / "fake.session.jsonl").mkdir()
    path = sessions / "trial.session.jsonl"
    path.write_bytes(b"[" * 20000 + b"]" * 20000 + b"\n" + path.read_bytes())
    result = invoke(tmp_path, "--csv", str(tmp_path / "new/audit.csv"))
    assert result.returncode == 0, result.stderr
    assert "matched: 1" in result.stdout
    assert b"run,trial,ok" in (tmp_path / "new/audit.csv").read_bytes()


@pytest.mark.parametrize("filename", ["sessions/trial.session.jsonl", "trial.jsonl"])
def test_cli_does_not_match_a_pair_with_truncated_json(
    tmp_path: Path, filename: str
) -> None:
    write_pair(tmp_path, "run")
    path = tmp_path / "run" / filename
    with path.open("a", encoding="utf-8") as stream:
        stream.write('{"message":')
    output = tmp_path / "audit.csv"
    result = invoke(tmp_path, "--csv", str(output))
    assert result.returncode == 0, result.stderr
    assert "  matched: 0\n" in result.stdout
    assert "  insufficient_evidence: 1\n" in result.stdout
    assert f"{path}:2: malformed JSON record" in result.stderr
    assert b"run,trial,insufficient_evidence" in output.read_bytes()


@pytest.mark.parametrize("filename", ["sessions/trial.session.jsonl", "trial.jsonl"])
def test_audit_keeps_other_rows_after_an_oversized_integer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str
) -> None:
    import csv

    monkeypatch.setenv("PYTHONINTMAXSTRDIGITS", "640")
    write_pair(tmp_path, "affected")
    write_pair(tmp_path, "healthy")
    path = tmp_path / "affected" / filename
    record = path.read_text(encoding="utf-8")
    value = "7" * 641
    extra = record.replace("{", '  {"payload":' + value + ",", 1)
    path.write_text(extra + record, encoding="utf-8")

    output = tmp_path / "audit.csv"
    result = invoke(tmp_path, "--csv", str(output))
    assert result.returncode == 0, result.stderr
    assert f"{path}:1: JSON object exceeds decoder limits" in result.stderr
    assert "payload" not in result.stderr
    assert "  matched: 1\n" in result.stdout
    assert "  insufficient_evidence: 1\n" in result.stdout
    with output.open(encoding="utf-8", newline="") as stream:
        rows = {row["run"]: row for row in csv.DictReader(stream)}
    assert rows["affected"]["status"] == "insufficient_evidence"
    assert rows["affected"]["session_input"] == rows["affected"]["trace_input"] == "10"
    assert rows["healthy"]["status"] == "ok"


@pytest.mark.parametrize("filename", ["sessions/trial.session.jsonl", "trial.jsonl"])
def test_audit_marks_objects_when_the_decoder_hits_its_recursion_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, filename: str
) -> None:
    write_pair(tmp_path, "run")
    path = tmp_path / "run" / filename
    extra = '  {"payload":[0]}'
    with path.open("a", encoding="utf-8") as stream:
        stream.write(extra)

    # Nesting limits vary by runtime. Fail just this record at the decoder boundary.
    loads = json.loads

    def decode(line, **kwargs):
        if line == extra:
            raise RecursionError
        return loads(line, **kwargs)

    monkeypatch.setattr(json, "loads", decode)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--root", str(tmp_path)])
    runpy.run_path(str(SCRIPT), run_name="__main__")
    result = capsys.readouterr()
    assert f"{path}:2: JSON object exceeds decoder limits" in result.err
    assert "  matched: 0\n" in result.out
    assert "  insufficient_evidence: 1\n" in result.out


def test_token_counts_require_ascii_integers() -> None:
    count = runpy.run_path(str(SCRIPT))["_token_count"]
    for value in ["８０", "٥٠", "1_000", "+5", " 2", 2.0, False, -1, "9" * 20000]:
        assert count(value) is None
    assert [count(v) for v in ("000", "17", 19)] == [0, 17, 19]


def test_run_cannot_escape_via_link_or_windows_path(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    write_pair(tmp_path, "outside")
    (root / "escape").symlink_to(tmp_path / "outside")
    (root / "loop").symlink_to("loop")
    for name in ("escape", "loop", r"a\b", "C:run"):
        result = invoke(root, "--run", name)
        assert result.returncode != 0 and "--run" in result.stderr
        assert "Traceback" not in result.stderr


def test_csv_rejects_directory_and_invalid_parent(tmp_path: Path) -> None:
    write_pair(tmp_path, "daily")
    parent = tmp_path / "file"
    parent.write_bytes(b"original")
    for path in (str(tmp_path), str(parent / "audit.csv"), str(parent) + "/"):
        result = invoke(tmp_path, "--csv", path)
        assert result.returncode != 0 and "--csv" in result.stderr
        assert "Traceback" not in result.stderr
    assert parent.read_bytes() == b"original"


@pytest.mark.parametrize("failure, expected", [(KeyboardInterrupt, KeyboardInterrupt), (OSError, SystemExit)])
def test_csv_preserves_link_mode_and_previous_report_on_failure(
    tmp_path: Path, monkeypatch, failure, expected
) -> None:
    import csv

    write_pair(tmp_path, "daily")
    output = tmp_path / "report"
    output.write_bytes(b"old")
    output.chmod(0o640)
    link = tmp_path / "audit.csv"
    link.symlink_to(output)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--root", str(tmp_path), "--csv", str(link)])
    before = set(tmp_path.iterdir())

    def interrupt(stream):
        stream.write("partial")
        raise failure

    with monkeypatch.context() as context:
        context.setattr(csv, "writer", interrupt)
        with pytest.raises(expected):
            runpy.run_path(str(SCRIPT), run_name="__main__")
    assert set(tmp_path.iterdir()) == before
    assert output.read_bytes() == b"old"
    assert invoke(tmp_path, "--csv", str(link)).returncode == 0
    assert link.is_symlink() and b"daily,trial,ok" in output.read_bytes()
    assert output.stat().st_mode & 0o777 == 0o640


def test_csv_replaces_unrelated_existing_output(tmp_path: Path) -> None:
    write_pair(tmp_path, "daily")
    output = tmp_path / "audit.csv"
    output.write_bytes(b"old report" * 100)
    result = invoke(tmp_path, "--csv", str(output))
    assert result.returncode == 0, result.stderr
    lines = output.read_bytes().splitlines()
    assert len(lines) == 2
    assert lines[0].startswith(b"run,trial,status,")
    assert lines[1].startswith(b"daily,trial,ok,")
    assert b"old report" not in lines[1]


def test_missing_trace_remains_a_discrepancy(tmp_path: Path) -> None:
    write_pair(tmp_path, "run")
    (tmp_path / "run/trial.jsonl").unlink()
    result = invoke(tmp_path, "--run", "run")
    assert result.returncode == 0, result.stderr
    assert "missing_trace: 1" in result.stdout


@pytest.mark.parametrize("paired", [False, True])
def test_run_includes_graded_trace_when_archive_is_missing(tmp_path, paired):
    import csv

    run = tmp_path / "daily"
    if paired:
        write_pair(tmp_path, "daily")
    else:
        run.mkdir()
    records = [
        {"type": "trace_start", "task_id": "calendar"},
        {
            "type": "message",
            "message": {"role": "assistant"},
            "usage": {"input_tokens": 11, "output_tokens": 4},
        },
        {"type": "trace_end", "model_input_tokens": 11, "model_output_tokens": 4},
    ]
    (run / "calendar_ab12.jsonl").write_text(
        "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
    )
    (run / "events.jsonl").write_text('{"type":"log"}\n', encoding="utf-8")
    csv_path = tmp_path / "audit.csv"
    result = invoke(tmp_path, "--run", "daily", "--detail", "--csv", str(csv_path))
    assert result.returncode == 0, result.stderr
    assert f"total_pairs: {1 + int(paired)}" in result.stdout
    assert f"matched: {int(paired)}" in result.stdout
    assert "missing_session: 1" in result.stdout

    with csv_path.open(newline="") as stream:
        rows = {row["trial"]: row for row in csv.DictReader(stream)}
    orphan = rows["calendar_ab12"]
    assert orphan["status"] == "missing_session"
    assert orphan["session_input"] == ""
    assert (orphan["trace_input"], orphan["trace_output"]) == ("11", "4")
    assert "events" not in rows
    if paired:
        assert rows["trial"]["status"] == "ok"


def test_invalid_utf8_in_auxiliary_logs_keeps_other_runs(tmp_path: Path) -> None:
    write_pair(tmp_path, "healthy")
    other = tmp_path / "other"
    other.mkdir()
    (other / "timer.jsonl").write_bytes(b'\xff\n{"type":"log"}\n{"type":"trace_start"}\n')
    (other / "empty.jsonl").write_bytes(b"\xff\n")
    output = tmp_path / "audit.csv"

    result = invoke(tmp_path, "--csv", str(output))

    assert result.returncode == 0, result.stderr
    assert "timer.jsonl:1: invalid UTF-8" in result.stderr
    assert "empty.jsonl:1: invalid UTF-8" in result.stderr
    assert "total_pairs: 1" in result.stdout
    assert "matched: 1" in result.stdout
    rows = output.read_text(encoding="utf-8").splitlines()
    assert len(rows) == 2
    assert rows[1].startswith("healthy,trial,ok,")


def test_missing_session_after_unreadable_prefix(tmp_path: Path) -> None:
    run = tmp_path / "daily"
    run.mkdir()
    trace = run / "calendar.jsonl"
    original = b'\xff\n\xfe\n{"type":"trace_start"}\n'
    trace.write_bytes(original)
    output = tmp_path / "audit.csv"

    result = invoke(tmp_path, "--run", "daily", "--csv", str(output))

    assert result.returncode == 0, result.stderr
    assert "calendar.jsonl:1: invalid UTF-8" in result.stderr
    assert "calendar.jsonl:2: invalid UTF-8" in result.stderr
    assert "missing_session: 1" in result.stdout
    assert "daily,calendar,missing_session," in output.read_text(encoding="utf-8")

    collision = invoke(tmp_path, "--run", "daily", "--csv", str(trace))
    assert collision.returncode == 2
    assert "--csv would overwrite input file" in collision.stderr
    assert trace.read_bytes() == original


def test_csv_directory_dot_does_not_replace_a_regular_file(tmp_path: Path) -> None:
    write_pair(tmp_path, "daily")
    output = tmp_path / "report.csv"
    output.write_bytes(b"previous")
    result = invoke(tmp_path, "--csv", str(output) + "/.")
    assert output.read_bytes() == b"previous"
    assert result.returncode == 2 and "--csv" in result.stderr
    missing = tmp_path / "new" / "report.csv"
    assert invoke(tmp_path, "--csv", str(missing) + "/.").returncode == 2
    assert not missing.parent.exists()


@pytest.mark.parametrize("file_name", ["sessions/trial.session.jsonl", "trial.jsonl", "events.jsonl"])
def test_read_error_preserves_other_token_audit_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, file_name: str
) -> None:
    write_pair(tmp_path, "healthy")
    write_pair(tmp_path, "damaged")
    unreadable = tmp_path / "damaged" / file_name
    if file_name == "events.jsonl":
        unreadable.write_text('{"type":"log"}\n', encoding="utf-8")

    original_open = Path.open

    def open_without_unreadable(path, *args, **kwargs):
        if path == unreadable:
            raise PermissionError("fixture denies this read")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_without_unreadable)
    output = tmp_path / "audit.csv"
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--root", str(tmp_path),
                                    "--detail", "--csv", str(output)])
    runpy.run_path(str(SCRIPT), run_name="__main__")

    result = capsys.readouterr()
    expected = "ok" if file_name == "events.jsonl" else "insufficient_evidence"
    assert f"damaged,trial,{expected}," in output.read_text(encoding="utf-8")
    assert "healthy,trial,ok," in output.read_text(encoding="utf-8")
    assert str(unreadable) in result.err
    assert "fixture denies this read" in result.err


@pytest.mark.parametrize("option", ["--root", "--run", "--csv"])
@pytest.mark.parametrize("bad", ["bad\npath", "bad\x7fpath", "bad\x85path"])
def test_control_char_paths_are_rejected(tmp_path: Path, option: str, bad: str) -> None:
    write_pair(tmp_path, "daily")
    res = subprocess.run([sys.executable, str(SCRIPT), "--root", str(tmp_path), option, bad],
                         capture_output=True, text=True, encoding="utf-8", check=False)
    assert res.returncode == 2 and option in res.stderr and "=== Summary ===" not in res.stdout


def test_tilde_and_dot_tilde_paths_with_home_validation(tmp_path: Path) -> None:
    home, work = tmp_path / "home", tmp_path / "work"
    write_pair(home / "traces", "daily")
    write_pair(work / "~" / "traces", "daily")
    env_ok = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    cmd = [sys.executable, str(SCRIPT)]
    assert subprocess.run([*cmd, "--root", "~/traces", "--csv", "~/audit.csv"],
                          cwd=work, env=env_ok, capture_output=True, text=True, encoding="utf-8", check=False).returncode == 0
    assert (home / "audit.csv").is_file() and not (work / "~" / "audit.csv").exists()
    env_bad = {k: v for k, v in os.environ.items() if k not in ("HOME", "USERPROFILE", "HOMEPATH", "HOMEDRIVE")}
    env_bad.update({"HOME": "/bad\x85home", "USERPROFILE": "/bad\x85home"})
    bad = subprocess.run([*cmd, "--root", "~/traces"],
                         cwd=work, env=env_bad, capture_output=True, text=True, encoding="utf-8", check=False)
    assert bad.returncode == 2 and "home directory" in bad.stderr
    lit = subprocess.run([*cmd, "--root", "./~/traces", "--csv", "./~/audit.csv"],
                         cwd=work, env=env_bad, capture_output=True, text=True, encoding="utf-8", check=False)
    assert lit.returncode == 0 and (work / "~" / "audit.csv").is_file()


def test_csv_preflight_blocks_scan_stdout_and_preserves_posix_backslash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_pair(tmp_path, "daily")
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    for bad_csv in (str(tmp_path), str(blocker / "out.csv"), str(tmp_path / "daily" / "trial.jsonl")):
        res = invoke(tmp_path, "--csv", bad_csv)
        assert res.returncode == 2 and "--csv" in res.stderr and "=== Summary ===" not in res.stdout
    monkeypatch.setattr(comparison_paths.os, "sep", "/")
    monkeypatch.setattr(comparison_paths.os, "altsep", None)
    monkeypatch.setattr(comparison_paths.os.path, "basename", lambda p: p.rsplit("/", 1)[-1])
    assert comparison_paths.resolve_file_path("report\\", label="--csv") == Path("report\\")
