#!/usr/bin/env python3
"""Real v1 UDS-to-LSM test with the holder's entire cgroupfs view hidden."""

import errno
import json
import os
import resource
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import cgroup_native_fixture as native


MEMORY = Path('/sys/fs/cgroup/memory')
SCRIPT = str(Path(__file__).resolve())


def holder_entry(binary, fixture=None):
    if fixture is not None:
        mirror = fixture / 'mirror'
        subprocess.run(['mount', '--bind', str(fixture / 'view'), str(mirror)], check=True)
        subprocess.run(['mount', '-o', 'remount,bind,ro', str(mirror)], check=True)
    subprocess.run(['mount', '-t', 'tmpfs', 'tmpfs', '/sys/fs/cgroup'], check=True)
    assert not list(Path('/sys/fs/cgroup').iterdir())
    assert all('cgroup' not in os.readlink(f'/proc/self/fd/{fd}')
               for fd in ('0', '1', '2') if os.path.islink(f'/proc/self/fd/{fd}'))
    os.execv(binary, [binary])


def move(group):
    with (group / 'cgroup.procs').open('w') as stream:
        stream.write(str(os.getpid()))


def remove_group(group):
    deadline = time.monotonic() + 5
    while True:
        try:
            group.rmdir()
            return
        except FileNotFoundError:
            return
        except OSError as error:
            if error.errno != errno.EBUSY or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def call(path, command, params=None):
    operation = {'command': command}
    if params is not None:
        operation['params'] = params
    return native.call(path, operation)


def success(result, kind):
    assert 'Ok' in result, result
    data = result['Ok']['data']
    assert data['response'] == kind, result
    return data['data']


