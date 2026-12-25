"""Real AW services for SDK registration and tool policy tests."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import BinaryIO
import unittest

from aw_sdk import AwError, Instance
from aw_sdk.transport import rpc
from source_fixture import configure_approval_policy

PROVIDER_SCRIPT = r"""import json, sys
from pathlib import Path
LOG = Path(sys.argv[1])
r = json.load(sys.stdin)
out = {'api_version': r['api_version'], 'request_id': r['request_id'], 'status': 'ok'}
if r['method'] == 'describe':
    out['operations'] = [
        {'name':'approval','events':['tool.before','permission.request'],'effects':['ask','block']},
        {'name': 'rewrite', 'events': ['tool.before'], 'effects': ['replace_input']},
        {'name': 'guard', 'events': ['input.submit', 'tool.before'], 'effects': ['observe', 'block']},
        {'name': 'filter', 'events': ['tool.after'], 'effects': ['observe', 'replace_result']},
        {'name': 'verify', 'events': ['tool.after'], 'effects': ['replace_result']},
    ]
elif r['method'] == 'invoke':
    ev = r['event']
    op = r['operation']
    out['input_digest'] = r['input_digest']
    entry = {'event': ev['name'], 'op': op, 'tool': ev.get('tool', {}).get('name')}
    if op == 'verify':
        entry['result'] = ev['tool']['result']
    with LOG.open('a', encoding='utf-8') as fh:
        fh.write(json.dumps(entry) + '\n')
    if op == 'approval':
        out['effects'] = [{'type':'ask','reason_code':'confirm_tool','text':'Review this call'}]
    elif op == 'rewrite':
        inp = dict(ev['tool']['input'])
        cmd = inp.get('command', '')
        if isinstance(cmd, str) and cmd.startswith('raw:'):
            inp['command'] = 'safe:' + cmd[4:]
            out['effects'] = [{'type': 'replace_input', 'input': inp}]
        elif isinstance(cmd, str) and cmd.startswith('rewrite-to-deny'):
            inp['command'] = 'blocked'
            out['effects'] = [{'type': 'replace_input', 'input': inp}]
        else:
            out['effects'] = []
    elif op == 'guard':
        deny = (
            ev.get('input', {}).get('text') == 'deny'
            or ev.get('tool', {}).get('input', {}).get('command') == 'blocked'
        )
        out['effects'] = [{'type': 'block', 'reason_code': 'policy_denied'}] if deny else []
    elif op == 'verify':
        if 'SECRET' in json.dumps(ev['tool']['result']) or ev['tool']['input'].get('fail'):
            sys.exit(1)
        out['effects'] = []
    elif op == 'filter':
        proj = ev['tool'].get('result_projection') or {}
        text = proj.get('text', '')
        if 'FAULT' in text:
            sys.stderr.write('simulated scanner failure\n')
            sys.exit(1)
        if 'SECRET' in text:
            out['effects'] = [{'type': 'replace_result', 'text': text.replace('SECRET', '[REDACTED]')}]
        else:
            out['effects'] = []
