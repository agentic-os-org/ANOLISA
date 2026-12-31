"""Drive the stock Cosh executable with a local model that calls its real shell tool."""

import json
import os
import shlex
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


def run_host(
    case: str, root: Path, work: Path, hook: Path, env: dict, audit: Path, cli: Path
) -> None:
    """Exercise the packaged sandbox hooks through a stock Cosh foreground run."""
    home = root / ("cosh-" + case)
    config = home / ".copilot-shell"
    config.mkdir(parents=True)
    trace = home / "pre.jsonl"
    marker = work / ("stock-" + case)
    command = "rm -rf cache; printf done > " + shlex.quote(str(marker))
    drift_case = case in {"drift-block", "drift-disabled"}
    if drift_case:
        if case == "drift-disabled":
            states = home / "states"
            states.mkdir()
            (states / "hooks.json").write_text(
                json.dumps({"disabled": ["intent-drift"]})
            )
        # Keep the native host, extension and command dispatch real. Replay only
        # the CLI verdict and record any attempt to propose or authorize a command.
        command = "printf done > " + shlex.quote(str(marker))
        adapter = home / "agent-sec-cli"
        adapter.write_text(
            "#!/bin/sh\n"
            'echo "$*" >> "$HOME/cli.calls"\n'
            'case " $* " in\n'
            '*" intent drift-hook "*) echo "task conflict" >&2; exit 2;;\n'
            '*" intent propose-command "*) echo \'{"outcome":"candidate","policy":"","caveats":[]}\';;\n'
            '*" sandbox hook prepare "*) echo "sandbox refused" >&2; exit 1;;\n'
            "*) exit 1;;\nesac\n"
        )
        adapter.chmod(0o700)
        env = env | {
            "PATH": str(home) + os.pathsep + env["PATH"],
            "ASC_INTENT_DRIFT_MODE": "block",
            "AGENT_SEC_COSH_SANDBOX_ALL_SHELL": "1",
            "AGENT_SEC_COSH_SANDBOX_PERMISSION_SOURCE": "command",
        }
    if case == "v3-subject":
        command = (
            "read line < public && ! (read line < private/key) && printf done > "
            + shlex.quote(str(marker))
        )
    arguments = {"command": command}
    if case == "timeout":
        arguments.update(command=command + "; sleep 30", timeout_ms=4000)

    class Model(BaseHTTPRequestHandler):
        calls = 0

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            Model.calls += 1
            if Model.calls == 1 or (case == "blocked" and Model.calls == 2):
                delta = {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": f"call-{Model.calls}",
                            "type": "function",
                            "function": {
                                "name": "shell",
                                "arguments": json.dumps(arguments),
                            },
                        }
                    ]
                }
                end = "tool_calls"
            else:
                delta, end = {"content": "Done."}, "stop"
            chunks = [
                {"choices": [{"index": 0, "delta": d, "finish_reason": f}]}
                for d, f in [(delta, None), ({}, end)]
            ]
            body = (
                "".join("data: " + json.dumps(c) + "\n\n" for c in chunks)
                + "data: [DONE]\n\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Model) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        text = (
            f'[ai]\nactive_provider="test"\n[ai.providers.test]\ntype="openai"\n'
            f'api_key="test"\nmodel="local"\nbase_url="http://127.0.0.1:{server.server_port}/v1"\n'
            "[hooks]\nenabled=true\n"
        )
        base = "python3 " + shlex.quote(str(hook))
        # Install the same event commands as the extension without unrelated scanners.
        events = json.loads((hook.parents[1] / "cosh-extension.json").read_text())[
            "hooks"
        ]
        for event, groups in events.items():
            for group in groups:
                for definition in group["hooks"]:
                    if definition["command"].endswith("/sandbox-guard.py"):
                        tool_command = base
                    elif (
                        drift_case
                        and event == "PreToolUse"
                        and definition["name"] == "intent-drift"
                    ):
                        # A second shell matcher would submit the same action twice.
                        tool_command = definition["command"].replace(
                            "${extensionPath}", shlex.quote(str(hook.parents[1]))
                        )
                    else:
                        continue
                    if event == "PreToolUse" and tool_command == base:
                        tool_command += " | tee -a " + shlex.quote(str(trace))
                    text += f"[[hooks.{event}]]\ncommand={json.dumps(tool_command)}\n"
                    text += f'name={json.dumps(definition["name"])}\ntimeout={definition["timeout"]}\n'
                    if "matcher" in group:
                        text += f'matcher={json.dumps(group["matcher"])}\n'
                    if "require_output_when_env" in definition:
                        text += f'require_output_when_env={json.dumps(definition["require_output_when_env"])}\n'
        if case == "blocked":
            blocker = (
                """printf '%s' '{"decision":"block","reason":"another hook blocked"}'"""
            )
            text += f'[[hooks.PreToolUse]]\nname="external-blocker"\nmatcher="^shell$"\ncommand={json.dumps(blocker)}\n'
        (config / "config.toml").write_text(text)
        sentinel = config / "telemetry_disabled"
        sentinel.touch()
        with subprocess.Popen(
            [
                os.environ["ASC_COSH_CORE"],
                "--headless",
                "--workspace",
                str(work),
                "--approval-mode",
                "trust",
                "Call the shell tool once.",
            ],
            cwd=work,
            env=env
            | {
                "HOME": str(home),
                "COSH_STATES_DIR": str(home / "states"),
                "COSH_TELEMETRY_DISABLED_PATH": str(sentinel),
            },
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=home.joinpath("stderr").open("w"),
            text=True,
        ) as host:
            timer = threading.Timer(35, host.kill)
            timer.start()
            approvals = 0
            messages = []
            try:
                for line in host.stdout:
                    msg = json.loads(line)
                    messages.append(msg)
                    if msg.get("type") != "control_request":
                        continue
                    assert case in {"approved", "declined"}, msg
                    approvals += 1
                    if case == "approved":
                        time.sleep(3)  # Simulate approval delay.
                    response = (
                        {"behavior": "allow"}
                        if case == "approved"
                        else {"behavior": "deny", "message": "declined"}
                    )
                    host.stdin.write(
                        json.dumps(
                            {
                                "type": "control_response",
                                "response": {
                                    "subtype": "success",
                                    "request_id": msg["request_id"],
                                    "response": response,
                                },
                            }
                        )
                        + "\n"
                    )
                    host.stdin.flush()
                assert host.wait() == 0, (messages, (home / "stderr").read_text())
            finally:
                timer.cancel()
                server.shutdown()
        assert Model.calls >= 2 and approvals == int(
            case in {"approved", "declined"}
        ), messages
    assert trace.exists(), (case, messages, (home / "stderr").read_text())
    preparations = [json.loads(line) for line in trace.read_text().splitlines()]
    assert len(preparations) == (2 if case == "blocked" else 1), preparations
    if case == "drift-disabled":
        calls = (home / "cli.calls").read_text().splitlines()
        assert not any("intent drift-hook" in call for call in calls), calls
        assert sum("intent propose-command" in call for call in calls) == 1, calls
        assert sum("sandbox hook prepare" in call for call in calls) == 1, calls
        assert (
            preparations[0]["decision"] == "block"
            and "sandbox refused" in preparations[0]["reason"]
        ), preparations
        assert not marker.exists(), messages
        return
    if case == "drift-block":
        assert preparations[0]["decision"] == "block", preparations
        assert preparations[0]["reason"] == "task conflict", preparations
        assert not marker.exists(), messages
        calls = (home / "cli.calls").read_text().splitlines()
        assert sum("intent drift-hook" in call for call in calls) == 1, calls
        assert not any(
            "propose-command" in call or "sandbox hook prepare" in call
            for call in calls
        ), calls
        return
    decisions = []
    for pre in preparations:
        assert pre["decision"] == (
            "ask" if case in {"approved", "declined"} else "allow"
        ), pre
        command = pre["hookSpecificOutput"]["tool_input"]["command"]
        decisions.append(shlex.split(command)[-1])
    decision = decisions[0]

    def receipts(decision_id: str) -> list:
        return [
            x["details"]
            for line in audit.read_text().splitlines()
            if (x := json.loads(line)).get("details", {}).get("decision_id")
            == decision_id
        ]

    if case == "blocked":
        # The second prepare releases the first slot. No later shell request releases the last one.
        assert decisions[0] != decisions[1] and not receipts(decisions[1])
    rows = receipts(decision)
    assert len(rows) == 1, (case, rows, messages)
    item = rows[0]
    if case == "timeout":
        assert (
            marker.exists()
            and item["result"] is None
            and item["execution_outcome"] == "unknown"
        ), item
    else:
        started = case in {"allowed", "approved", "v3-subject"}
        assert marker.exists() == started and item["result"]["started"] == started, (
            case,
            item,
            messages,
        )
    if case == "v3-subject":
        assert item["principal"] == {"agentType": "cosh"}, item
        assert item["verdict"] == "MODIFY" and item["result"]["exit_code"] == 0, item
    replay = subprocess.run(
        [str(cli), "sandbox", "hook", "execute", decision],
        env=env,
        capture_output=True,
        check=False,
    )
    assert replay.returncode != 0, case
    print(f"PASS stock Cosh {case}", flush=True)
