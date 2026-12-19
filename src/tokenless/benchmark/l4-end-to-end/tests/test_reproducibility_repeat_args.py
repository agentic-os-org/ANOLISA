import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "assets/scripts/analyze_reproducibility.py"


def run_report(tmp_path, selection):
    (tmp_path / "runs/host1/out/repeat-1/arm-a").mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--runs", "runs", "--repeats", selection, "--out", "report.json"],
        cwd=tmp_path, capture_output=True, text=True, timeout=15,
    )


@pytest.mark.parametrize("selection", ["", "  ", "1,", "1,,2", "1,two,3", "two", "1_0", "１０", "+1", "-1"])
def test_malformed_selection_preserves_report(tmp_path, selection):
    report = tmp_path / "report.json"
    previous = b"previous report\r\n"
    report.write_bytes(previous)
    result = run_report(tmp_path, selection)
    assert result.returncode == 2
    position = 2 if "," in selection else 1
    assert f"error: --repeats item {position} must contain only ASCII decimal digits" in result.stderr
    assert "Traceback" not in result.stderr
    assert report.read_bytes() == previous


@pytest.mark.parametrize(
    "selection,expected",
    [("1", [1]), ("1, 2", [1, 2]), ("1, 10", [1, 10]), (" 1 ", [1]), ("1,1", [1, 1]), ("999999999", [999999999])],
)
def test_valid_repeat_indices(tmp_path, selection, expected):
    result = run_report(tmp_path, selection)
    assert result.returncode == 0, result.stderr
    assert json.loads((tmp_path / "report.json").read_text())["repeats_requested"] == expected


@pytest.mark.parametrize("selection,expected", [
    ("0000000001", [1]),
    ("1,1000000000", [1, 1000000000]),
    ("0" * 4301 + "1", [1]),
])
def test_existing_repeats(tmp_path, selection, expected):
    for repeat in expected:
        root = tmp_path / f"runs/host1/out/repeat-{repeat}"
        arm = root / "arm-a"
        (arm / "run/results").mkdir(parents=True)
        (root / "sweep-summary.txt").write_text(
            f"sweep repeat={repeat} arms=a n=1\nall arms produced evidence-backed results\n"
        )
        (arm / "report.json").write_text(json.dumps({"instances": {"x": {"prompt_tokens": 5}}}))
        (arm / "run/results/x.json").write_text(json.dumps({"instance_id": "x"}))
    result = run_report(tmp_path, selection)
    assert result.returncode == 0, result.stderr
    doc = json.loads((tmp_path / "report.json").read_text())
    assert doc["repeats_requested"] == doc["repeats_present_by_arm_host"]["a"]["host1"] == expected
    assert doc["by_arm"]["a"]["instances_compared"] == (1 if len(expected) > 1 else 0)


@pytest.mark.skipif(not hasattr(sys, "get_int_max_str_digits"), reason="no conversion limit")
@pytest.mark.parametrize("padding", ["", "0" * 100])
def test_conversion_limit_preserves_report(tmp_path, monkeypatch, padding):
    monkeypatch.setenv("PYTHONINTMAXSTRDIGITS", "640")
    report = tmp_path / "report.json"
    report.write_bytes(b"previous\r\n")
    result = run_report(tmp_path, "1," + padding + "9" * 641)
    assert result.returncode == 2
    assert "item 2 (641 digits) is too long" in result.stderr
    assert "9" * 641 not in result.stderr
    assert report.read_bytes() == b"previous\r\n"


def run_script(tmp_path, name, source, repeat, *args, temperature="0", lc_all=None):
    scripts = tmp_path / "assets/scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts.parent / "instances").mkdir(exist_ok=True)
    for helper in ("l4_repeat.sh", "l4_env.sh"):
        (scripts / helper).write_bytes(SCRIPT.with_name(helper).read_bytes().replace(b"\r\n", b"\n"))
    (scripts / name).write_bytes(source.encode())
    env = dict(os.environ, L4_REMOTE_WORK="work", L4_REPEAT=repeat, L4_HOSTS="test",
               L4_SSH_KEY="", L4_DASHSCOPE_KEYS="", DASHSCOPE_API_KEY="test",
               L4_TEMPERATURE=temperature, L4_ALLOW_GREEDY_REPEAT="0")
    if lc_all is not None:
        env["LC_ALL"] = lc_all
    return subprocess.run(
        [shutil.which("bash") or "bash", f"assets/scripts/{name}", *args], cwd=tmp_path,
        env=env, capture_output=True, text=True, timeout=15,
    )


def prefix_before(name, marker):
    prefix, found, _ = SCRIPT.with_name(name).read_text(encoding="utf-8").partition(marker)
    assert found, f"missing test boundary {marker!r} in {name}"
    return prefix


