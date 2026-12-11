"""Start a stock Hermes Gateway with the candidate AW plugin."""

import asyncio
import json
import os
import sys
from pathlib import Path


async def main():
    home = Path(os.environ["HERMES_HOME"])
    (home / "config.yaml").write_text(
        json.dumps(
            {
                "model": {
                    "default": "fixture",
                    "provider": "custom",
                    "base_url": os.environ["MODEL_URL"],
                },
                "plugins": {
                    "enabled": ["aw-native-hooks"] if "AW_CONFIG" in os.environ else [],
                    "hook_callback_timeout": 80,
                },
                "gateway": {"multiplex_profiles": False, "managed_workers": False},
                "terminal": {"env_type": "local"},
                "approvals": {"mode": "off"},
                "auxiliary": {"title_generation": {"enabled": False}},
            }
        )
    )
    import model_tools

    model_tools.discover_builtin_tools()
    from gateway.run import GatewayRunner
    from gateway.run_api import start_gateway_api, stop_gateway_api
    from gateway.session_authority import initialize_session_authority
    from hermes_cli import web_server
    from hermes_cli.dashboard_auth.ws_tickets import mint_ticket

    runner = GatewayRunner()
    await initialize_session_authority(
        runner, profile_id=str(home), instance_id="fixture"
    )
    control = None
    if "AW_CONFIG" in os.environ:
        from aw_sdk.hermes import listen

        control = listen(
            runner,
            config_file=os.environ["AW_CONFIG"],
            descriptor_file=os.environ["AW_DESCRIPTOR"],
            attach_timeout_ms=30000,
        )
    api = await start_gateway_api(runner)
    try:
        web_server.app.state.auth_required = True
        ticket = mint_ticket(user_id="fixture", provider="fixture")
        url = f"ws://127.0.0.1:{api.socket.getsockname()[1]}/api/ws?ticket={ticket}"
        print(json.dumps({"url": url}), file=sys.__stdout__, flush=True)
        await asyncio.to_thread(sys.stdin.readline)
    finally:
        await stop_gateway_api(api)
        if control:
            await control.close()


sys.stdout = sys.stderr
asyncio.run(main())
