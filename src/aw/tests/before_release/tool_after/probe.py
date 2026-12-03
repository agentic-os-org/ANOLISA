import json
import os
import subprocess
import sys
import uuid
from contextlib import ExitStack
from pathlib import Path

import runtime_case as h
from model_relay import ModelRelay
from test_codex_app_server import Rpc, start_child, stop_child
from websockets.sync.client import connect

name, case = sys.argv[1:]
os.umask(0o077)
profiles = dict(
    pi="pi-worker-hooks",
    codex="codex-gateway-hooks",
    hermes="hermes-installed-native-hooks",
    qwenpaw="qwenpaw-installed-native-hooks",
    qoder="qoder-public-hooks",
)
profile = profiles.get(name, "deepseek-cordis-hooks")
cfg = "/root/aw.yaml"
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
env = {"AW_CONFIG": cfg, "AW_DESCRIPTOR": desc}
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
    direct_catalog(home, "qwen3.8-flash")
    (home / "config.toml").write_text(
        'model="qwen3.8-flash"\napproval_policy="never"\nsandbox_mode="danger-full-access"\n[shell_environment_policy]\ninherit="none"\n[features]\nshell_tool=true\nunified_exec=true\ncode_mode=false\n'
    )
    h.cmd(["aw", "connect", "--config", cfg, "--agent", "codex"], work, values)
    nr = sum(
        len(group["hooks"])
        for groups in json.loads((home / "hooks.json").read_text())["hooks"].values()
        for group in groups
    )
    trust_hooks(exe, work, values, home, out, expected=nr)
    child = start_child(
        ["node", "/opt/bridge/fixture/codex-entry.mjs"],
        work,
        values,
        out / "worker.log",
    )
    stack.callback(stop_child, child)
    rpc = Rpc(child)
    initialize(rpc)
    h.cmd(["aw", "connect", "--config", cfg, "--sdk-pid", child.pid], work, values)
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
            "--import",
            "@anolisa/aw-sdk-deepseek-harness/preload",
            "/opt/bridge/fixture/bridge.mjs",
        ]
    child = start_child(argv, work, values, out / "worker.log")
    stack.callback(stop_child, child)
    rpc = Rpc(child)
    ready = rpc.receive(
        lambda r: r.get("ready") or r.get("type") == "ready" or "url" in r, timeout=85
    )
    h.cmd(
        [
            "aw",
            "connect",
            "--config",
            cfg,
            "--sdk-pid",
            child.pid,
            "--timeout-ms",
            "30000",
        ],
        work,
        values,
    )
    if name == "hermes":
        with connect(ready["url"], open_timeout=10, close_timeout=3, proxy=None) as ws:
            h.gateway_turn(ws, work, relay.url, relay.model)
            h.wait(lambda: relay.outputs, 45, "model input")
    elif name == "deepseek-harness":
        rpc.send(dict(url=relay.url, model=relay.model, sessionId=str(uuid.uuid4())))
        return rpc.receive(lambda r: r.get("type") == "done", 65)["outputs"]
    else:
        child.stdin.write(b"Run the fixture once.\n")
        child.stdin.flush()
        rpc.receive(lambda r: r.get("done"))
    return relay.outputs


with ExitStack() as stack:
    sec = h.backend()
    stack.callback(h.terminate, sec)
    stack.callback(
        lambda: h.cmd(["aw", "service", "stop", "--config", cfg], check=False)
    )
    (work / "fixture.txt").write_text(raw)
    if name == "codex":
        outputs = codex(stack)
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

            qwen_case.run(work, home, env, out, relay)
            outputs = relay.outputs
        else:
            outputs = native(stack, relay)
    calls = [v for v in h.audit() if v["step"] in ("mask", "codex-mask")]
    print(json.dumps(dict(consumer=outputs, provider=calls)), flush=True)
