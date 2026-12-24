"""Build core and optional Python SDK wheels outside the checkout and run contracts."""

import concurrent.futures
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile
from semantic_contract import run as semantic
from event_contract import run as events
from source_contract import run as language_source

CORE_SHARDS = 4


def run(command: list[str], cwd: Path, environment: dict[str, str]) -> None:
    result = subprocess.run(
        command,
        cwd=cwd,
        env=environment,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=90,
    )
    if result.returncode:
        raise RuntimeError(result.stdout)


def core_test_counts(installed: Path, tests: Path, index: int) -> tuple[int, int]:
    import unittest

    # Keep the wheel ahead of test helpers, including during discovery.
    sys.path[:0] = [str(installed), str(tests)]
    import aw_sdk

    if not Path(aw_sdk.__file__).resolve().is_relative_to(installed.resolve()):
        raise RuntimeError(f"Expected the installed wheel, got {aw_sdk.__file__}")
    loader = unittest.TestLoader()
    suite = loader.discover(str(tests))
    if loader.errors:
        raise RuntimeError("\n".join(loader.errors))
    total = suite.countTestCases()
    # Discovery orders the module suites by path. Keep module fixtures together.
    shard = unittest.TestSuite(list(suite)[index::CORE_SHARDS])
    expected = shard.countTestCases()
    if not expected:
        raise RuntimeError(f"Empty test shard {index}")
    result = unittest.TextTestRunner().run(shard)
    if not result.wasSuccessful() or result.skipped or result.testsRun != expected:
        raise RuntimeError(f"Failed or incomplete test shard {index}")
    return total, result.testsRun


def run_core_tests(
    pool: concurrent.futures.ThreadPoolExecutor,
    root: Path,
    tests: Path,
    environment: dict[str, str],
) -> None:
    command = [
        sys.executable, "-B", __file__, "--core-tests", environment["PYTHONPATH"], str(tests)
    ]

    def run_shard(index: int) -> tuple[int, int]:
        # Test diagnostics and child processes can write to both standard streams.
        output = root / f"core-{index}.json"
        run([*command, str(index), str(output)], root, environment)
        return tuple(json.loads(output.read_text()))

    counts = list(pool.map(run_shard, range(CORE_SHARDS)))
    executed = sum(count for _, count in counts)
    for total, _ in counts:
        if executed != total:
            raise RuntimeError(f"Ran {executed} of {total} discovered core tests")


def build_wheel(python: str, package: Path, out: Path, environment: dict[str, str]) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    run(
        [
            python,
            "-m",
            "pip",
            "wheel",
            "--no-build-isolation",
            "--no-deps",
            "--no-index",
            str(package),
            "--wheel-dir",
            str(out),
        ],
        out,
        environment,
    )
    (wheel,) = out.glob("*.whl")
    return wheel


