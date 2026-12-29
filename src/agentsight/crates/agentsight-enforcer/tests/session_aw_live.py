#!/usr/bin/env python3
"""Run in a private mount namespace with v1 memory, BPF LSM and an AW checkout."""

import asyncio
import errno
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid


UID = 65534
CONFIG = """apiVersion: aw/v1alpha1
kind: AWConfiguration
metadata:
  name: integration
spec:
  daemon:
    startup: on_demand
    endpoint: auto
    state_dir: auto
  execution:
    guarantee: native_hook
    default_event_budget_ms: 5000
  audit:
    enabled: true
    payload: metadata_only
  agents:
    app:
      adapter: sdk
      argv: [/usr/bin/python3.11]
  providers: {}
  events: {}
"""


def expect_rejection(endpoint):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
        client.settimeout(3)
        client.connect(str(endpoint))
        assert not client.recv(4096), 'unexpected carrier offer'


def command(expected):
    print(expected, flush=True)
    assert input() == expected


async def application(work, aw):
    from aw_sdk import Instance
    from aw_sdk.sight_session_writer import SightSessionWriter

    private = work / 'private'
    state = private / 'state'
    config = private / 'config.yaml'
    config.write_text(CONFIG)
    service = subprocess.Popen([aw, 'service', 'serve', '--config', config, '--state-dir', state],
                               cwd=private, stdout=sys.stderr)
    try:
        for _ in range(300):
            assert service.poll() is None
            if (state / 'io.sock').exists():
                break
            await asyncio.sleep(.02)
        endpoint = work / 'carrier.sock'
        assert service.poll() is None and (state / 'io.sock').exists()
        command('service')
        expect_rejection(endpoint)
        command('registered')
        expect_rejection(endpoint)
        capabilities = dict(adapter='sdk', version='aw-hook-source/v1', entrypoint='application',
                            events={'tool.before': ['observe', 'block'], 'tool.after': ['observe']})
        instance = Instance(endpoint=str(state / 'io.sock'), target='app', availability='required',
                            capabilities=capabilities, install=lambda routes: True)
        await instance.connect()
        try:
            async with await instance.task() as task:
                # Same UID, namespace and memory cgroup, different socket peer.
                subprocess.run([sys.executable, __file__, 'reject', endpoint], check=True)
                view = work / 'view'

                def read(name):
                    try:
                        return (view / 'managed' / name).read_text()
                    except PermissionError as exc:
                        return exc.errno

                # A stuck management endpoint must not grant a carrier or relax the baseline.
                service.send_signal(signal.SIGSTOP)
                try:
                    expect_rejection(endpoint)
                    assert read('baseline') == errno.EPERM
                finally:
                    service.send_signal(signal.SIGCONT)
                writer = SightSessionWriter.from_deployment(task=task, socket_path=str(endpoint), peer_uid=0)
                try:
                    assert (view / 'control').read_text() == 'ok'
                    command('mapped')
                    expect_rejection(endpoint)

                    for key in ('a', 'b', 'a'):
                        assert writer.run_tool_sync(task, key, read, 'baseline') == errno.EPERM
                        expected = errno.EPERM if key == 'a' else 'allowed'
                        assert writer.run_tool_sync(task, key, read, 'session') == expected
                    print('verified', flush=True)
                finally:
                    writer.close()
        finally:
            await instance.close()
    finally:
        service.terminate()
        service.wait(timeout=5)


def request(work, operation):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(str(work / 'enforcer.sock'))
        frame = dict(protocol_version=5, request_id=str(uuid.uuid4()),
                     command=dict(command='cgroup', params=dict(operation=operation)))
        client.sendall(json.dumps(frame).encode() + b'\n')
        with client.makefile('rb') as reader:
            reply = json.loads(reader.readline(1048577))
    assert reply['request_id'] == frame['request_id']
    return reply['result']


def deny(name):
    return dict(version=1, topology_mode='static_at_apply', targets=[
        dict(path='/managed/' + name, kind='exact_file', exclusions=[],
             protections=dict(read=True, ordinary_write=False, delete=False))])