@pytest.mark.parametrize("repeat,expected", [
    ("", "1"), ("0001", "1"), ("000", "0"), ("008", "8"), ("1000000000", "1000000000"),
    ("1_0", None), ("+1", None), ("１０", None),
])
def test_sweep_paths(tmp_path, repeat, expected):
    for name, marker in [("remote_run.sh", "SUMMARY=$SWEEP"), ("run_pilot.sh", "PY_SWE=")]:
        source = prefix_before(name, marker) + 'echo "$SWEEP"\n'
        result = run_script(tmp_path, name, source, repeat)
        if expected is None:
            assert result.returncode == 2
            assert "L4_REPEAT" in result.stderr
        else:
            assert result.returncode == 0, result.stderr
            assert result.stdout.strip() == f"work/out/repeat-{expected}"
    assert not (tmp_path / "work").exists()


def fleet_source(stub):
    source = SCRIPT.with_name("remote_fleet.sh").read_text(encoding="utf-8")
    before, marker, after = source.partition("rsh() {")
    assert marker, "missing fleet SSH wrapper"
    return before + "rsh() { " + stub + "; }\n" + after.partition("\n")[2]


@pytest.mark.parametrize("phase", ["run", "dryrun", "status"])
def test_fleet_rejects_invalid_repeat_before_ssh(tmp_path, phase):
    source = fleet_source("exit 99")
    result = run_script(tmp_path, "remote_fleet.sh", source, "1_0", phase)
    assert result.returncode == 2
    assert "L4_REPEAT" in result.stderr


def test_fleet_status_reads_canonical_sweep(tmp_path):
    sweep = tmp_path / "work/out/repeat-1"
    results = sweep / "arm-a/run/results"
    results.mkdir(parents=True)
    (results / "x.json").write_text("{}")
    (sweep / "sweep-summary.txt").write_text("[sweep] --- arm a\nrunner rc=0\n")
    result = run_script(tmp_path, "remote_fleet.sh", fleet_source("bash -s"), "0001", "status")
    assert result.returncode == 0, result.stderr
    assert "arms_started=1 arms_finished=1 instances_done=1" in result.stdout


@pytest.mark.parametrize("repeat,temperature,blocked", [
    ("000", "0", False), ("0001", "0", False), ("2", "0", True),
    ("0002", "0", True), ("9" * 22, "0", True), ("0002", "0.5", False),
])
def test_greedy_repeat_guard(tmp_path, repeat, temperature, blocked):
    name = "remote_run.sh"
    prefix = prefix_before(name, "SUMMARY=$SWEEP")
    source = prefix_before(name, "# Arm table.")
    _, marker, guard = source.rpartition('if [[ "$L4_REPEAT"')
    assert marker, "missing greedy-repeat guard boundary"
    harness = prefix + 'note() { :; }\ndie() { echo "$*" >&2; exit 3; }\n' + marker + guard
    result = run_script(tmp_path, name, harness, repeat, temperature=temperature)
    assert result.returncode == (3 if blocked else 0), result.stderr
    if blocked:
        assert "L4_ALLOW_GREEDY_REPEAT=1" in result.stderr


def utf8_locale():
    bash = shutil.which("bash") or "bash"
    try:
        res = subprocess.run([bash, "-c", "locale -a"], capture_output=True, text=True, timeout=5)
    except OSError:
        return "en_US.UTF-8"
    if res.returncode == 0:
        locales = {line.strip() for line in res.stdout.splitlines() if line.strip()}
        for preferred in ("en_US.UTF-8", "en_US.utf8", "zh_CN.UTF-8", "zh_CN.utf8"):
            if preferred in locales:
                return preferred
        for loc in sorted(locales):
            low = loc.lower()
            if low.endswith((".utf-8", ".utf8")) and not low.startswith(("c.", "posix.")):
                return loc
        for fallback in ("C.UTF-8", "C.utf8"):
            if fallback in locales:
                return fallback
    return "en_US.UTF-8"


@pytest.mark.parametrize("locale_kind", ["C", "utf8"])
@pytest.mark.parametrize("repeat,expected", [("１０", None), ("0001", "1")])
def test_repeat_validation_across_locales(tmp_path, locale_kind, repeat, expected):
    lc_all = "C" if locale_kind == "C" else utf8_locale()
    for name, marker in [("remote_run.sh", "SUMMARY=$SWEEP"), ("run_pilot.sh", "PY_SWE=")]:
        source = prefix_before(name, marker) + 'echo "$SWEEP"\n'
        result = run_script(tmp_path, name, source, repeat, lc_all=lc_all)
        if expected is None:
            assert result.returncode == 2
            assert "L4_REPEAT" in result.stderr
        else:
            assert result.returncode == 0, result.stderr
            assert result.stdout.strip() == f"work/out/repeat-{expected}"
    if expected is None:
        result = run_script(tmp_path, "remote_fleet.sh", fleet_source("exit 99"), repeat, "run", lc_all=lc_all)
        assert result.returncode == 2
        assert "L4_REPEAT" in result.stderr
    assert not (tmp_path / "work").exists()
