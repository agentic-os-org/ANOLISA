import json
import os
import subprocess
import sys
import uuid
from contextlib import ExitStack
from pathlib import Path

from test_codex_app_server import Rpc, start_child, stop_child
from websockets.sync.client import connect

import runtime_case as h
from model_relay import ModelRelay

name, case = sys.argv[1:]
os.umask(0o077)
startup = h.Startup(case)
profiles = dict(
    pi="pi-worker-hooks",
    codex="codex-gateway-hooks",
    hermes="hermes-installed-native-hooks",
    qwenpaw="qwenpaw-installed-native-hooks",
    qoder="qoder-public-hooks",
)
profile = profiles.get(name, "deepseek-cordis-hooks")
cfg = "/root/aw.yaml"
env = {"MEASURE_STARTUP": "1"} if startup.measuring else {}
if startup.managed:
    Path(cfg).write_bytes(Path("/case/aw.yaml").read_bytes())
    desc = "/root/descriptor.json"
    Path(desc).write_text(
        h.cmd(
            [
                "aw",
                "config",
                "descriptor",
                "--config",
                cfg,
                "--agent",
                name,
                "--profile",
                profile,
            ]
        ).stdout
    )
    env.update(AW_CONFIG=cfg, AW_DESCRIPTOR=desc)
out = Path("/evidence")
work = Path("/tmp/work")
work.mkdir()
home = Path("/root/home")
home.mkdir()
raw = (
    "AW_PUBLIC_TEXT"
    if case == "plain"
    else "LEFT | card " + "4111 1111 1111 1111" + " | RIGHT"
)


def codex(stack):
    from codex_model import Model

    relay = Model(out, "before-release")
    stack.callback(relay.close)
    from test_codex_app_server import (
        initialize,
        trust_hooks,
        turn,
    )
    from test_codex_native import direct_catalog

    exe = Path("/opt/bridge/node_modules/.bin/codex").resolve()
    values = dict(
        os.environ,
        **env,
        HOME="/root",
        CODEX_HOME=str(home),
        LOCAL_CODEX_GATEWAY_KEY="local-fixture",
        MODEL_PORT=str(relay.server.server_port),
    )
    catalog = direct_catalog(home, "qwen3.8-flash")
    (home / "config.toml").write_text(
        ("" if startup.managed else catalog)
        + 'model="qwen3.8-flash"\napproval_policy="never"\nsandbox_mode="danger-full-access"\n[shell_environment_policy]\ninherit="none"\n[features]\nshell_tool=true\nunified_exec=true\ncode_mode=false\n'
    )
    if startup.managed:
        h.cmd(["aw", "connect", "--config", cfg, "--agent", "codex"], work, values)
        nr = sum(
            len(group["hooks"])
            for groups in json.loads((home / "hooks.json").read_text())[
                "hooks"
            ].values()
            for group in groups
        )
        h.prepare_codex_hooks(trust_hooks, exe, values, home, out, expected=nr)
        argv = ["node", "/opt/bridge/fixture/codex-entry.mjs"]
    else:
        # Resolve identical gateway options before timing the native app-server.
        flags = h.cmd(
            [
                "node",
                "--input-type=module",
                "-e",
                """import {gatewayArgs} from '@anolisa/aw-sdk/codex-gateway';
            console.log(JSON.stringify(gatewayArgs(Number(process.env.MODEL_PORT),
                {provider:'gateway',name:'Fixture',envKey:'LOCAL_CODEX_GATEWAY_KEY'})))""",
            ],
            "/opt/bridge",
            values,
        ).stdout
        argv = [
            exe,
            "app-server",
            "--listen",
            "stdio://",
            "-c",
            'model_provider="gateway"',
            *json.loads(flags),
        ]
    startup.start()
    child = start_child(
        argv,
        work,
        values,
        out / "worker.log",
    )
    stack.callback(stop_child, child)
    rpc = Rpc(child)
    initialize(rpc)
    startup.ready(child.pid, work, values)
    if startup.measuring:
        if not rpc.call(10, "thread/start", {"ephemeral": True})["thread"]["id"]:
            raise RuntimeError("Missing Codex thread")
        startup.session()
        return
    turn(rpc, 10, "Use the fixture once, then reply DONE.")
    return [relay.outputs]


