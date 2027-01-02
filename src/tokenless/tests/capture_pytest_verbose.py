"""Capture native verbose pytest fixtures with local paths removed."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

PASSING = r"""
import pytest


@pytest.mark.parametrize("case", range(1, 25), ids=lambda case: f"sample {case:02} / ordering")
def test_a_keeps_package_order(case):
    package = {"id": case, "name": f"package-{case}"}
    assert list(package) == ["id", "name"]


@pytest.mark.parametrize("case", range(1, 25), ids=lambda case: f"sample {case:02} / metadata")
def test_z_keeps_package_metadata(case):
    package = {"id": case, "tags": ["build", "reproducible"]}
    assert package["tags"][0] == "build"
"""

MIXED = r"""


def test_package_lookup_diagnostic():
    actual = {"exit_code": 2, "detail": "fixture-package-not-present"}
    expected = {"exit_code": 0, "detail": "fixture-package-found"}
    assert actual == expected


@pytest.mark.skip(reason="fixture backend disabled")
def test_optional_package_backend():
    raise AssertionError("fixture skipped this test")


@pytest.mark.xfail(reason="fixture reports a known failure")
def test_known_package_failure():
    assert False


@pytest.mark.xfail(reason="fixture reports an unexpected pass", strict=False)
def test_unexpected_package_pass():
    assert True
"""


def create_workspace(root: Path) -> dict[str, Path]:
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    family = Path("tests/integration adapters/distribution/package_inventory")
    cases = {
        "passing-verbose": family / "test_package_inventory_preserves_order.py",
        "mixed-verbose": family / "test_package_inventory_preserves_metadata.py",
    }
    for name, relative in cases.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        source = PASSING + (MIXED if name == "mixed-verbose" else "")
        target.write_text(source.lstrip(), encoding="utf-8", newline="\n")
    return cases


def run_capture(root: Path, args: list[str], code: int) -> bytes:
    env = {
        **os.environ,
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": "",
        "PYTHONIOENCODING": "utf-8",
    }
    result = subprocess.run(
        [sys.executable, "-m", "pytest", *args],
        cwd=root,
        env=env,
        capture_output=True,
        check=False,
    )
    if result.returncode != code:
        raise SystemExit(
            f"pytest exited {result.returncode}, expected {code}: {result.stderr.decode(errors='replace')}"
        )
    raw = result.stdout.decode("utf-8")
    return (
        raw.replace(str(root), "<fixture>")
        .replace(sys.executable, "<python>")
        .encode("utf-8")
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    entries = []
    with tempfile.TemporaryDirectory(prefix="tokenless-pytest-fixture-") as temp:
        root = Path(temp)
        for name, module in create_workspace(root).items():
            flags = ["-vv", "--color=no", "-p", "no:cacheprovider", module.as_posix()]
            exit_code = int(name == "mixed-verbose")
            raw = run_capture(root, flags, exit_code)
            data = raw.replace(b"\r\n", b"\n")
            filename = name + ".txt"
            (args.output / filename).write_bytes(data)
            entries.append(
                {
                    "file": filename,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "capture": {
                        "platform": sys.platform,
                        "python": sys.version.split()[0],
                        "pytest": run_capture(root, ["--version"], 0).decode().strip(),
                        "arguments": flags,
                        "exit_code": exit_code,
                        "normalization": "UTF-8, local workspace and interpreter paths removed, LF",
                    },
                }
            )
    (args.output / "provenance.json").write_text(
        json.dumps(entries, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


if __name__ == "__main__":
    main()
