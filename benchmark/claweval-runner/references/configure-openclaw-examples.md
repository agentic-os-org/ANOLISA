# Check an OpenClaw save and retry

Run these examples from `benchmark/claweval-runner` with Python 3.11 or
later. The first runs two setup processes against a disposable file using
pytest. The second process finishes first and its reserve setting survives.

```sh
python3 -B -m pytest --noconftest -p no:cacheprovider -q \
  tests/test_configure_openclaw_hardening_paths.py::test_second_cli_finishes_while_first_stages
```

After a [write conflict](configure-openclaw-contract.md), wait for other
writers to finish and rerun the command on the reviewed file. To try this
on a temporary profile, start with the port chosen by the other writer.

```sh
python3 -B - <<'PY'
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory
import json
import sys

with TemporaryDirectory() as folder:
    config = Path(folder) / "openclaw.json"
    config.write_bytes(b'{"gateway":{"port":19200}}')
    command = [sys.executable, "-B", "scripts/configure_openclaw.py"]
    run([*command, "-c", config], check=True)
    assert json.loads(config.read_bytes())["gateway"]["port"] == 19200
PY
```
