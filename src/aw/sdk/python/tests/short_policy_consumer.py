"""Send shell and ordinary tool calls from both public Python SDK sources."""

import asyncio
import os
import subprocess
import sys
from unittest.mock import patch

from aw_sdk.profile_source import ProfileSource
from aw_sdk.sources import LanguageSource
from test_profile_eval import document, field
from test_profile_source import load_module, tool_target


async def main(endpoint: str, policy: str, aw: str) -> None:
    source = LanguageSource.create(endpoint=endpoint, target="language", replace_result=True)
    async with source:
        async with source.session() as session:
            for name in ("shell", "run"):
                tool = session.wrap_tool(lambda args: args["command"], name=name)
                assert await tool({"command": "pwd"}) == "pwd"

    module = load_module()

    async def run(name, arguments):
        return arguments["command"]

    module.run = run
    seam = tool_target()
    seam["fields"].update(tool_name=field("arg.0"), input=field("arg.1", "json"))
    with patch("aw_sdk.profile_source.version", return_value="1.4"):
        profile = ProfileSource.probe(document(seam))
        profile.install()
        try:
            profile.verify()
            await profile.activate(endpoint=endpoint, target="profile", cooperative=True)
            await asyncio.to_thread(
                subprocess.run,
                [aw, "connect", "--config", policy, "--sdk-pid", str(os.getpid()),
                 "--timeout-ms", "5000"],
                check=True, timeout=8,
            )
            async with profile.request():
                for name in ("run", "shell"):
                    assert await module.run(name, {"command": "pwd"}) == "pwd"
        finally:
            await profile.teardown()


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(*sys.argv[1:]), timeout=20))