def verify(pod, directory, binary, named_view=False):
    uid = pod.name.removeprefix('pod')
    groups = [pod / (uuid.uuid4().hex + uuid.uuid4().hex) for _ in range(4)]
    own, target, outside, replacement = groups
    for group in groups[:3]:
        group.mkdir()
    nested = target / 'child'
    nested.mkdir()
    view = directory / 'view'
    view.mkdir()
    private_config = directory / 'config.json'
    observed = {'pod_uid': uid, 'file_view_generation': 1}
    prefix = ''
    if named_view:
        mirror = directory / 'mirror'
        mirror.mkdir()
        root = view.stat()
        prefix = '/workload'
        observed.update(container_name='agent', workload_mounts=[prefix], views=[{
            'business_path': prefix, 'local_path': str(mirror),
            'device': root.st_dev, 'inode': root.st_ino}])
    else:
        observed['view'] = str(view)
    config = {'version': 1, 'trusted_uid': os.geteuid(), 'observed_kubernetes': observed}
    private_config.write_text(json.dumps(config))
    private_config.chmod(0o600)
    sock = directory / 'enforcer.sock'
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    env = dict(os.environ, AGENTSIGHT_CGROUP_CONFIG=str(private_config), AGENTSIGHT_ENFORCER_SOCKET=str(sock))

    def request(group, name='agent'):
        identity = {'pod_uid': uid, 'container_id': 'containerd://' + group.name}
        if named_view and name is not None:
            identity['container_name'] = name
        return {'kernel_boot_id': boot, 'hierarchy': 'v1_memory',
                'cgroup_id': str(group.stat().st_ino), 'root_level': 2,
                'additional_attributes': {'kubernetes': identity}}

    def install(registration):
        policy = {'registration_id': registration, 'binding_id': str(uuid.uuid4()),
                  'policy_id': 'live-check', 'policy_revision': 'v1', 'expected_generation': 0,
                  'coverage_mode': 'file_syscalls', 'policy_mode': 'enforce',
                  'file_protection_policy': {'version': 1, 'topology_mode': 'static_at_apply', 'targets': [
                      {'path': prefix + '/protected.txt', 'kind': 'exact_file', 'exclusions': [],
                       'protections': {'read': True, 'ordinary_write': True, 'delete': True}}]}}
        state = success(call(sock, 'apply_cgroup_file_policy', policy), 'binding')
        assert state['state'] == 'enforced' and state['coverage_ready'], state
        return {key: policy[key] for key in ('registration_id', 'binding_id')} | {'expected_generation': state['generation']}

    def actor(group, operation):
        output = subprocess.check_output(
            ['unshare', '--pid', '--fork', sys.executable, SCRIPT, '--actor', operation,
             str(view / 'protected.txt')], preexec_fn=lambda: move(group), text=True, timeout=5)
        return int(output.strip())

    with (directory / 'holder.log').open('w+') as log:
        holder = subprocess.Popen(['unshare', '--mount', '--pid', '--fork', '--kill-child',
                                   '--mount-proc', '--propagation', 'private',
                                   sys.executable, SCRIPT, '--holder', binary]
                                  + ([str(directory)] if named_view else []), env=env,
                                  stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                  preexec_fn=lambda: move(own))
        try:
            native.wait_ready(sock, holder)
            sample = request(target)
            missing = {key: value for key, value in sample.items() if key != 'additional_attributes'}
            assert call(sock, 'register_observed_cgroup_target', missing)['Err']['code'] == 'invalid_request'
            mismatch = call(sock, 'register_observed_cgroup_target', sample | {'root_level': 3})
            assert mismatch.get('Err', {}).get('code') == 'target_stale', mismatch
            assert 'Err' in call(sock, 'register_observed_cgroup_target', request(own))
            registered = success(call(sock, 'register_observed_cgroup_target', sample), 'registered')
            assert registered['additional_attributes'] == request(target, None)['additional_attributes']
            assert 'pod_uid' not in registered
            if named_view:
                missing_role = call(sock, 'register_observed_cgroup_target', request(outside, None))
                assert missing_role['Err']['code'] == 'container_name_required', missing_role
                wrong_role = call(sock, 'register_observed_cgroup_target', request(outside, 'other'))
                assert wrong_role['Err']['code'] == 'target_stale', wrong_role
            assert registered == success(call(sock, 'register_observed_cgroup_target', sample), 'registered')
            file = view / 'protected.txt'
            file.write_text('synthetic fixture')
            active = install(registered['registration_id'])
            for scope in (target, nested):
                for operation in ('read', 'write', 'delete'):
                    assert actor(scope, operation) == errno.EPERM, (scope.name, operation)
            for operation in ('read', 'write', 'delete'):
                assert actor(outside, operation) == 0, operation
            file.write_text('replacement fixture')
            nested.rmdir()
            target.rmdir()
            old_query = {'binding_id': active['binding_id']}
            old_release = {'registration_id': registered['registration_id']}
            state = success(call(sock, 'get_binding', old_query), 'binding')
            assert state['state'] == 'degraded' and not state['coverage_ready'], state
            assert call(sock, 'register_observed_cgroup_target', sample)['Err']['code'] == 'target_stale'
            wrong_generation = active | {'expected_generation': active['expected_generation'] + 1}
            assert call(sock, 'detach_cgroup_file_policy', wrong_generation)['Err']['code'] == 'generation_conflict'
            assert call(sock, 'release_cgroup_target', old_release)['Err']['code'] == 'binding_conflict'

            replacement.mkdir()
            assert actor(replacement, 'read') == 0
            replacement_request = request(replacement)
            new = success(call(sock, 'register_observed_cgroup_target', replacement_request), 'registered')
            assert new['registration_id'] != registered['registration_id']
            assert new['file_view_generation'] == registered['file_view_generation'] == 1
            assert new == success(call(sock, 'register_observed_cgroup_target', replacement_request), 'registered')
            current = install(new['registration_id'])
            old = success(call(sock, 'get_binding', old_query), 'binding')
            assert old['state'] == 'degraded' and old['policy_committed'], old
            for operation in ('read', 'write', 'delete'):
                assert actor(replacement, operation) == errno.EPERM, operation

            success(call(sock, 'detach_cgroup_file_policy', active), 'detached')
            success(call(sock, 'release_cgroup_target', old_release), 'released')
            success(call(sock, 'detach_cgroup_file_policy', active), 'detached')
            assert actor(replacement, 'read') == errno.EPERM
            success(call(sock, 'detach_cgroup_file_policy', current), 'detached')
            assert actor(replacement, 'read') == 0
            print('PASS: hidden cgroupfs, real v1 read/write/delete denial, descendants, non-target access, replacement enforcement despite failed old cleanup, and isolated late detach')
        except BaseException:
            log.seek(0)
            sys.stderr.write(log.read())
            raise
        finally:
            native.stop_holder(holder, signal.SIGTERM, timeout=5)
            for group in [nested, *groups]:
                remove_group(group)


def main():
    if sys.argv[1] == '--holder':
        holder_entry(sys.argv[2], Path(sys.argv[3]) if len(sys.argv) == 4 else None)
    elif sys.argv[1] == '--actor':
        action, name = sys.argv[2:4]
        path = Path(name)
        try:
            if action == 'read':
                path.read_bytes()
            elif action == 'write':
                path.write_text('fixture write')
            elif action == 'delete':
                path.unlink()
        except OSError as error:
            print(error.errno)
        else:
            print(0)
    else:
        binary = str(Path(sys.argv[1]).resolve(strict=True))
        resource.setrlimit(resource.RLIMIT_MEMLOCK, (64 * 1024 * 1024,) * 2)
        pod = MEMORY / f'pod{uuid.uuid4()}'
        pod.mkdir()
        try:
            with tempfile.TemporaryDirectory(prefix='sight-live-') as tmp:
                verify(pod, Path(tmp), binary, named_view='--named-view' in sys.argv[2:])
        finally:
            pod.rmdir()


if __name__ == '__main__':
    main()