def native(stack, relay):
    values = dict(
        os.environ,
        **env,
        HOME=str(home),
        PI_MODEL_URL=relay.url,
        MODEL_URL=relay.url,
        DSH_HOME=str(home / "dsh"),
        DSH_AGENTS_HOME=str(home / "agents"),
        DSH_TELEMETRY_DISABLED="1",
        DSH_PERMISSION_MODE="danger-full-access",
        HERMES_ALLOW_ROOT_GATEWAY="1",
        HERMES_HOME=str(home / "hermes"),
        PYTHONPATH="/opt/hermes-agent",
    )
    argv = ["node", "/opt/pi/fixture/pi-launch.mjs"]
    if name == "hermes":
        profile = home / "hermes"
        profile.mkdir()
        (profile / "config.yaml").write_text(
            "plugins: {enabled: [], hook_callback_timeout: 80}\n"
        )
        if startup.managed:
            h.cmd(
                [
                    "aw",
                    "connect",
                    "--config",
                    cfg,
                    "--agent",
                    name,
                    "--native-profile",
                    profile,
                ],
                work,
                values,
                timeout=110,
            )
        argv = [sys.executable, "/case/hermes.py"]
    elif name == "deepseek-harness":
        (work / "node_modules").symlink_to("/opt/bridge/node_modules")
        argv = [
            "node",
            *(
                ["--import", "@anolisa/aw-sdk-deepseek-harness/preload"]
                if startup.managed
                else []
            ),
            "/opt/bridge/fixture/bridge.mjs",
        ]
    startup.start()
    child = start_child(argv, work, values, out / "worker.log")
    stack.callback(stop_child, child)
    rpc = Rpc(child)
    ready = rpc.receive(
        lambda r: r.get("ready") or r.get("type") == "ready" or "url" in r, timeout=85
    )
    startup.ready(child.pid, work, values)
    if name == "hermes":
        with connect(ready["url"], open_timeout=10, close_timeout=3, proxy=None) as ws:
            h.gateway_turn(ws, work, relay.url, relay.model, startup)
            if startup.measuring:
                return
            h.wait(lambda: relay.outputs, 45, "model input")
    elif name == "deepseek-harness":
        rpc.send(dict(url=relay.url, model=relay.model, sessionId=str(uuid.uuid4())))
        if startup.measuring:
            rpc.receive(lambda r: r.get("type") == "session")
            startup.session()
            return
        return rpc.receive(lambda r: r.get("type") == "done", 65)["outputs"]
    else:
        child.stdin.write(b"Run the fixture once.\n")
        child.stdin.flush()
        rpc.receive(lambda r: r.get("done"))
        startup.session()
    return relay.outputs


with ExitStack() as stack:
    if startup.managed:
        sec = h.backend()
        stack.callback(h.terminate, sec)
        stack.callback(
            lambda: h.cmd(["aw", "service", "stop", "--config", cfg], check=False)
        )
        if startup.measuring:
            service = subprocess.Popen(
                ["aw", "service", "serve", "--config", cfg, "--state-dir", h.STATE],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                start_new_session=True,
            )
            stack.callback(h.terminate, service)
            h.wait(
                lambda: (
                    h.cmd(
                        ["aw", "service", "status", "--config", cfg], check=False
                    ).returncode
                    == 0
                ),
                10,
                "AW service",
            )
    (work / "fixture.txt").write_text(raw)
    if name == "codex":
        outputs = codex(stack)
    elif name == "qoder" and startup.measuring:
        token = sys.stdin.read().strip()
        startup.start()
        child = start_child(
            ["node", "/opt/qoder/cold-qoder.mjs"],
            work,
            dict(os.environ, **env, HOME=str(home)),
            out / "worker.log",
        )
        stack.callback(stop_child, child)
        rpc = Rpc(child)
        rpc.send({"token": token})
        rpc.receive(lambda r: r.get("ready"), timeout=120)
        startup.ready(child.pid, work, {**os.environ, **env, "HOME": str(home)})
        rpc.send({"prepare": True})
        rpc.receive(lambda r: r.get("session"))
        startup.session()
    elif name == "qoder":
        subprocess.run(
            ["node", "/opt/qoder/query.mjs"],
            cwd=work,
            env=dict(os.environ, **env, HOME=str(home)),
            check=True,
            timeout=150,
        )
        query = json.loads((out / "query.json").read_text())
        outputs = [query["delivered"], query["reply"]]
    else:
        tool = "terminal" if name == "hermes" else "bash"
        relay = stack.enter_context(ModelRelay(tool, "/bin/cat fixture.txt"))
        if name == "qwenpaw":
            import qwen_case

            qwen_case.run(work, home, env, out, relay, startup)
            outputs = relay.outputs
        else:
            outputs = native(stack, relay)
    if startup.measuring:
        print(json.dumps(startup.report()), flush=True)
    else:
        calls = [v for v in h.audit() if v["step"] in ("mask", "codex-mask")]
        print(json.dumps(dict(consumer=outputs, provider=calls)), flush=True)
