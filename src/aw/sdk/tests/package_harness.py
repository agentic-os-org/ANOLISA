"""Run SDK package commands and the same contracts against both installations."""

from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
import subprocess

import event_contract
import semantic_contract
import source_contract


CONTRACTS = {
    "semantic": semantic_contract.run,
    "event": event_contract.run,
    "source": source_contract.run,
}


def check_registered_contracts(tests_dir: Path | None = None) -> list[str]:
    directory = Path(__file__).resolve().parent if tests_dir is None else tests_dir
    registered = set(CONTRACTS)
    python_consumers = {
        path.stem.removesuffix("_consumer") for path in directory.glob("*_consumer.py")
    }
    ts_consumers = {
        path.stem.removesuffix("-consumer") for path in directory.glob("*-consumer.mjs")
    }
    if not registered or registered != python_consumers or registered != ts_consumers:
        raise RuntimeError(
            f"SDK contract registry mismatch: registered={sorted(registered)} "
            f"python={sorted(python_consumers)} typescript={sorted(ts_consumers)}"
        )
    return sorted(registered)


def run(command: list[str], cwd: Path, environment: dict[str, str]) -> str:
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
    return result.stdout


def submit_contracts(
    pool: ThreadPoolExecutor,
    binary: str,
    commands: dict[str, list[str]],
    root: Path,
    environment: dict[str, str],
) -> dict[str, Future]:
    names = check_registered_contracts()
    return {
        name: pool.submit(CONTRACTS[name], binary, commands[name], root, environment)
        for name in names
    }


def complete_contracts(futures: dict[str, Future]) -> list[str]:
    for future in futures.values():
        future.result()
    return sorted(futures)