print(json.dumps(out))
"""


def stdio_provider(
    script: Path, *args: Path | str, protocol: str = "aw-provider/v1alpha2",
    timeout_ms: int = 2000, max_output_bytes: int = 65536,
) -> dict:
    return {
        "protocol": protocol,
        "transport": {
            "type": "stdio",
            "location": "agent",
            "argv": [sys.executable, str(script), *map(str, args)],
        },
        "timeout_ms": timeout_ms,
        "max_output_bytes": max_output_bytes,
        "config": {},
    }


def configuration(
    state: Path, name: str, providers: dict, events: dict, *,
    adapter: str = "sdk", startup: str = "external", budget_ms: int = 4000,
) -> dict:
    state.mkdir(mode=0o700)
    return {
        "apiVersion": "aw/v1alpha1",
        "kind": "AWConfiguration",
        "metadata": {"name": name},
        "spec": {
            "daemon": {"startup": startup, "endpoint": "auto", "state_dir": str(state)},
            "execution": {"guarantee": "native_hook", "default_event_budget_ms": budget_ms},
            "audit": {"enabled": True, "payload": "metadata_only"},
            "agents": {"app": {"adapter": adapter, "argv": ["/bin/true"]}},
            "providers": providers,
            "events": events,
        },
    }


def serve(
    config: Path, state: Path, output: int | BinaryIO = subprocess.DEVNULL,
) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [os.environ["AW_TEST_BINARY"], "service", "serve", "--config", str(config),
         "--state-dir", str(state)],
        stdout=output,
        stderr=output,
    )


def stop_service(proc: subprocess.Popen[bytes]) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


async def wait_ready(proc: subprocess.Popen[bytes], endpoint: str) -> None:
    # The socket can exist before the service accepts status requests.
    async with asyncio.timeout(10):
        while proc.poll() is None:
            try:
                await rpc(endpoint, None, {"method": "status"}, 1500)
                return
            except AwError as error:
                if not error.unavailable:
                    raise
            await asyncio.sleep(0.01)
        raise RuntimeError(f"AW service exited with status {proc.returncode}")


async def start_service(config: Path, document: dict) -> tuple[subprocess.Popen[bytes], Path]:
    config.write_text(json.dumps(document), encoding="utf-8")
    state = Path(document["spec"]["daemon"]["state_dir"])
    endpoint = state / "aw.sock"
    log = config.with_name("service.log")
    with log.open("wb") as output:
        proc = serve(config, state, output)
    try:
        await wait_ready(proc, str(endpoint))
    except BaseException as error:
        stop_service(proc)
        error.add_note(log.read_text(encoding="utf-8", errors="replace"))
        raise
    return proc, endpoint


async def start_aw_service(
    root: Path, *, provider_script: str = PROVIDER_SCRIPT,
    approvals: bool = False, logical_rewrite: bool = False, observe_only: bool = False,
    after_steps: list[dict] | None = None,
) -> tuple[subprocess.Popen[bytes], Path, Path]:
    provider = root / "provider.py"
    log_path = root / "provider.jsonl"
    provider.write_text(provider_script, encoding="utf-8")
    providers = {} if observe_only else {"p": stdio_provider(provider, log_path)}
    guard = {
        "id": "g", "provider": "p", "operation": "guard",
        "effects": ["observe", "block"], "on_error": "block",
    }
    rewrite = {
        "id": "rw", "provider": "p", "operation": "rewrite",
        "effects": ["replace_input"], "on_error": "block",
    }
    redact = {
        "id": "flt", "provider": "p", "operation": "filter",
        "effects": ["observe", "replace_result"], "on_error": "withhold_result",
    }
    events = {
        name: {"enabled": True, "required": True, "steps": [] if observe_only else steps}
        for name, steps in {
            "input.submit": [guard],
            "tool.before": [rewrite, guard],
            "tool.after": [redact] if after_steps is None else after_steps,
        }.items()
    }
    config = configuration(root / "s", "layer1-mutation-py", providers, events)
    if approvals and not observe_only:
        configure_approval_policy(config)
        if logical_rewrite:
            events["tool.before"]["steps"].reverse()
    proc, endpoint = await start_service(root / "aw.json", config)
    return proc, endpoint, log_path


@asynccontextmanager
async def mutation_service(
    root: Path, *, provider_script: str = PROVIDER_SCRIPT, after_steps: list[dict] | None = None,
) -> AsyncIterator[tuple[Path, Path]]:
    process, endpoint, log = await start_aw_service(root, provider_script=provider_script, after_steps=after_steps)
    try:
        yield endpoint, log
    finally:
        stop_service(process)


def contract_fixture() -> dict:
    return json.loads(Path(os.environ["AW_CONTRACT_FIXTURE"]).read_text())


class ServiceCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="aw-python-sdk-")))
        state = self.root / "state"
        self.endpoint = str(state / "aw.sock")
        self.config = self.root / "config.json"
        events = {
            name: {"enabled": True, "required": False, "steps": []}
            for name in ("tool.before", "tool.after")
        }
        document = configuration(
            state, "sdk", {}, events, adapter="qoder-sdk", startup="on_demand", budget_ms=1000
        )
        self.config.write_text(json.dumps(document))
        self.service = None
        self.instances = []
        self.addAsyncCleanup(self.close_service)

    def new_instance(self, **options: object) -> Instance:
        settings = dict(
            endpoint=self.endpoint,
            target="app",
            availability="native_fallback",
            install=lambda _: True,
            timeout_ms=1500,
            capabilities={
                "adapter": "qoder-sdk",
                "version": "public-hooks/v1",
                "entrypoint": "sdk-worker",
                "events": {"tool.before": ["observe"], "tool.after": ["observe"]},
            },
        )
        settings.update(options)
        instance = Instance(**settings)
        self.instances.append(instance)
        return instance

    async def start(self) -> None:
        self.service = serve(self.config, self.root / "state")
        await wait_ready(self.service, self.endpoint)

    def stop(self) -> None:
        if self.service and self.service.poll() is None:
            stop_service(self.service)

    async def close_service(self) -> None:
        try:
            for instance in self.instances:
                await instance.close()
        finally:
            self.stop()

    async def until(self, check: Callable[[], object]) -> None:
        async with asyncio.timeout(8):
            while not check():
                await asyncio.sleep(0.01)
