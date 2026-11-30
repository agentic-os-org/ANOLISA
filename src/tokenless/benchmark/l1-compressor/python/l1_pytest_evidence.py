"""Measure diagnostic evidence in native pytest and Tokenless RTK output."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import sysconfig
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from pytest_evidence import CASES, score

ROOT = Path(__file__).resolve().parents[1]
PYTEST_VERSION = "8.3.5"
ARGS = ["-c", "pytest.ini", "--color=no", "--tb=short", "test_case.py"]


@dataclass
class Run:
    exit_code: int | None
    error: str | None
    output_bytes: int
    log: str
    evidence: dict[str, bool]


def executable(name: str) -> str:
    return str(Path(shutil.which(name) or name).resolve())


def isolated_env(work: Path, scripts: Path) -> dict[str, str]:
    home = work / "home"
    home.mkdir()
    env = {
        key: os.environ[key]
        for key in ("SYSTEMROOT", "WINDIR", "PATHEXT", "COMSPEC")
        if key in os.environ
    }
    return {
        **env,
        "PATH": os.pathsep.join((str(scripts), os.defpath)),
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(home),
        "LOCALAPPDATA": str(home),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_DATA_HOME": str(home / "data"),
        "TOKENLESS_DATA_DIR": str(home / "tokenless"),
        "TMPDIR": str(home),
        "TEMP": str(home),
        "TMP": str(home),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "LC_ALL": "C",
        "COLUMNS": "120",
    }


def run_case(
    case: str, command: list[str], log: Path, scripts: Path, timeout: int
) -> Run:
    code = None
    error = None
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        shutil.copyfile(
            ROOT / "fixtures" / "pytest_evidence" / f"{case}.py", work / "test_case.py"
        )
        (work / "pytest.ini").write_text("[pytest]\n", encoding="ascii")
        with log.open("wb") as stream:
            try:
                with subprocess.Popen(
                    command + ARGS,
                    cwd=work,
                    env=isolated_env(work, scripts),
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                    start_new_session=os.name == "posix",
                ) as proc:
                    try:
                        code = proc.wait(timeout)
                    except subprocess.TimeoutExpired:
                        error = "timeout"
                        if os.name == "posix":
                            os.killpg(proc.pid, signal.SIGKILL)
                        else:
                            subprocess.run(
                                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                capture_output=True,
                                check=False,
                            )
                            proc.kill()
            except OSError as exc:
                error = f"{type(exc).__name__}: {exc.strerror}"
    data = log.read_bytes()
    return Run(
        code, error, len(data), log.name, score(case, data.decode("utf-8", "replace"))
    )


def verdict(native: Run, rtk: Run, expected: int) -> str:
    if (
        native.error
        or native.exit_code != expected
        or not all(native.evidence.values())
    ):
        return "invalid-baseline"
    if rtk.error:
        return "run-error"
    if rtk.exit_code != expected or not all(rtk.evidence.values()):
        return "loss"
    return "retained"


def probe(command: list[str], *, cwd: Path, env: dict[str, str]) -> str | None:
    try:
        result = subprocess.run(
            command, cwd=cwd, env=env, capture_output=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return (
        (result.stdout.decode("utf-8", "replace").strip() or None)
        if not result.returncode
        else None
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--tokenless", default=os.environ.get("TOKENLESS_BIN", "tokenless")
    )
    parser.add_argument(
        "--reports", type=Path, default=ROOT / "reports" / "pytest-evidence"
    )
    parser.add_argument("--timeout", type=int, default=30, metavar="SECONDS")
    args = parser.parse_args()
    if args.timeout < 1:
        parser.error("--timeout must be positive")
    scripts = Path(sysconfig.get_path("scripts"))
    pytest = scripts / ("pytest.exe" if os.name == "nt" else "pytest")
    tokenless = executable(args.tokenless)
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        env = isolated_env(work, scripts)
        pytest_version = probe([str(pytest), "--version"], cwd=work, env=env)
        if pytest_version != f"pytest {PYTEST_VERSION}":
            parser.error(
                f"expected pytest {PYTEST_VERSION} in {scripts}; found {pytest_version!r}"
            )
        tokenless_version = probe([tokenless, "--version"], cwd=work, env=env)
        rtk_version = probe([tokenless, "rtk", "--version"], cwd=work, env=env)
    args.reports.mkdir(parents=True, exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix="run-", dir=args.reports))
    revision = probe(["git", "rev-parse", "HEAD"], cwd=ROOT, env=dict(os.environ))
    cases = {}
    status = 0
    for case, diagnostics in CASES.items():
        expected = int(bool(diagnostics))
        native = run_case(
            case, [str(pytest)], output / f"{case}-native.log", scripts, args.timeout
        )
        rtk = run_case(
            case,
            [tokenless, "rtk", "pytest"],
            output / f"{case}-rtk.log",
            scripts,
            args.timeout,
        )
        outcome = verdict(native, rtk, expected)
        status = max(
            status,
            {"retained": 0, "loss": 1, "run-error": 2, "invalid-baseline": 2}[outcome],
        )
        cases[case] = {
            "outcome": outcome,
            "expected_exit": expected,
            "native": asdict(native),
            "rtk": asdict(rtk),
        }
        print(
            f"{case}: {outcome}; bytes {native.output_bytes} -> {rtk.output_bytes}; exit {native.exit_code} -> {rtk.exit_code}"
        )
        for side, run in (("native", native), ("rtk", rtk)):
            if run.error:
                print(f"  {side}: {run.error}")
            for signal_name, present in run.evidence.items():
                if not present:
                    print(f"  {side} missing: {signal_name}")
    report = {
        "python": platform.python_version(),
        "platform": f"{platform.system()} {platform.machine()}",
        "pytest": pytest_version,
        "tokenless": tokenless_version,
        "rtk": rtk_version,
        "checkout_commit": revision,
        "pytest_args": ARGS,
        "timeout_seconds": args.timeout,
        "cases": cases,
    }
    target = output / "report.json"
    target.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(target)
    return status


if __name__ == "__main__":
    sys.exit(main())
