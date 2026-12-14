"""Measure diagnostic retention and output size for Terraform validate."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from collections import Counter
from itertools import dropwhile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import tiktoken


CASES = {
    "valid": {"main.tf": 'output "region" { value = "west" }\n'},
    "small_failure": {"main.tf": 'output "region" { value = var.region }\n'},
    "mixed_failures": {
        "network.tf": "\n".join(
            f'output "subnet_{i}" {{ value = var.subnet_cidr }}' for i in range(12)
        ) + "\n",
        "service.tf": "\n".join(
            f'output "service_{i}" {{ value = local.service_name }}' for i in range(6)
        ) + "\n",
    },
}
# Plain Terraform diagnostics require -no-color; the boxed form prefixes each line.
DIAGNOSTIC_HEADER = re.compile(r"^(Error|Warning): ([^\r\n]+)", re.MULTILINE)
VALIDATE_COMMAND = "terraform validate -no-color"
WINDOWS_EXE_SUFFIX = ".exe"
SOURCE_LOCATION = re.compile(
    r"(?:[ \t]*\n)+(?:[ \t]+with [^\n]+,\n)?"
    r"[ \t]+on (.+?) line (\d+)(?:, in [^\n]+)?:[ \t]*$",
    re.MULTILINE,
)
SOURCE_EXCERPT_LINE = re.compile(
    r"[ \t]*(?:\d+:.*|[├│].*|\(source code not available\))"
)


def run(
    command: list[str], cwd: Path, env: dict[str, str], request: dict | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=cwd,
        env=env,
        input=json.dumps(request) if request is not None else None,
        capture_output=True,
        encoding="utf-8",
        timeout=45,
    )


def normalized_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def emitted_text(process: subprocess.CompletedProcess[str]) -> str:
    return normalized_text(process.stdout + process.stderr)


def check_rtk_profile(tokenless: Path, cwd: Path, env: dict[str, str]) -> None:
    # On Windows the OS can supply a config directory independently of HOME.
    result = run([str(tokenless), "rtk", "config"], cwd, env)
    header = result.stdout.partition("\n")[0]
    config = Path(header.removeprefix("Config: "))
    if (
        result.returncode
        or not header.startswith("Config: ")
        or not config.is_absolute()
        or config.name != "config.toml"
    ):
        raise RuntimeError("Cannot verify the embedded RTK configuration directory")
    if config.exists() or config.with_name("filters.toml").exists():
        raise RuntimeError("Run the benchmark with a clean RTK profile")


def rtk_executable(terraform: Path, profile: Path) -> Path:
    # RTK matches the basename before resolving the executable. Its Terraform
    # filters require exactly "terraform", even when the file has an .exe suffix.
    if os.name == "nt":
        command = terraform.with_name("terraform")
        executable = command.with_suffix(WINDOWS_EXE_SUFFIX)
        if command.exists() or not executable.samefile(terraform):
            raise ValueError("expected an unambiguous terraform.exe")
        # The which resolver corrects casing to the first matching entry.
        # In a case-sensitive directory that entry may be a different file.
        for entry in terraform.parent.iterdir():
            if entry.name.lower() == executable.name and not entry.samefile(terraform):
                raise ValueError("ambiguous terraform.exe case variants")
    elif terraform.name == "terraform":
        command = terraform
    else:
        command = profile / "terraform"
        command.symlink_to(terraform)

    # RTK converts argv to UTF-8 lossily. A replacement character could select
    # another executable even when the supplied path is absolute.
    if os.fsencode(command).decode("utf-8", "replace") != str(command):
        raise ValueError("the RTK executable path must round-trip through UTF-8")
    return command


def diagnostic_retention(text: str, diagnostics: list[dict]) -> int:
    expected = Counter()
    for diagnostic in diagnostics:
        location = diagnostic.get("range") or {}
        key = (
            diagnostic["severity"],
            diagnostic["summary"],
            location.get("filename"),
            location.get("start", {}).get("line"),
            " ".join(diagnostic["detail"].split()),
        )
        expected[key] += 1

    text = normalized_text(text)
    matched = 0
    headers = list(DIAGNOSTIC_HEADER.finditer(text))
    for index, header in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        block = text[header.end() : end]
        filename: str | None = None
        line: int | None = None
        if location_match := SOURCE_LOCATION.match(block):
            filename, line = location_match[1], int(location_match[2])
            snippet_and_detail = block[location_match.end() :].removeprefix("\n")
            # Terraform prints source and evaluated values before the explanation.
            block = "\n".join(
                dropwhile(SOURCE_EXCERPT_LINE.fullmatch, snippet_and_detail.split("\n"))
            )
        normalized = " ".join(block.split())
        for key, count in expected.items():
            if (
                count
                and key[:4] == (header[1].lower(), header[2], filename, line)
                and key[4] in normalized
            ):
                expected[key] -= 1
                matched += 1
                break
    return matched


def post_tool(
    tokenless: Path,
    case_dir: Path,
    env: dict[str, str],
    text: str,
    exit_code: int,
    optimization: str,
    recovery: str,
) -> tuple[str, dict]:
    request = {
        "protocol_version": 2,
        "operation": "post_tool",
        "attribution": {
            "agent_id": "terraform-validate-bench",
            "session_id": "tool-output",
            "tool_use_id": f"{case_dir.name}-{optimization}",
        },
        "input": {
            "result_kind": "tool",
            "tool_name": "Bash",
            "content": text,
            "status": "success" if exit_code == 0 else "error",
            "content_origin": "command_output",
            "command": VALIDATE_COMMAND,
            "exit_code": exit_code,
            "output_optimization": optimization,
            "capabilities": {
                "replace_output": True,
                "replace_with_text": True,
                "recovery": {"kind": recovery},
            },
        },
    }
    response = run([str(tokenless), "compress"], case_dir, env, request)
    if response.returncode != 0:
        raise RuntimeError(
            f"Tokenless PostTool failed for {case_dir.name} ({optimization}): "
            f"{emitted_text(response)}"
        )
    post = json.loads(response.stdout)["result"]
    measured = {
        "input_exit_code": exit_code,
        "disposition": post["disposition"],
        "recoverability": post["recoverability"],
        "applied_operations": post["applied_operations"],
        "before_tokens": post["before_tokens"],
        "after_tokens": post["after_tokens"],
        "tokenizer_id": post["tokenizer_id"],
    }
    return normalized_text(post["output"]), measured


def evaluate_case(
    name: str,
    files: dict[str, str],
    terraform: Path,
    rtk_terraform: Path,
    tokenless: Path,
    report_dir: Path,
    env: dict[str, str],
    encoder: tiktoken.Encoding,
    recovery: str,
) -> dict:
    case_dir = report_dir / name
    case_dir.mkdir()
    for filename, content in files.items():
        (case_dir / filename).write_text(content, encoding="utf-8", newline="\n")
    init = run(
        [str(terraform), "init", "-backend=false", "-input=false", "-no-color"],
        case_dir,
        env,
    )
    if init.returncode != 0:
        raise RuntimeError(f"terraform init failed for {name}: {emitted_text(init)}")

    native = run([str(terraform), "validate", "-no-color"], case_dir, env)
    structured = run([str(terraform), "validate", "-json"], case_dir, env)
    if (
        native.returncode != (0 if name == "valid" else 1)
        or structured.returncode != native.returncode
    ):
        raise RuntimeError(
            f"Unexpected Terraform validate exit codes for {name}: "
            f"text={native.returncode}, json={structured.returncode}; "
            f"{emitted_text(structured)}"
        )
    try:
        diagnostics = json.loads(structured.stdout)["diagnostics"]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise RuntimeError(f"Invalid Terraform diagnostic JSON for {name}") from error
    if not isinstance(diagnostics, list):
        raise RuntimeError(f"Invalid Terraform diagnostic list for {name}")
    if any(diagnostic["severity"] == "warning" for diagnostic in diagnostics):
        # The plain view can consolidate duplicate warnings while JSON lists them all.
        raise RuntimeError(f"Terraform warning consolidation is unsupported for {name}")
    raw = emitted_text(native)
    if (
        bool(diagnostics) != (name != "valid")
        or diagnostic_retention(raw, diagnostics) != len(diagnostics)
    ):
        raise RuntimeError(
            f"Native text could not be verified against Terraform JSON for {name}"
        )

    # RTK matches built-in TOML filters by basename even for absolute paths.
    wrapped = run(
        [str(tokenless), "rtk", str(rtk_terraform), "validate", "-no-color"], case_dir, env
    )
    rtk_text = emitted_text(wrapped)
    routed_text, routed = post_tool(
        tokenless, case_dir, env, rtk_text, wrapped.returncode, "rtk", recovery
    )
    post_text, post = post_tool(
        tokenless, case_dir, env, raw, native.returncode, "none", recovery
    )
    # Core records unchanged output from a failed command as tool_error.
    routed_disposition = routed["disposition"]
    unchanged_disposition = routed_disposition == "passthrough" or (
        wrapped.returncode != 0 and routed_disposition == "tool_error"
    )
    routed["passed_through_rtk"] = routed_text == rtk_text and unchanged_disposition

    (case_dir / "diagnostics.json").write_text(
        normalized_text(structured.stdout), encoding="utf-8", newline="\n"
    )
    rtk_exit_matches = wrapped.returncode == native.returncode
    views = {
        "native": (raw, {"exit_code": native.returncode}, True),
        "rtk": (rtk_text, {"exit_code": wrapped.returncode}, rtk_exit_matches),
        "post_tool_rtk": (
            routed_text, routed, rtk_exit_matches and routed["passed_through_rtk"]
        ),
        "post_tool_native": (post_text, post, True),
    }
    outputs = {}
    for view, (text, metadata, route_matches) in views.items():
        (case_dir / f"{view}.txt").write_text(text, encoding="utf-8", newline="\n")
        retained = diagnostic_retention(text, diagnostics)
        outputs[view] = {
            **metadata,
            "tokens": len(encoder.encode_ordinary(text)),
            "retained_diagnostics": retained,
            "comparable": route_matches and retained == len(diagnostics),
        }

    return {
        "case": name,
        "diagnostic_count": len(diagnostics),
        "distinct_explanations": len({
            (item["severity"], item["summary"], item["detail"])
            for item in diagnostics
        }),
        "outputs": outputs,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--terraform", required=True, type=Path)
    parser.add_argument("--tokenless", required=True, type=Path)
    parser.add_argument("--report-dir", required=True, type=Path)
    parser.add_argument("--recovery", choices=("shell", "none"), default="shell")
    parser.add_argument("--fail-on-incomparable", action="store_true")
    args = parser.parse_args(argv)
    # Keep the symlink's command name for RTK filter matching.
    terraform = args.terraform.absolute()
    tokenless = args.tokenless.resolve()
    report_dir = args.report_dir.resolve()
    if (
        terraform.name.lower() not in {"terraform", "terraform.exe"}
        or not terraform.is_file()
        or not os.access(terraform, os.X_OK)
    ):
        parser.error("--terraform must point to an executable named terraform")
    if not tokenless.is_file() or not os.access(tokenless, os.X_OK):
        parser.error("--tokenless must point to an executable file")
    if report_dir.exists() and (not report_dir.is_dir() or any(report_dir.iterdir())):
        parser.error("--report-dir must be a new or empty directory")

    import tiktoken

    encoder = tiktoken.get_encoding("o200k_base")
    report_dir.mkdir(parents=True, exist_ok=True)
    cli_config = report_dir / "terraform.rc"
    try:
        cli_config.touch(exist_ok=False)
    except FileExistsError:
        parser.error("--report-dir is already in use")
    profile = report_dir / "profile"
    profile.mkdir()
    try:
        rtk_terraform = rtk_executable(terraform, profile)
    except (OSError, ValueError) as exc:
        parser.error(f"--terraform cannot be selected reliably by RTK: {exc}")
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("TF_", "RTK_", "TOKENLESS_", "DSH_TOKENLESS_"))
    }
    env.update(
        HOME=str(profile),
        XDG_CONFIG_HOME=str(profile / ".config"),
        XDG_DATA_HOME=str(profile / ".local" / "share"),
        TF_IN_AUTOMATION="1",
        TF_CLI_CONFIG_FILE=str(cli_config),
        CHECKPOINT_DISABLE="1",
        TOKENLESS_DATA_DIR=str(report_dir / "tokenless-state"),
    )
    if os.name == "nt":
        # Only the supplied .exe may satisfy the absolute, extensionless name.
        env["PATHEXT"] = WINDOWS_EXE_SUFFIX
    terraform_version = run([str(terraform), "version", "-json"], report_dir, env)
    tokenless_version = run([str(tokenless), "--version"], report_dir, env)
    if terraform_version.returncode != 0 or tokenless_version.returncode != 0:
        raise RuntimeError("Unable to determine Terraform or Tokenless version")
    check_rtk_profile(tokenless, report_dir, env)
    cases = [
        evaluate_case(
            name, files, terraform, rtk_terraform, tokenless, report_dir, env,
            encoder, args.recovery,
        )
        for name, files in CASES.items()
    ]
    incomparable = [
        {"case": case["case"], "path": path}
        for case in cases
        for path, output in case["outputs"].items()
        if not output["comparable"]
    ]
    report = {
        "terraform": json.loads(terraform_version.stdout)["terraform_version"],
        "tokenless": tokenless_version.stdout.strip(),
        "rtk_profile": "built-in",
        "tokenizer": encoder.name,
        "post_tool_recovery": args.recovery,
        "post_tool_routes": {
            "post_tool_native": {
                "cloud_net_modes": ["pretool_rtk", "posttool_native"],
                "output_optimization": "none",
                "prospective": False,
            },
            "post_tool_rtk": {
                "cloud_net_modes": [],
                "output_optimization": "rtk",
                "prospective": True,
            },
        },
        "summary": {"comparable": not incomparable, "incomparable": incomparable},
        "cases": cases,
    }
    serialized = json.dumps(report, indent=2)
    (report_dir / "report.json").write_text(serialized + "\n", encoding="utf-8")
    print(serialized)
    return int(args.fail_on_incomparable and bool(incomparable))


if __name__ == "__main__":
    raise SystemExit(main())
