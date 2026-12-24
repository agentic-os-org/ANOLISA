"""Generate a deployment descriptor with the same offline CLI as the host."""

import os
from pathlib import Path
import subprocess


def descriptor_bytes(config: Path, profile: str, agent: str = "app") -> bytes:
    return subprocess.run(
        [
            os.environ["AW_TEST_BINARY"], "config", "descriptor",
            "--config", str(config), "--agent", agent, "--profile", profile,
        ],
        check=True,
        capture_output=True,
        timeout=10,
    ).stdout
