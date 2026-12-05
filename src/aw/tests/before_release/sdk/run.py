"""Run selected SDK cases in disposable containers on a Docker runner."""

import argparse
import json
import os
import signal
import subprocess
import urllib.request
import uuid
from pathlib import Path

import cold_start
from verify import EXPECTED, TOOLS, checked_payload

HERE = Path(__file__).resolve().parent
AW = HERE.parents[2]
IMAGE_ID = "sha256:3da8baa3c0963f1feda3a604139fee84fca783d34cf42d98afd2edf5d1eceecd"


def docker(*args, data=None, timeout=60):
    return (
        subprocess.run(
            ["docker", *args],
            input=data or b"",
            stdout=subprocess.PIPE,
            check=True,
            timeout=timeout,
        )
        .stdout.decode()
        .strip()
    )


def run_case(name, case, candidate, login):
    online = name == "qoder"
    if online and not login:
        raise ValueError("QODER_PERSONAL_ACCESS_TOKEN is required for Qoder")
    container = "aw-before-" + uuid.uuid4().hex
    try:
        docker(
            "create",
            "--pull=never",
            "--platform",
            "linux/amd64",
            "--init",
            *(
                ["--cpus=1", "--memory=2g", "--memory-swap=2g"]
                if case in ("native", "aw")
                else []
            ),
            "-i",
            "--network",
            "bridge" if online else "none",
            "--name",
            container,
            IMAGE_ID,
            "bash",
            "/case/setup.sh",
            name,
            case,
        )
        docker("cp", str(HERE), container + ":/case")
        docker("cp", str(candidate), container + ":/candidate")
        for helper in (
            "test_codex_app_server.py",
            "test_codex_native.py",
            "codex_model.py",
        ):
            docker("cp", str(AW / "tests" / helper), container + ":/case/" + helper)
        if name == "qwenpaw":
            docker(
                "cp", str(AW / "crates/aw-cli/tests/fixtures"), container + ":/fixtures"
            )
        output = docker(
            "start",
            "-ai",
            container,
            data=login.encode() if online else None,
            timeout=260,
        )
        if not output:
            raise ValueError("Native driver returned no evidence")
        result = json.loads(output.splitlines()[-1])
        if case in ("native", "aw"):
            return result
        return checked_payload(name, case, result["consumer"], result["provider"])
    finally:
        docker("rm", "-f", container)


def token_plan(value, key):
    if value != EXPECTED["mask"]:
        raise ValueError("Only the exact synthetic masked result may be sent")
    body = {
        "model": "qwen3.8-flash",
        "enable_thinking": False,
        "messages": [
            {
                "role": "system",
                "content": "Repeat the user text exactly, without formatting.",
            },
            {"role": "user", "content": value},
        ],
    }
    request = urllib.request.Request(
        "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        reply = json.load(response)["choices"][0]["message"]["content"]
    if reply.strip() != value:
        raise ValueError("Token Plan did not reproduce the masked text")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument(
        "--framework", choices=["all", "offline", *TOOLS], default="all"
    )
    parser.add_argument(
        "--scenario", choices=["tool-after", "cold-start"], default="tool-after"
    )
    parser.add_argument("--pairs", type=int, choices=[1, 2, 4, 8], default=2)
    parser.add_argument("--output", type=Path, default=Path("cold-start.json"))
    parser.add_argument("--token-plan", action="store_true")
    args = parser.parse_args()
    login = os.environ.pop("QODER_PERSONAL_ACCESS_TOKEN", "")
    key = os.environ.pop("TOKEN_PLAN", "")
    if args.scenario == "cold-start" and args.token_plan:
        parser.error("Token Plan applies only to tool-after")
    if args.token_plan and args.framework == "qoder":
        parser.error(
            "Token Plan applies only to local frameworks. Qoder uses its own model."
        )
    if args.token_plan and not key:
        parser.error("Configure the TOKEN_PLAN Actions secret for online confirmation")
    if (
        docker(
            "image",
            "inspect",
            "-f",
            "{{.Id}} {{.Os}}/{{.Architecture}}",
            os.environ.get("AW_SDK_IMAGE", IMAGE_ID),
        )
        != IMAGE_ID + " linux/amd64"
    ):
        parser.error("Expected the pinned linux/amd64 SDK image")
    names = list(TOOLS)
    if args.framework == "offline":
        names.remove("qoder")
    elif args.framework != "all":
        names = [args.framework]

    def sample(name, case):
        return run_case(name, case, args.candidate.resolve(), login)

    if args.scenario == "cold-start":
        failed, rows = cold_start.measure(names, args.pairs, sample, args.output)
    else:
        failed, rows = masking(names, sample, args.token_plan, key)
    summary = "\n".join(rows) + "\n"
    print(summary)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a") as output:
            output.write(summary)
    return int(failed)


def masking(names, sample, online, key):
    failed = False
    rows = ["| Framework | Plain | Mask |", "|---|---|---|"]
    if online:
        rows = ["Mask includes Token Plan readback for local frameworks.", "", *rows]
    for name in names:
        statuses = []
        for case in EXPECTED:
            print(f"Running {name} {case}", flush=True)
            try:
                result = sample(name, case)
                if online and case == "mask" and name != "qoder":
                    token_plan(result, key)
                statuses.append("Pass")
            except (
                OSError,
                ValueError,
                KeyError,
                IndexError,
                TypeError,
                RuntimeError,
                subprocess.SubprocessError,
            ) as error:
                print(f"{name} {case} failed: {error}", flush=True)
                failed = True
                statuses.append("Fail")
        rows.append(f"| {name} | {' | '.join(statuses)} |")
    if "qoder" in names:
        rows.extend(
            ["", "Qoder checks the native tool result and the hosted model reply."]
        )
    return failed, rows


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    raise SystemExit(main())
