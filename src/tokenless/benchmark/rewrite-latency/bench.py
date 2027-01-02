#!/usr/bin/env python3
"""Compare validated QwenWork PreTool invocations without executing commands."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import random
import re
import shlex
import shutil
import stat
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import suppress
from pathlib import Path

PARENT_ATTEMPTS = 8
_SHA256_CHUNK_SIZE = 128 * 1024

CASES = {
    "git": ("git status", "replace_arguments"),
    "compound": ("git status && ls -la .", "replace_arguments"),
    "native_find": ("git status && ls -la /tmp && find . -name '*.py'", "passthrough"),
    "native_grep": (
        "git status && ls -la /tmp && cat package.json | grep version",
        "passthrough",
    ),
    "unsupported": ("printf hello", "passthrough"),
    "empty": ("", "passthrough"),
}


def pre_tool_request(command: str, call_id: str) -> dict:
    return {
        "protocol_version": 2,
        "operation": "pre_tool",
        "attribution": {
            "agent_id": "qwenwork",
            "session_id": "rewrite-latency",
            "tool_use_id": call_id,
        },
        "input": {
            "tool_name": "Bash",
            "arguments": {"command": command, "timeout": 30},
            "command_field": "command",
            "capabilities": {"replace_arguments": True, "block_and_suggest": False},
        },
    }


def hook_payload(request: dict, cwd: Path) -> dict:
    return {
        "session_id": request["attribution"]["session_id"],
        "tool_use_id": request["attribution"]["tool_use_id"],
        "tool_name": "mcp__qw-builtin__mcp_workspace_bash",
        "cwd": str(cwd),
        "tool_input": request["input"]["arguments"],
    }


def validate_rewrite(command: str, original: str) -> None:
    """Check the fixed benchmark commands without executing shell output."""
    try:
        _check_stages(command, original)
    except ValueError as exc:
        raise ValueError(f"{exc}: {command!r}") from exc


def _check_stages(command: str, original: str) -> None:
    words = shlex.split(command)
    # Each git/ls segment gets its own launcher and attribution variables.
    # The legacy grep case can keep its input stage native.
    for part in re.split(r" (&&|\|) ", original):
        if part in ("&&", "|"):
            if words[:1] != [part]:
                raise ValueError("rewrite changed the command separator")
            words.pop(0)
            continue
        payload = shlex.split(part)
        if not payload:
            raise ValueError("empty requested command")
        native_stage = payload[0] == "cat" and words[:1] == payload[:1]
        if not native_stage:
            if words[:1] == ["env"]:
                words.pop(0)
            while words and words[0].startswith(
                # Keep in sync with the POSIX launcher in tokenless-runtime/src/entry.rs.
                (
                    "TOKENLESS_AGENT_ID=",
                    "TOKENLESS_SESSION_ID=",
                    "TOKENLESS_TOOL_USE_ID=",
                    "TOKENLESS_DATA_DIR=",
                    "TOKENLESS_RTK_RUN_ID=",
                    "TOKENLESS_RTK_ORDINAL=",
                )
            ):
                words.pop(0)
            launcher = Path(words.pop(0)).name if words else ""
            if launcher == "tokenless" and words[:1] == ["rtk"]:
                words.pop(0)
            elif launcher != "rtk":
                raise ValueError("rewrite missing RTK launcher")
            if payload[0] == "cat":
                # RTK exposes a rewritten cat stage as read.
                payload[0] = "read"
        if words[: len(payload)] != payload:
            raise ValueError("rewrite changed the requested command")
        del words[: len(payload)]
    if words:
        raise ValueError("rewrite added unexpected arguments")


def validate_response(layer: str, raw: str, request: dict, expected: str) -> str:
    """Reject fail-open hooks and protocol errors masquerading as fast rewrites."""
    value = json.loads(raw)
    original = request["input"]["arguments"]
    if layer == "hook":
        if expected == "passthrough":
            if value != {}:
                raise ValueError(f"expected a skipped hook, received {value!r}")
            return original["command"]
        envelope = value["hookSpecificOutput"]
        if envelope["hookEventName"] != "PreToolUse":
            raise ValueError("wrong hook event")
        arguments = envelope["updatedInput"]
        if envelope["tool_input"] != {"command": arguments["command"]}:
            raise ValueError("host command fields disagree")
    else:
        if value.get("protocol_version") != 2 or value.get("operation") != "pre_tool":
            raise ValueError("wrong response protocol or operation")
        result = value["result"]
        optimization = "rtk" if expected == "replace_arguments" else "none"
        if (
            result["action"] != expected
            or result["output_optimization"] != optimization
        ):
            raise ValueError(f"expected {expected}/{optimization}, received {result!r}")
        arguments = result["arguments"]
    if {k: v for k, v in arguments.items() if k != "command"} != {
        k: v for k, v in original.items() if k != "command"
    }:
        raise ValueError("non-command arguments changed")
    command = arguments["command"]
    if not isinstance(command, str):
        raise ValueError("command is not a string")
    if expected == "replace_arguments":
        try:
            validate_rewrite(command, original["command"])
        except ValueError as exc:
            raise ValueError(
                f"{layer} rewrite of {original['command']!r}: {exc}"
            ) from exc
    elif arguments != original:
        raise ValueError("passthrough changed the original arguments")
    return command


def shell_path_forms(path: Path) -> list[str]:
    # Core quotes more characters (e.g. '+') and escapes apostrophes differently
    # from shlex. Replace only these known paths, leaving shell syntax intact.
    value = str(path)
    core_quoted = "'" + value.replace("'", "'\\''") + "'"
    return sorted({core_quoted, shlex.quote(value)}, key=len, reverse=True)


def normalize_command(command: str, plugin: Path, state: Path) -> str:
    # v0.9.1 launches a standalone RTK; current versions use the same command
    # through `tokenless rtk`. Preserve its arguments when comparing versions.
    for path, suffix in (
        (plugin / "bin/tokenless", " rtk "),
        (plugin / "bin/rtk", " "),
    ):
        for quoted in shell_path_forms(path):
            command = command.replace(quoted + suffix, "<rtk> ")
    paths = ((plugin / "bin/tokenless", "<tokenless>"), (state, "<state>"))
    for path, replacement in paths:
        for quoted in shell_path_forms(path):
            command = command.replace(quoted, replacement)
    return re.sub(
        r"TOKENLESS_RTK_RUN_ID=[0-9a-f]{32}", "TOKENLESS_RTK_RUN_ID=<run>", command
    )


def version_contract(plugin: Path, version: str) -> tuple[list[str], dict[str, str]]:
    """Keep the known v0.9.1 grep policy distinct from current native passthrough."""
    actions = {name: action for name, (_, action) in CASES.items()}
    if version == "tokenless 0.9.1":
        actions["native_grep"] = "replace_arguments"
        return [str(plugin / "bin/rtk")], actions
    return [str(plugin / "bin/tokenless"), "rtk"], actions


def summarize(values: list[float]) -> dict:
    ordered = sorted(values)
    return {
        "n": len(values),
        "median_ms": statistics.median(values),
        "mean_ms": statistics.mean(values),
        "p90_ms": ordered[math.ceil(len(values) * 0.90) - 1],
        "p95_ms": ordered[math.ceil(len(values) * 0.95) - 1],
        "min_ms": ordered[0],
        "max_ms": ordered[-1],
    }


def run_process(
    args: list[str], data: str, env: dict, cwd: Path
) -> tuple[float, subprocess.CompletedProcess]:
    start = time.perf_counter_ns()
    result = subprocess.run(
        args, input=data, capture_output=True, text=True, env=env, cwd=cwd, timeout=12
    )
    elapsed = (time.perf_counter_ns() - start) / 1_000_000
    return elapsed, result


def _update_sha256(digest, path: Path) -> None:
    with path.open("rb") as handle:
        while chunk := handle.read(_SHA256_CHUNK_SIZE):
            digest.update(chunk)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    _update_sha256(digest, path)
    return digest.hexdigest()


def fingerprint(plugin: Path) -> dict:
    binary = plugin / "bin/tokenless"
    files = sorted(
        p
        for p in plugin.rglob("*")
        if p.is_file()
        and p.suffix in {".py", ".sh", ".json"}
        and "__pycache__" not in p.parts
    )
    digest = hashlib.sha256()
    for path in files:
        digest.update(str(path.relative_to(plugin)).encode() + b"\0")
        _update_sha256(digest, path)
    result = {
        "plugin": str(plugin),
        "binary_sha256": _sha256_file(binary),
        "adapter_sha256": digest.hexdigest(),
    }
    build = plugin / "build.json"
    if build.is_file():
        result["build"] = json.loads(build.read_text())
    return result


def benchmark(
    variants: dict[str, Path], cwd: Path, samples: int, warmup: int, seed: int
) -> dict:
    # Child processes resolve relative PATH entries from the benchmark cwd.
    inherited_path = os.pathsep.join(
        str(cwd / directory) for directory in os.get_exec_path()
    )
    # The shared launcher calls dirname and the macOS launcher calls uname.
    hook_programs = {
        name: shutil.which(name, path=inherited_path)
        for name in ("bash", "python3", "dirname", "uname")
    }
    for name in ("bash", "python3"):
        if hook_programs[name] is None:
            raise ValueError(f"the Hook benchmark requires {name} on PATH")

    variant_paths = {}
    for label, plugin in variants.items():
        variant_path = os.pathsep.join((str(plugin / "bin"), inherited_path))
        for name, program in hook_programs.items():
            selected = shutil.which(name, path=variant_path)
            if selected != program:
                raise ValueError(
                    f"{label}: staged bin selects {name} at {selected}, expected {program}"
                )
        variant_paths[label] = variant_path

    report = {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": sys.version,
        "hook_python": hook_programs["python3"],
        "cwd": str(cwd),
        "samples": samples,
        "warmup": warmup,
        "seed": seed,
        "cases": {name: {"command": cmd} for name, (cmd, _) in CASES.items()},
        "variants": {},
    }
    # All writes go to private, initially empty databases. Config and project
    # rules remain the caller's; unexpected rewrites/denials invalidate the run.
    with tempfile.TemporaryDirectory(prefix="tokenless-rewrite-bench-") as temp:
        temp_root = Path(temp).resolve()
        contexts = {}
        jobs = []
        timings = {}
        canonical = {}
        for label, plugin in variants.items():
            state = temp_root / label
            state.mkdir()
            env = {
                **os.environ,
                "QODER_PLUGIN_ROOT": str(plugin),
                "PATH": variant_paths[label],
                "TOKENLESS_DATA_DIR": str(state),
                "TOKENLESS_STATS_DB": str(state / "stats.db"),
                "TOKENLESS_STASH_DB": str(state / "stash.db"),
                "TOKENLESS_STATS_ENABLED": "1",
                "TOKENLESS_SLS_ENABLED": "0",
                "TOKENLESS_COMPRESSION_ENABLED": "1",
            }
            for name in ("DATA_DIR", "STATS_DB", "STASH_DB"):
                env.pop(f"DSH_TOKENLESS_{name}", None)
            metadata = fingerprint(plugin)
            _, result = run_process(
                [str(plugin / "bin/tokenless"), "--version"], "", env, cwd
            )
            if result.returncode or result.stderr:
                raise ValueError(f"{label} version: {result.stderr or result.stdout}")
            metadata["version"] = result.stdout.strip()
            rtk, actions = version_contract(plugin, metadata["version"])
            _, result = run_process([*rtk, "--version"], "", env, cwd)
            if result.returncode or result.stderr:
                raise ValueError(
                    f"{label} rtk_version: {result.stderr or result.stdout}"
                )
            metadata["rtk_version"] = result.stdout.strip()
            metadata["rtk_command"] = rtk
            metadata["rtk_binary_sha256"] = _sha256_file(Path(rtk[0]))
            metadata["expected_actions"] = actions
            metadata["normalized_commands"] = {}
            contexts[label] = (plugin, state, env, rtk, actions)
            report["variants"][label] = metadata
            for name, action in actions.items():
                layers = ["hook", "pre_tool"]
                if action == "replace_arguments":
                    layers.append("rtk_cli")
                for layer in layers:
                    job = (label, name, layer)
                    jobs.append(job)
                    timings[job] = []

        rng = random.Random(seed)
        for iteration in range(warmup + samples):
            rng.shuffle(jobs)
            for label, name, layer in jobs:
                plugin, state, env, rtk, actions = contexts[label]
                command, _ = CASES[name]
                expected = actions[name]
                # Reuse one ID per case/layer, as the original benchmark did;
                # database cardinality and hook-state scan costs stay constant.
                request = pre_tool_request(command, f"{name}-{layer}")
                binary = str(plugin / "bin/tokenless")
                if layer == "hook":
                    args = [
                        "bash",
                        str(plugin / "hooks/run-hook.sh"),
                        "rewrite_hook.py",
                        "--agent-id",
                        "qwenwork",
                    ]
                    data = json.dumps(hook_payload(request, cwd))
                elif layer == "pre_tool":
                    args, data = [binary, "compress"], json.dumps(request)
                else:
                    args, data = [*rtk, "rewrite", command], ""
                elapsed, result = run_process(args, data, env, cwd)
                allowed_codes = (0, 3) if layer == "rtk_cli" else (0,)
                if result.returncode not in allowed_codes or result.stderr:
                    raise ValueError(
                        f"{label}/{name}/{layer}: "
                        f"exit {result.returncode}: {result.stderr}"
                    )
                try:
                    if layer == "rtk_cli":
                        rewritten = result.stdout.strip()
                        validate_rewrite(rewritten, command)
                    else:
                        rewritten = validate_response(
                            layer, result.stdout, request, expected
                        )
                except ValueError as exc:
                    raise ValueError(f"{label}/{name}/{layer}: {exc}") from exc
                if layer != "rtk_cli":
                    rewritten = normalize_command(rewritten, plugin, state)
                    # The correlation IDs differ only by entrypoint; compare
                    # the actual rewritten command across layers and builds.
                    rewritten = rewritten.replace(f"{name}-{layer}", f"{name}-<layer>")
                # A policy change (e.g. grep becoming native) is a separate
                # behavior, not an equivalent rewrite becoming faster.
                key = (name, expected, "rtk_cli" if layer == "rtk_cli" else "pre_tool")
                previous = canonical.setdefault(key, rewritten)
                if previous != rewritten:
                    raise ValueError(
                        f"{label}/{name}/{layer}: "
                        "rewrite differs from the comparison baseline"
                    )
                report["variants"][label]["normalized_commands"][
                    f"{name}/{layer}"
                ] = rewritten
                if iteration >= warmup:
                    timings[(label, name, layer)].append(elapsed)
            if (iteration + 1) % 5 == 0:
                print(
                    f"Completed {iteration + 1}/{warmup + samples} rounds",
                    file=sys.stderr,
                )
        for label in variants:
            report["variants"][label]["measurements"] = {
                f"{name}/{layer}": {**summarize(values), "samples_ms": values}
                for (variant, name, layer), values in timings.items()
                if variant == label
            }
    return report


def resolve_argument_path(parser: argparse.ArgumentParser, path: Path, label: str) -> Path:
    try:
        return path.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        parser.error(f"{label} is not resolvable: {error}")


def prepare_parents(output: Path, created: list[Path]) -> None:
    missing = []
    for parent in output.parents:
        if parent.is_dir():
            break
        missing.append(parent)
    for parent in reversed(missing):
        try:
            parent.mkdir()
        except FileExistsError:
            # A peer can win mkdir and then remove the directory. Let stat
            # propagate ENOENT so the caller restarts from a fresh scan.
            if not stat.S_ISDIR(parent.stat().st_mode):
                raise NotADirectoryError(f"--output parent is not a directory: {parent}")
        else:
            created.append(parent)


def writable_report_mode(output: Path) -> int | None:
    """Check a resolved destination without following a newly swapped link."""
    try:
        mode = output.lstat().st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISDIR(mode):
        raise IsADirectoryError(f"--output is a directory: {output}")
    if not stat.S_ISREG(mode):
        raise OSError(f"--output is not a regular file: {output}")
    if not os.access(output, os.W_OK):
        raise PermissionError(f"--output is not writable: {output}")
    return stat.S_IMODE(mode)


def prepare_output(output: Path, created: list[Path], temporary: Path | None = None):
    """Check the destination before timing or open its sibling for publication."""
    for attempt in range(PARENT_ATTEMPTS):
        try:
            prepare_parents(output, created)
            if temporary is not None:
                # Once open, the temporary file prevents a peer's rmdir.
                return temporary.open("x", encoding="utf-8")

            if writable_report_mode(output) is not None:
                return
            # access() hides ENOENT. Rescan even if a peer has already
            # recreated the parent by the time we see the failed check.
            if os.access(output.parent, os.W_OK | os.X_OK):
                return
        except FileNotFoundError:
            # Bound retries if a directory is continually removed.
            if attempt == PARENT_ATTEMPTS - 1:
                raise
    raise PermissionError(f"--output parent is not writable: {output.parent}")


def write_report(output: Path, report: dict, created: list[Path]) -> None:
    """Prefer atomic replacement where directory permissions allow it."""
    data = json.dumps(report, indent=2) + "\n"
    if writable_report_mode(output) is not None:
        if not os.access(output.parent, os.W_OK):
            # The file may be writable even when we cannot create a sibling.
            output.write_text(data, encoding="utf-8")
            return
        stream = tempfile.NamedTemporaryFile(
            dir=output.parent, mode="w", encoding="utf-8", delete=False
        )
        temporary = Path(stream.name)
    else:
        # Exclusive creation applies the process umask to the normal file mode.
        temporary = output.parent / f".{uuid.uuid4().hex}.tmp"
        stream = prepare_output(output, created, temporary)
    try:
        with stream:
            stream.write(data)
        # Rename only requires directory permissions. Check the report itself
        # again in case it appeared or changed while writing the sibling.
        mode = writable_report_mode(output)
        if mode is not None:
            temporary.chmod(mode)
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--variant", action="append", required=True, metavar="LABEL=PLUGIN_ROOT"
    )
    parser.add_argument("--cwd", type=Path, default=Path.cwd())
    parser.add_argument("--samples", type=int, default=30)
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.samples < 1 or args.warmup < 0:
        parser.error("samples must be positive and warmup non-negative")
    variants = {}
    for value in args.variant:
        label, separator, directory = value.partition("=")
        if (
            not separator
            or not re.fullmatch(r"[A-Za-z0-9_-]+", label)
            or label in variants
        ):
            parser.error("variants require unique LABEL=PLUGIN_ROOT entries")
        if not directory.strip():
            parser.error(f"variant {label!r} requires a non-empty plugin root")
        root = resolve_argument_path(parser, Path(directory), f"variant {label!r} plugin root")
        required = (
            "bin/tokenless",
            "hooks/run-hook.sh",
            "hooks/shared/rewrite_hook.py",
        )
        for name in required:
            if not (root / name).is_file():
                parser.error(f"missing plugin resource: {root / name}")
        variants[label] = root
    cwd = resolve_argument_path(parser, args.cwd, "--cwd")
    created = []
    try:
        try:
            output = args.output.resolve()
            prepare_output(output, created)
        except (OSError, RuntimeError) as error:
            parser.error(f"cannot prepare --output {args.output}: {error}")

        report = benchmark(variants, cwd, args.samples, args.warmup, args.seed)
        try:
            # A link may have appeared or changed targets during sampling.
            output = args.output.resolve()
            if args.output.is_symlink():
                # Writing through a link cannot create its target's parents.
                output.parent.stat()
            write_report(output, report, created)
            created.clear()
        except (OSError, RuntimeError) as error:
            raise SystemExit(f"cannot write --output {args.output}: {error}") from error
    finally:
        # Only remove empty directories created by this invocation.
        for parent in reversed(created):
            with suppress(OSError):
                parent.rmdir()

    print("variant\tcase/layer\tmedian_ms\tp90_ms")
    for label, variant in report["variants"].items():
        for name, result in variant["measurements"].items():
            print(f"{label}\t{name}\t{result['median_ms']:.2f}\t{result['p90_ms']:.2f}")


if __name__ == "__main__":
    main()
