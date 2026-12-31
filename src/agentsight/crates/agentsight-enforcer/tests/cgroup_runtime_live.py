#!/usr/bin/env python3
"""真实daemon UDS及内核身份接线验收；不把未完成恢复的apply拒绝算成保护成功。"""
import json
import os
import resource
import signal
import socket
import struct
import subprocess
import sys
import time
import uuid
from pathlib import Path


def verify(binary, hierarchy='v1_memory', mount_root=Path('/sys/fs/cgroup/memory')):
    run = Path('/data') / ('sight-cgroup-control-' + uuid.uuid4().hex[:12])
    run.mkdir(mode=0o700)
    group = mount_root / run.name
    group.mkdir()
    leaf = group / 'container'
    leaf.mkdir()
    view = run / 'view'
    view.mkdir()
    (view / 'synthetic').write_text('synthetic')
    config = run / 'deployment.json'
    target = {'registration_id': str(uuid.uuid4()), 'kernel_boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
              'pod_uid': str(uuid.uuid4()), 'container_id': 'synthetic-fixture-not-ACS-container', 'hierarchy': hierarchy,
              'cgroup_id': str(leaf.stat().st_ino), 'root_level': 2, 'include_descendants': True, 'file_view_generation': 1}
    config.write_text(json.dumps({'version': 1, 'trusted_uid': os.geteuid(), 'targets': [
        {'target': target, 'directory': str(leaf), 'view': str(view)}]}))
    config.chmod(0o600)
    path = run / 'control.sock'
    report = {'scope': 'native UDS cgroup registration/query and fail-closed admission; not complete enforcement acceptance',
              'checks': [], 'state': 'running', 'requires_seccore_fd_keeper': False}
    process = None

    def record(case, value, expected):
        report['checks'].append({'case': case, 'actual': value, 'passed': bool(expected)})
        (run / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps(report['checks'][-1], ensure_ascii=False), flush=True)

    def call(operation, extra_params=None, outer=5):
        request = {'protocol_version': outer, 'request_id': str(uuid.uuid4()), 'command': {
            'command': 'cgroup', 'params': {'operation': operation}}}
        if extra_params:
            request['command']['params'].update(extra_params)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(5)
            stream.connect(str(path))
            stream.sendall(json.dumps(request).encode() + b'\n')
            data = b''
            while b'\n' not in data:
                part = stream.recv(8192)
                if not part or len(data) + len(part) > 1024 * 1024:
                    raise RuntimeError('invalid response frame')
                data += part
        response = json.loads(data.split(b'\n', 1)[0])
        if response['request_id'] != request['request_id']:
            # 旧外层版本在既有read_frame边界拒绝，契约允许invalid_frame使用全零ID。
            if not ((outer != 5 or extra_params) and response['request_id'] == str(uuid.UUID(int=0))
                    and response.get('result', {}).get('Err', {}).get('code') == 'invalid_frame'):
                raise RuntimeError('response correlation mismatch')
        return response['result']

    try:
        # 仅当前测试及子进程；不是生产配置默认值。
        resource.setrlimit(resource.RLIMIT_MEMLOCK, (64 * 1024 * 1024, 64 * 1024 * 1024))
        env = dict(os.environ, AGENTSIGHT_CGROUP_CONFIG=str(config), AGENTSIGHT_ENFORCER_SOCKET=str(path))
        with (run / 'daemon.log').open('w') as log:
            process = subprocess.Popen([str(binary)], stdout=log, stderr=log, env=env)
        deadline = time.monotonic() + 15
        while not path.exists():
            if process.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError('daemon failed to bind; inspect daemon.log')
            time.sleep(0.05)
        value = call({'command': 'get_capabilities'})
        caps = value['Ok']['data']['data']
        record('native_capabilities_and_recovery_gap', value, 'version' not in caps and caps['cgroup']['read'] and caps['kernel_enforcement']
               and not caps['pinned_restart_recovery'] and 'restart_recovery_unavailable' in caps['gaps'])
        register = {'command': 'register_cgroup_target', 'params': {
            'kernel_boot_id': target['kernel_boot_id'], 'hierarchy': hierarchy, 'cgroup_id': target['cgroup_id']}}
        value = call(register)
        registered = value['Ok']['data']['data']
        record('minimal_registration_without_level', value, registered['cgroup_id'] == target['cgroup_id']
               and registered['root_level'] == 2 and registered['include_descendants'])
        again = call(register)
        record('repeat_registration_reuses_sight_id', again,
               again['Ok']['data']['data']['registration_id'] == registered['registration_id'])
        register['params']['root_level'] = 1
        value = call(register)
        record('incorrect_optional_level_rejected', value, value.get('Err', {}).get('code') == 'target_stale')
        register['params']['root_level'] = 2
        value = call(register)
        record('correct_optional_level_is_idempotent', value,
               value['Ok']['data']['data']['registration_id'] == registered['registration_id'])
        value = call({'command': 'get_capabilities'}, extra_params={'version': 2})
        record('old_cgroup_numbered_request_rejected', value, value.get('Err', {}).get('code') == 'invalid_frame')
        value = call({'command': 'get_capabilities'}, outer=4)
        record('old_outer_version_rejected', value, value.get('Err', {}).get('code') == 'invalid_frame')
        policy = {'registration_id': registered['registration_id'], 'binding_id': str(uuid.uuid4()), 'policy_id': 'fixture',
                  'policy_revision': '1', 'expected_generation': 0, 'policy_mode': 'enforce',
                  'file_protection_policy': {'version': 1, 'topology_mode': 'static_at_apply', 'targets': [
                      {'path': '/synthetic', 'kind': 'exact_file', 'protections': {'read': True, 'ordinary_write': False, 'delete': False}, 'exclusions': []}]}}
        value = call({'command': 'apply_cgroup_file_policy', 'params': policy})
        record('missing_recovery_never_claims_enforced', value,
               value.get('Err', {}).get('code') == 'unsupported_environment')
        value = call({'command': 'list_bindings'})
        record('rejected_apply_has_no_binding', value, value['Ok']['data']['data'] == [])
        value = call({'command': 'get_binding', 'params': {'binding_id': policy['binding_id']}})
        record('unknown_binding_not_fake_success', value, value.get('Err', {}).get('code') == 'not_found')
        value = call({'command': 'detach_cgroup_file_policy', 'params': {
            'registration_id': registered['registration_id'], 'binding_id': policy['binding_id'],
            'expected_generation': 1}})
        record('unknown_detach_not_fake_success', value, value.get('Err', {}).get('code') == 'not_found')
        value = call({'command': 'list_bindings'})
        record('failed_detach_does_not_create_binding', value, value['Ok']['data']['data'] == [])
        value = call({'command': 'release_cgroup_target', 'params': {'registration_id': str(uuid.uuid4())}})
        record('unknown_release_not_fake_success', value, value.get('Err', {}).get('code') == 'not_found')
        value = call({'command': 'release_cgroup_target', 'params': {'registration_id': registered['registration_id']}})
        record('release_inactive_registration', value, value['Ok']['data']['response'] == 'released')
        value = call({'command': 'release_cgroup_target', 'params': {'registration_id': registered['registration_id']}})
        record('repeat_release_is_idempotent', value, value['Ok']['data']['response'] == 'released'
               and value['Ok']['data']['data']['registration_id'] == registered['registration_id'])
        value = call(register)
        record('released_registration_does_not_revive', value, value.get('Err', {}).get('code') == 'target_stale')
        report['state'] = 'verified' if all(case['passed'] for case in report['checks']) else 'failed'
    except Exception as error:
        report['state'] = 'blocked_or_failed'
        report['error'] = str(error)
    finally:
        if process and process.poll() is None:
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        report['cleanup'] = 'owned daemon exited; no active policy or pinned links; synthetic files and empty cgroups retained'
        (run / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps({'state': report['state'], 'passed': sum(case['passed'] for case in report['checks']),
                          'total': len(report['checks']), 'report': str(run / 'result.json')}), flush=True)
    return 0 if report['state'] == 'verified' else 1


if __name__ == '__main__':
    binary = Path(sys.argv[1]).resolve()
    if len(sys.argv) == 3 and sys.argv[2] == '--v2':
        import shlex
        mount = Path('/data') / ('sight-control-cgroup2-' + uuid.uuid4().hex[:12])
        mount.mkdir()
        command = 'mount -t cgroup2 none {} && exec python3 {} {} --v2-mounted {}'.format(
            shlex.quote(str(mount)), shlex.quote(str(Path(__file__).resolve())),
            shlex.quote(str(binary)), shlex.quote(str(mount)))
        sys.exit(subprocess.run(['unshare', '--mount', '--propagation', 'private', 'sh', '-c', command]).returncode)
    elif len(sys.argv) == 4 and sys.argv[2] == '--v2-mounted':
        sys.exit(verify(binary, 'v2_unified', Path(sys.argv[3])))
    else:
        sys.exit(verify(binary))