def assert_core_wheel_boundary(wheel: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
    forbidden = [
        name
        for name in names
        if name.startswith(("aw_sdk/_native/", "aw_sdk/_native\\"))
    ]
    assert not forbidden, f"core wheel must not bundle framework adapters: {forbidden}"
    for required in (
        "aw_sdk/client.py",
        "aw_sdk/admission.py",
        "aw_sdk/task_scope.py",
        "aw_sdk/deployment.py",
        "aw_sdk/control.py",
        "aw_sdk/sources.py",
        "aw_sdk/_execution_context.py",
        "aw_sdk/_source_profile.py",
        "aw_sdk/_source_mutation.py",
    ):
        assert required in names, f"core wheel missing {required}"


def main(binary: str, packages: tuple[Path, Path, Path] | None = None) -> None:
    sdk = Path(__file__).resolve().parents[1]
    core_package = sdk / "python"
    adapters = sdk / "python-adapters"
    # CI keeps its packaging interpreter separate from trusted native fixtures.
    python = (
        str(Path(os.environ["pythonLocation"]) / "bin/python3")
        if "pythonLocation" in os.environ
        else sys.executable
    )
    environment = dict(
        os.environ,
        AW_TEST_BINARY=str(Path(binary).resolve()),
        AW_CONTRACT_FIXTURE=str(sdk / "tests/fixtures/contract.json"),
    )
    with tempfile.TemporaryDirectory(prefix="aw-python-package-") as temporary:
        root = Path(temporary)
        if packages is None:
            # Seed a stale _native file in the core build dir to prove incremental rebuilds purge it.
            stale_native = sdk.parent / "target/python-sdk/build/lib/aw_sdk/_native/qwenpaw/stale.py"
            stale_native.parent.mkdir(parents=True, exist_ok=True)
            stale_native.write_text("# stale legacy bridge\n")
            # Build the standalone adapter with ordinary setuptools in a clean staging tree.
            agentscope_package = root / "agentscope-package"
            shutil.copytree(adapters / "agentscope", agentscope_package, ignore=shutil.ignore_patterns("build", "*.egg-info"))
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                agentscope_future = pool.submit(
                    build_wheel, python, agentscope_package, root / "wheels-agentscope", environment
                )
                core_future = pool.submit(
                    build_wheel, python, core_package, root / "wheels-core", environment
                )
                claude_future = pool.submit(
                    build_wheel, python, adapters / "claude", root / "wheels-claude", environment
                )
                qwenpaw_future = pool.submit(
                    build_wheel, python, adapters / "qwenpaw", root / "wheels-qwenpaw", environment
                )
                agentscope_wheels = [str(agentscope_future.result())]
                core_wheel = core_future.result()
                claude_wheel = claude_future.result()
                qwenpaw_wheel = qwenpaw_future.result()
        else:
            core_wheel, claude_wheel, qwenpaw_wheel = packages
            agentscope_wheels = []  # Existing release bundles contain three Python wheels.
        assert_core_wheel_boundary(core_wheel)
        core_installed = root / "installed-core"
        run(
            [
                python,
                "-m",
                "pip",
                "install",
                "--no-deps",
                "--no-index",
                "--target",
                str(core_installed),
                str(core_wheel),
            ],
            root,
            environment,
        )
        core_env = dict(environment, PYTHONPATH=str(core_installed))
        # Core-only install loads zero framework adapters and gives actionable install errors.
        run(
            [
                sys.executable,
                "-c",
                "import aw_sdk, aw_sdk.sources, sys\n"
                "assert 'aw_sdk_claude' not in sys.modules and 'aw_sdk_qwenpaw' not in sys.modules\n"
                "for mod, attr, pkg in (\n"
                "    ('aw_sdk.claude', 'ResidentClaude', 'anolisa-aw-sdk-claude'),\n"
                "    ('aw_sdk.qwenpaw', 'QwenPawPlugin', 'anolisa-aw-sdk-qwenpaw'),\n"
                "    ('aw_sdk.qwenpaw', 'AfterOnlyPlugin', 'anolisa-aw-sdk-qwenpaw'),\n"
                "):\n"
                "    try:\n"
                "        getattr(__import__(mod, fromlist=[attr]), attr)\n"
                "    except ModuleNotFoundError as exc:\n"
                "        assert pkg in str(exc), str(exc)\n"
                "    else:\n"
                "        raise AssertionError(f'missing optional adapter {pkg} succeeded')\n"
                "import aw_sdk.qwenpaw\n"
                "try:\n"
                "    aw_sdk.qwenpaw.prepare_runtime()\n"
                "except ModuleNotFoundError as exc:\n"
                "    assert 'anolisa-aw-sdk-qwenpaw' in str(exc), str(exc)\n"
                "else:\n"
                "    raise AssertionError('prepare_runtime succeeded without optional adapter')\n",
            ],
            root,
            core_env,
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=CORE_SHARDS + 3) as pool:
            futures = [
                pool.submit(
                    semantic,
                    binary,
                    [sys.executable, "-B", str(sdk / "tests/semantic_consumer.py")],
                    root,
                    core_env,
                ),
                pool.submit(
                    events,
                    binary,
                    [sys.executable, "-B", str(sdk / "tests/event_consumer.py")],
                    root,
                    core_env,
                ),
                pool.submit(
                    language_source,
                    binary,
                    [sys.executable, "-B", str(sdk / "tests/source_consumer.py")],
                    root,
                    core_env,
                ),
            ]
            run_core_tests(pool, root, core_package / "tests", core_env)
            for future in futures:
                future.result()

        # Install optional framework adapter wheels alongside core and verify zero regression.
        run(
            [
                python,
                "-m",
                "pip",
                "install",
                "--no-deps",
                "--no-index",
                "--target",
                str(core_installed),
                str(claude_wheel),
                str(qwenpaw_wheel),
                *agentscope_wheels,
            ],
            root,
            environment,
        )
        run(
            [
                sys.executable,
                "-c",
                "import aw_sdk, sys; "
                "from aw_sdk.claude import ResidentClaude; "
                "from aw_sdk_claude import ResidentClaude as DirectClaude; "
                "from aw_sdk.qwenpaw import AfterOnlyPlugin; "
                "from aw_sdk_qwenpaw import AfterOnlyPlugin as DirectAfter; "
                "assert ResidentClaude is DirectClaude and AfterOnlyPlugin is DirectAfter; "
                "assert 'claude_agent_sdk' not in sys.modules; "
                "assert 'agentscope' not in sys.modules; assert 'qwenpaw' not in sys.modules",
            ],
            root,
            core_env,
        )
        if agentscope_wheels:
            run([sys.executable, "-c", "from aw_sdk_agentscope import approval_agent; "
                 "import sys; assert callable(approval_agent) and 'agentscope' not in sys.modules"],
                root, core_env)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            adapter_futures = [
                pool.submit(
                    run,
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "unittest",
                        "discover",
                        "-s",
                        str(adapters / adapter / "tests"),
                    ],
                    root,
                    core_env,
                )
                for adapter in ("claude", "qwenpaw")
            ]
            for future in adapter_futures:
                future.result()
    print(json.dumps({"status": "passed", "package": "python"}))


if __name__ == "__main__":
    if sys.argv[1] == "--core-tests":
        counts = core_test_counts(Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]))
        Path(sys.argv[5]).write_text(json.dumps(counts))
    else:
        main(sys.argv[1])
