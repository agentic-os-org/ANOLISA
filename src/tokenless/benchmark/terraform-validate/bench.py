"""Measure diagnostic retention and output size for Terraform validate."""

import argparse
import json
import os
import re
import subprocess
from collections import Counter
from itertools import dropwhile
from pathlib import Path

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
DIAGNOSTIC_HEADER = re.compile(r"^(Error|Warning): ([^\r\n]+)", re.MULTILINE)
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


def emitted_text(process: subprocess.CompletedProcess[str]) -> str:
    return process.stdout + process.stderr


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

    text = text.replace("\r\n", "\n")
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


def evaluate_case(
    name: str,
    files: dict[str, str],
    terraform: Path,
    tokenless: Path,
    report_dir: Path,
    env: dict[str, str],
    encoder: tiktoken.Encoding,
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
    diagnostics = json.loads(structured.stdout)["diagnostics"]
    raw = emitted_text(native)
    if (
        native.returncode != (0 if name == "valid" else 1)
        or structured.returncode != native.returncode
        or bool(diagnostics) != (name != "valid")
        or diagnostic_retention(raw, diagnostics) != len(diagnostics)
    ):
        raise RuntimeError(
            f"Native text could not be verified against Terraform JSON for {name}"
        )

    # RTK's ordinary entry point locates the Terraform CLI by its command name.
    wrapped = run(
        [str(tokenless), "rtk", "terraform", "validate", "-no-color"], case_dir, env
    )
    request = {
        "protocol_version": 2,
        "operation": "post_tool",
        "attribution": {
            "agent_id": "terraform-validate-bench",
            "session_id": "tool-output",
            "tool_use_id": name,
        },
        "input": {
            "result_kind": "tool",
            "tool_name": "Bash",
            "content": raw,
            "status": "success" if native.returncode == 0 else "error",
            "content_origin": "command_output",
            "command": "terraform validate -no-color",
            "exit_code": native.returncode,
            "output_optimization": "none",
            "capabilities": {
                "replace_output": True,
                "replace_with_text": True,
                "recovery": {"kind": "none"},
            },
        },
    }
    post_process = run([str(tokenless), "compress"], case_dir, env, request)
    if post_process.returncode != 0:
        raise RuntimeError(f"Tokenless PostTool failed for {name}: {emitted_text(post_process)}")
    post = json.loads(post_process.stdout)["result"]

    (case_dir / "diagnostics.json").write_text(structured.stdout, encoding="utf-8")
    views = {
        "native": (raw, native.returncode),
        "rtk": (emitted_text(wrapped), wrapped.returncode),
        "post_tool": (post["output"], post.get("exit_code")),
    }
    outputs = {}
    for view, (text, exit_code) in views.items():
        (case_dir / f"{view}.txt").write_text(text, encoding="utf-8", newline="\n")
        retained = diagnostic_retention(text, diagnostics)
        outputs[view] = {
            "exit_code": exit_code,
            "tokens": len(encoder.encode_ordinary(text)),
            "retained_diagnostics": retained,
            "comparable": retained == len(diagnostics)
            and (exit_code is None or exit_code == native.returncode),
        }

    return {
        "case": name,
        "diagnostic_count": len(diagnostics),
        "distinct_explanations": len({
            (item["severity"], item["summary"], item["detail"])
            for item in diagnostics
        }),
        "post_tool_input_exit_code": native.returncode,
        "post_tool_disposition": post["disposition"],
        "post_tool_operations": post.get("applied_operations", []),
        "outputs": outputs,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--terraform", required=True, type=Path)
    parser.add_argument("--tokenless", required=True, type=Path)
    parser.add_argument("--report-dir", required=True, type=Path)
    args = parser.parse_args()
    terraform = args.terraform.absolute()
    tokenless = args.tokenless.resolve(strict=True)
    report_dir = args.report_dir.resolve()
    if not terraform.is_file() or terraform.name.lower() not in {
        "terraform", "terraform.exe"
    }:
        parser.error("--terraform must point to an executable named terraform")
    encoder = tiktoken.get_encoding("o200k_base")
    report_dir.mkdir(parents=True)
    cli_config = report_dir / "terraform.rc"
    cli_config.touch()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("TF_", "TOKENLESS_", "DSH_TOKENLESS_"))
    }
    env.update(
        PATH=str(terraform.parent) + os.pathsep + env.get("PATH", ""),
        TF_IN_AUTOMATION="1",
        TF_CLI_CONFIG_FILE=str(cli_config),
        CHECKPOINT_DISABLE="1",
        TOKENLESS_DATA_DIR=str(report_dir / "tokenless-state"),
    )
    terraform_version = run([str(terraform), "version", "-json"], report_dir, env)
    report = {
        "terraform": json.loads(terraform_version.stdout)["terraform_version"],
        "tokenless": run([str(tokenless), "--version"], report_dir, env).stdout.strip(),
        "tokenizer": encoder.name,
        "cases": [
            evaluate_case(
                name, files, terraform, tokenless, report_dir, env, encoder
            )
            for name, files in CASES.items()
        ],
    }
    serialized = json.dumps(report, indent=2)
    (report_dir / "report.json").write_text(serialized + "\n", encoding="utf-8")
    print(serialized)


if __name__ == "__main__":
    main()