def run(work, enforcer, aw, root, group, holder_group):
    work.chmod(0o755)
    private = work / 'private'
    private.mkdir(mode=0o700)
    os.chown(private, UID, UID)
    view = work / 'view'
    (view / 'managed').mkdir(parents=True)
    (view / 'control').write_text('ok')
    for name in ('baseline', 'session'):
        (view / 'managed' / name).write_text('allowed')
    pinned = work / 'aw.sock'
    pinned.touch(mode=0o600)
    configs = dict(cgroup=dict(version=1, trusted_uid=0, observed_kubernetes=dict(
        pod_uid=root.name[3:], view=str(view), file_view_generation=1)),
        session=dict(runtime_uid=UID, carrier_socket=str(work / 'carrier.sock'), aw_target='app',
                     aw_socket=str(pinned), managed_directories=['/managed']))
    for name, config in configs.items():
        path = work / (name + '.json')
        path.touch(mode=0o600)
        path.write_text(json.dumps(config))

    def move(directory):
        (directory / 'cgroup.procs').write_text(str(os.getpid()))

    actor_env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[4] / 'aw/sdk/python/src'),
                     HOME=str(private))
    actor = subprocess.Popen(['unshare', '--pid', '--fork', '--kill-child', '--mount-proc',
                              'setpriv', '--reuid', str(UID), '--regid', str(UID), '--clear-groups',
                              sys.executable, str(Path(__file__).resolve()), 'actor', work, aw],
                             preexec_fn=lambda: move(group), env=actor_env,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    holder = None
    try:
        assert actor.stdout.readline().strip() == 'service'
        subprocess.run(['mount', '--bind', private / 'state/aw.sock', pinned], check=True)
        env = dict(os.environ, AGENTSIGHT_CGROUP_CONFIG=str(work / 'cgroup.json'),
                   AGENTSIGHT_ENFORCER_SOCKET=str(work / 'enforcer.sock'), AGENTSIGHT_SESSION_ENABLED='1',
                   AGENTSIGHT_SESSION_CONFIG=str(work / 'session.json'))
        env.pop('AGENTSIGHT_SESSION_BOOTSTRAP_FD', None)
        holder = subprocess.Popen(['unshare', '--mount', '--propagation', 'private', 'sh', '-c',
                                   'umount --recursive /sys/fs/cgroup && exec "$1"', 'holder', enforcer],
                                  preexec_fn=lambda: move(holder_group), env=env)
        for _ in range(300):
            assert holder.poll() is None
            if (work / 'enforcer.sock').exists():
                break
            time.sleep(.03)
        actor.stdin.write('service\n')
        actor.stdin.flush()
        assert actor.stdout.readline().strip() == 'registered'
        target = dict(kernel_boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                      hierarchy='v1_memory', cgroup_id=str(group.stat().st_ino), root_level=2,
                      additional_attributes={'kubernetes': {'pod_uid': root.name[3:],
                                             'container_id': 'containerd://' + group.name}})
        result = request(work, dict(command='register_observed_cgroup_target', params=target))
        registration = result['Ok']['data']['data']['registration_id']
        baseline = dict(registration_id=registration, binding_id=str(uuid.uuid4()), policy_id='baseline',
                        policy_revision='1', expected_generation=0, coverage_mode='file_syscalls',
                        policy_mode='enforce', file_protection_policy=deny('baseline'))
        result = request(work, dict(command='apply_cgroup_file_policy', params=baseline))
        assert 'Ok' in result, result
        actor.stdin.write('registered\n')
        actor.stdin.flush()
        assert actor.stdout.readline().strip() == 'mapped'
        policy = dict(registration_id=registration, session_key='a', authorization_id=str(uuid.uuid4()),
                      expected_version=0, security_version=1, valid_until_ms=int(time.time() * 1000) + 60000,
                      coverage_mode='file_syscalls', file_protection_policy=deny('session'))
        for _ in range(100):
            result = request(work, dict(command='session', params=dict(command='apply', params=policy)))
            if 'Ok' in result:
                break
            assert result['Err']['code'] == 'unsupported_environment', result
            time.sleep(.02)
        assert result['Ok']['data']['data']['data']['coverage_ready'], result
        actor.stdin.write('mapped\n')
        actor.stdin.flush()
        assert actor.stdout.readline().strip() == 'verified'
        assert actor.wait(timeout=10) == 0
        print('AW Service + SDK verified automatic binding, peer rejection, A/B/A and baseline denies')
    finally:
        for child in (actor, holder):
            if child is not None and child.poll() is None:
                child.terminate()
                child.wait(timeout=10)
        if pinned.is_mount() or pinned.is_socket():
            subprocess.run(['umount', pinned], check=True)


def main(enforcer, aw):
    root = Path('/sys/fs/cgroup/memory') / ('pod' + str(uuid.uuid4()))
    group = root / (uuid.uuid4().hex + uuid.uuid4().hex)
    holder_group = root / (uuid.uuid4().hex + uuid.uuid4().hex)
    try:
        for directory in (root, group, holder_group):
            directory.mkdir()
        with tempfile.TemporaryDirectory(dir='/run') as work:
            run(Path(work), enforcer, aw, root, group, holder_group)
    finally:
        for directory in (group, holder_group, root):
            deadline = time.monotonic() + 5
            while directory.exists():
                try:
                    directory.rmdir()
                except OSError as error:
                    if error.errno != errno.EBUSY or time.monotonic() >= deadline:
                        raise
                    time.sleep(.05)


if __name__ == '__main__':
    if sys.argv[1] == 'actor':
        asyncio.run(application(Path(sys.argv[2]), sys.argv[3]))
    elif sys.argv[1] == 'reject':
        expect_rejection(sys.argv[2])
    else:
        main(*sys.argv[1:])
