import json
import os
import socket
import subprocess
import sys
import time

import runtime_case as h


def run(work, home, env, out, relay, startup):
    sys.path.insert(0, "/fixtures/qwenpaw")
    sys.path.append("/fixtures/sec_core")
    from native_app_config import request

    relay.tool = "execute_shell_command"
    relay.command = "cat /tmp/work/fixture.txt"
    (home / "secret").mkdir()
    if startup.managed:
        plugin = home / "plugins/aw-after"
        plugin.mkdir(parents=True)
        h.save(
            plugin / "plugin.json",
            dict(
                id="aw-after",
                name="AW",
                version="1.0.0",
                type="general",
                entry={"backend": "plugin.py"},
                dependencies=[],
            ),
        )
        (plugin / "plugin.py").write_text(
            'from aw_sdk_qwenpaw import QwenPawPlugin\nplugin=QwenPawPlugin.from_config("/root/aw.yaml",target="qwenpaw",descriptor_file="/root/descriptor.json")\n'
        )
    h.save(
        home / "config.json",
        dict(
            agents={
                "active_agent": "default",
                "profiles": {"default": {"id": "default", "workspace_dir": str(work)}},
            },
            plugins={"aw-after": {"enabled": True}} if startup.managed else {},
        ),
    )
    active = {"provider_id": "fixture", "model": relay.model}
    h.save(
        work / "agent.json",
        dict(
            id="default",
            name="fixture",
            workspace_dir=str(work),
            active_model=active,
            running={
                "max_iters": 3,
                "auto_title_config": {"enabled": False},
                "llm_retry_enabled": False,
            },
            channels={"console": {"enabled": True}},
        ),
    )
    h.save(
        home / "secret/providers.json",
        dict(
            custom_providers={
                "fixture": dict(
                    name="fixture",
                    base_url=relay.url,
                    api_key="loopback-only",
                    chat_model="OpenAIChatModel",
                    models=[
                        dict(
                            id=relay.model, name=relay.model, supports_tool_calling=True
                        )
                    ],
                )
            },
            active_llm=active,
        ),
    )
    values = dict(
        os.environ,
        HOME=str(home),
        QWENPAW_WORKING_DIR=str(home),
        QWENPAW_SECRET_DIR=str(home / "secret"),
        QWENPAW_DISABLE_KEYRING="true",
        QWENPAW_AUTH_ENABLED="false",
        PYTHONPATH="/opt/overlay:/opt/qwen/site",
    )
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with (out / "worker.log").open("w") as log:
        startup.start()
        child = subprocess.Popen(
            [
                "/usr/bin/python3",
                "-m",
                "qwenpaw",
                "app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=work,
            env=values,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
        try:

            def ready(require_plugin=False):
                if child.poll() is not None:
                    raise RuntimeError("app exited")
                try:
                    plugins = json.loads(request(port, "plugins"))
                    if not require_plugin:
                        return True
                    return any(
                        p["id"] == "aw-after" and p.get("loaded") for p in plugins
                    )
                except (OSError, ValueError):
                    time.sleep(0.2)

            h.wait(ready, 90, "QwenPaw plugin API")
            startup.ready(
                child.pid,
                work,
                {**values, **env},
                before_attach=lambda: h.wait(lambda: ready(True), 90, "QwenPaw plugin"),
            )
            if startup.measuring:
                relay.first_request = startup.session
            data = request(
                port,
                "console/chat",
                dict(
                    session_id="synthetic",
                    user_id="test",
                    input=[
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "Read the local fixture once."}
                            ],
                        }
                    ],
                ),
            )
            (out / "turn.sse").write_bytes(data)
        finally:
            h.terminate(child)
