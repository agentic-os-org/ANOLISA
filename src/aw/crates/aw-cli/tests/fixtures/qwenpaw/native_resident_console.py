"""Run the resident App double from a generated console across an idle update."""

import asyncio
import os
from pathlib import Path
import runpy
import time


def cli():
    # The managed launcher stages the plugin next to the descriptor.
    os.environ["QWENPAW_WORKING_DIR"] = str(Path(os.environ["AW_NATIVE_CONFIG"]).parent)
    app = runpy.run_path("fake qwenpaw")
    Path("idle").touch()
    deadline = time.monotonic() + 10
    while not Path("resume").exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("waiting for idle update")
        time.sleep(0.01)
    assert asyncio.run(app["main"]())["failure"] is None
