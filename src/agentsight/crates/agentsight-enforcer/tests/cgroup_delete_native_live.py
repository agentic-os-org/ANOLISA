#!/usr/bin/env python3
"""真实UDS精确文件删除闭环；含读写/目录要求仍拒绝，不替代全场景验收。"""
import importlib.util
import ctypes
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

spec = importlib.util.spec_from_file_location('fixture', Path(__file__).with_name('cgroup_file_guard_live.py'))
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


def verify(binary, hierarchy='v1_memory', mount_root=Path('/sys/fs/cgroup/memory')):
    run = Path('/data') / ('sight-native-delete-' + uuid.uuid4().hex[:12])
    run.mkdir(mode=0o700)
    root = mount_root / run.name
    root.mkdir()
    group, outside = root / 'target', root / 'outside'
    group.mkdir()
    outside.mkdir()
    view = run / 'view'
    view.mkdir()
    for name in ['read.txt', 'write.txt', 'delete.txt', 'control.txt']:
        (view / name).write_bytes(b'synthetic' * 1024)
    target = {'registration_id': str(uuid.uuid4()), 'kernel_boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
              'pod_uid': str(uuid.uuid4()), 'container_id': 'synthetic-native-delete-not-ACS', 'hierarchy': hierarchy,
              'cgroup_id': str(group.stat().st_ino), 'root_level': 2, 'include_descendants': True, 'file_view_generation': 1}
    config = run / 'deployment.json'
    config.write_text(json.dumps({'version': 1, 'trusted_uid': os.geteuid(), 'targets': [
        {'target': target, 'directory': str(group), 'view': str(view)}]}))
    config.chmod(0o600)
    path = run / 'control.sock'
    report = {'scope': 'ordinary exact-file deletion via real native UDS, not read/write/async completeness',
              'hierarchy': hierarchy, 'kernel': os.uname().release, 'rows': [], 'state': 'running'}
    holder = None
    actors = []

    def record(case, actual, passed):
        report['rows'].append({'case': case, 'actual': actual, 'passed': bool(passed)})
        (run / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps(report['rows'][-1], ensure_ascii=False), flush=True)

    def request(operation):
        return {'protocol_version': 5, 'request_id': str(uuid.uuid4()), 'command': {
            'command': 'cgroup', 'params': {'version': 2, 'operation': operation}}}

    def call(operation, lost=False):
        payload = request(operation)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(5)
            stream.connect(str(path))
            stream.sendall(json.dumps(payload).encode() + b'\n')
            if lost:
                return None
            data = b''
            while b'\n' not in data:
                part = stream.recv(8192)
                if not part or len(data) + len(part) > 1024 * 1024:
                    raise RuntimeError('invalid native response')
                data += part
        response = json.loads(data.split(b'\n', 1)[0])
        if response['request_id'] != payload['request_id']:
            raise RuntimeError('response correlation mismatch')
        return response['result']

    def body(value):
        return value['Ok']['data']['data']

    def ready(value, policy, generation):
        return (value.get('binding_id') == policy['binding_id'] and value.get('policy_revision') == policy['policy_revision']
                and value.get('target', {}).get('registration_id') == policy['registration_id']
                and value.get('state') == 'enforced' and value.get('policy_committed') is True
                and value.get('coverage_ready') is True and value.get('generation') == generation)

    def pid():
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(2)
            stream.connect(str(path))
            return struct.unpack('3i', stream.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]

    def wait_worker(previous=None):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if holder.poll() is not None:
                raise RuntimeError('holder exited unexpectedly')
            try:
                current = pid()
                if current != previous:
                    call({'command': 'get_capabilities'})
                    return current
            except (OSError, RuntimeError):
                pass
            time.sleep(0.05)
        raise RuntimeError('worker startup/restart timed out')

    def restart():
        old = pid()
        status = Path('/proc/%s/status' % old).read_text().splitlines()
        if int(next(line.split()[1] for line in status if line.startswith('PPid:'))) != holder.pid:
            raise RuntimeError('worker is not owned by this test')
        os.kill(old, signal.SIGKILL)
        new = wait_worker(old)
        record('owned_worker_restart', {'old': old, 'new': new}, new != old)

    def policy(revision, generation, names):
        return {'registration_id': registered['registration_id'], 'binding_id': str(uuid.uuid4()),
                'policy_id': 'native-delete', 'policy_revision': revision, 'expected_generation': generation, 'policy_mode': 'enforce',
                'file_protection_policy': {'version': 1, 'topology_mode': 'static_at_apply', 'targets': [
                    {'path': '/' + name, 'kind': 'exact_file', 'protections': {
                        'read': False, 'ordinary_write': False, 'delete': True}, 'exclusions': []} for name in names]}}

    def restricted_caps():
        # 仅收紧测试enforcer子进程，memlock已由夹具预设；不修改父进程或合成业务能力。
        libc = ctypes.CDLL(None, use_errno=True)
        for capability in range(41):
            if capability not in [38, 39] and libc.prctl(24, capability, 0, 0, 0) != 0:
                raise OSError(ctypes.get_errno(), 'drop bounding capability')
        class Header(ctypes.Structure):
            _fields_ = [('version', ctypes.c_uint32), ('pid', ctypes.c_int)]
        class Data(ctypes.Structure):
            _fields_ = [('effective', ctypes.c_uint32), ('permitted', ctypes.c_uint32), ('inheritable', ctypes.c_uint32)]
        data = (Data * 2)()
        data[1].effective = data[1].permitted = (1 << 6) | (1 << 7)
        header = Header(0x20080522, 0)
        if libc.capset(ctypes.byref(header), data) != 0 or libc.prctl(38, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), 'set minimal enforcer capabilities')

    minimal = os.environ.get('SIGHT_NATIVE_MINIMAL_CAPS') == '1'
    def caps_of(process):
        fields = dict(line.split(':', 1) for line in Path('/proc/%s/status' % process).read_text().splitlines() if ':' in line)
        return {name: fields[name].strip() for name in ['CapEff', 'CapBnd', 'NoNewPrivs']}

    def get(policy):
        return call({'command': 'get_binding', 'params': {'binding_id': policy['binding_id']}})

    def apply(policy):
        return call({'command': 'apply_cgroup_file_policy', 'params': policy})

    def denied(label, name='read.txt', mode='root'):
        value = actors[0].command({'action': 'delete', 'file': name, 'mode': mode})
        record(label, value, value.get('errno') == 1)

    try:
        memlock = os.environ.get('SIGHT_NATIVE_MEMLOCK_BYTES', '67108864')
        limit = resource.RLIM_INFINITY if memlock == 'unlimited' else int(memlock)
        resource.setrlimit(resource.RLIMIT_MEMLOCK, (limit, limit))
        report['fixture_memlock'] = memlock
        uring = run / 'uring-delete'
        subprocess.run(['cc', '-O2', '-Wall', '-Wextra', '-Werror',
                        str(Path(__file__).with_name('cgroup_uring_delete_probe.c')), '-o', str(uring)], check=True)
        namespace = ['unshare', '--pid', '--fork', '--mount-proc', '--mount', '--propagation', 'private']
        for index, scope in enumerate([group, outside]):
            actor = fixture.Process(namespace + ['python3', str(Path(__file__).with_name(
                'cgroup_file_guard_live.py')), '--worker', str(view), str(scope)], run / ('actor-%s.log' % index))
            actors.append(actor)
            actor.read()
        env = dict(os.environ, AGENTSIGHT_CGROUP_CONFIG=str(config), AGENTSIGHT_ENFORCER_SOCKET=str(path))
        with (run / 'holder.log').open('w') as log:
            holder = subprocess.Popen([str(binary)], env=env, stdout=log, stderr=log,
                                      preexec_fn=restricted_caps if minimal else None)
        wait_worker()
        startup_caps = caps_of(holder.pid)
        record('actual_enforcer_capability_profile', startup_caps, not minimal or
               (int(startup_caps['CapEff'], 16) == 0xc000000000
                and int(startup_caps['CapBnd'], 16) == 0xc000000000 and startup_caps['NoNewPrivs'] == '1'))
        caps = body(call({'command': 'get_capabilities'}))
        record('exact_delete_capability_not_read_write', caps, caps['exact_file_delete_protection']
               and not caps['file_read_protection'] and not caps['ordinary_write_protection'])
        register = {'command': 'register_cgroup_target', 'params': {
            key: target[key] for key in ['kernel_boot_id', 'hierarchy', 'cgroup_id']}}
        registered = body(call(register))
        record('actual_target_registered', registered, registered['cgroup_id'] == target['cgroup_id'])
        first = policy('1', 0, ['read.txt', 'delete.txt'])
        value = body(apply(first))
        record('first_native_apply_enforced', value, ready(value, first, 1))
        value = body(apply(first))
        record('first_apply_retry_does_not_increment', value, ready(value, first, 1))
        for mode in ['root', 'fork', 'thread']:
            denied('target_delete_denied_' + mode, mode=mode)
        value = actors[0].command({'action': 'read', 'file': 'read.txt'})
        record('delete_only_does_not_block_read', value, value.get('ok'))
        value = actors[0].command({'action': 'append', 'file': 'read.txt'})
        record('delete_only_does_not_block_write', value, value.get('ok'))
        for forced in [False, True]:
            value = actors[0].command({'action': 'uring_delete', 'file': 'read.txt', 'helper': str(uring), 'async': forced})
            record('uring_target_delete_denied_%s' % forced, value, value.get('submitted') and value.get('errno') == 1)
            record('uring_target_file_remains_%s' % forced, {'exists': (view / 'read.txt').exists()}, (view / 'read.txt').exists())
            value = actors[0].command({'action': 'uring_delete', 'file': 'control.txt', 'helper': str(uring), 'async': forced})
            record('uring_unprotected_target_file_allows_%s' % forced, value, value.get('submitted') and value.get('ok'))
            (view / 'control.txt').write_bytes(b'synthetic')
        for action in ['rename', 'link']:
            value = actors[0].command({'action': action, 'file': 'read.txt'})
            record('protected_' + action + '_denied', value, value.get('errno') == 1)
        value = actors[1].command({'action': 'delete', 'file': 'delete.txt'})
        record('outside_scope_delete_allowed', value, value.get('ok'))
        (view / 'delete.txt').write_bytes(b'replacement')
        missing = policy('missing', 1, ['does-not-exist'])
        value = apply(missing)
        record('failed_resolution_no_fake_apply', value, 'Err' in value)
        record('failed_resolution_no_fake_binding', get(missing), get(missing).get('Err', {}).get('code') == 'not_found')
        denied('failed_resolution_retains_old_protection')
        bad_view = policy('view-mismatch', 1, ['read.txt'])
        bad_view['file_view_generation'] = 2
        value = apply(bad_view)
        record('mismatched_file_view_rejected', value, value.get('Err', {}).get('code') == 'file_view_unavailable')
        denied('mismatched_file_view_retains_old_policy')
        competing = policy('other-policy', 1, ['read.txt'])
        competing['policy_id'] = 'independent-second-policy'
        value = apply(competing)
        record('second_logical_policy_rejected_in_single_binding_mode', value, value.get('Err', {}).get('code') == 'binding_conflict')
        denied('second_logical_policy_does_not_replace_active_policy')
        second = policy('2', 1, ['read.txt', 'write.txt'])
        stale = dict(second, expected_generation=0)
        value = apply(stale)
        record('stale_generation_rejected', value, value.get('Err', {}).get('code') == 'generation_conflict')
        denied('stale_generation_retains_old_protection')
        value = body(apply(second))
        record('new_binding_version_replaces_atomically', value, ready(value, second, 2))
        old = body(get(first))
        record('old_binding_superseded_by_exact_new_id', old, old['state'] == 'superseded'
               and old['superseded_by_binding_id'] == second['binding_id'] and not old['policy_committed'])
        for _ in range(2):
            value = body(call({'command': 'detach_cgroup_file_policy', 'params': {
                'registration_id': registered['registration_id'], 'binding_id': first['binding_id'], 'expected_generation': 1}}))
            record('late_old_detach_confirms_only_old_binding', value, value['state'] == 'detached' and not value['policy_committed'])
        denied('late_old_detach_does_not_remove_new_policy')
        denied('new_version_additional_file_protected', name='write.txt')
        record('new_binding_survives_old_detach', body(get(second)), ready(body(get(second)), second, 2))
        value = apply(first)
        record('old_apply_cannot_resurrect_terminal_binding', value, value.get('Err', {}).get('code') == 'binding_conflict')
        value = actors[0].command({'action': 'delete', 'file': 'delete.txt'})
        record('removed_target_is_not_still_protected', value, value.get('ok'))
        deep = group
        for index in range(40):
            deep = deep / ('depth-%s' % index)
            deep.mkdir()
        value = actors[0].command({'action': 'migrate', 'group': str(deep)})
        record('dynamic_40_level_descendant_entered', value, value.get('ok'))
        denied('dynamic_descendant_delete_denied', mode='fork')
        restart()
        record('registration_survives_active_worker_restart', body(call(register)), body(call(register)) == registered)
        record('active_binding_generation_survives_worker_restart', body(get(second)), ready(body(get(second)), second, 2))
        worker_caps = caps_of(pid())
        record('worker_restart_preserves_capability_profile', worker_caps, worker_caps == startup_caps)
        denied('worker_restart_retains_real_deletion_protection')
        value = actors[0].command({'action': 'uring_delete', 'file': 'read.txt', 'helper': str(uring), 'async': True})
        record('uring_delete_denied_after_worker_restart', value, value.get('submitted') and value.get('errno') == 1)
        third = policy('3', 2, ['read.txt', 'write.txt'])
        call({'command': 'apply_cgroup_file_policy', 'params': third}, lost=True)
        deadline = time.monotonic() + 5
        while True:
            value = get(third)
            if 'Ok' in value or time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        record('lost_reply_reconciles_as_committed', value, 'Ok' in value and ready(body(value), third, 3))
        record('lost_reply_retry_does_not_increment', body(apply(third)), ready(body(apply(third)), third, 3))
        denied('lost_reply_does_not_rollback_protection')
        read_write = policy('4', 3, ['read.txt'])
        read_write['file_protection_policy']['targets'][0]['protections']['read'] = True
        value = apply(read_write)
        record('read_requirement_not_silently_discarded', value, value.get('Err', {}).get('code') == 'unsupported_environment')
        denied('unsupported_read_update_retains_delete_policy')
        write_request = policy('write-requirement', 3, ['read.txt'])
        write_request['file_protection_policy']['targets'][0]['protections']['ordinary_write'] = True
        value = apply(write_request)
        record('write_requirement_not_silently_discarded', value, value.get('Err', {}).get('code') == 'unsupported_environment')
        denied('unsupported_write_update_retains_delete_policy')
        record('unsupported_read_update_has_no_binding', get(read_write), get(read_write).get('Err', {}).get('code') == 'not_found')
        value = call({'command': 'release_cgroup_target', 'params': {'registration_id': registered['registration_id']}})
        record('active_registration_cannot_be_released', value, value.get('Err', {}).get('code') == 'binding_conflict')
        value = call({'command': 'detach_cgroup_file_policy', 'params': {
            'registration_id': registered['registration_id'], 'binding_id': third['binding_id'], 'expected_generation': 2}})
        record('wrong_generation_current_detach_rejected', value, value.get('Err', {}).get('code') == 'generation_conflict')
        denied('wrong_generation_detach_retains_policy')
        value = body(call({'command': 'detach_cgroup_file_policy', 'params': {
            'registration_id': registered['registration_id'], 'binding_id': third['binding_id'], 'expected_generation': 3}}))
        record('explicit_current_detach_confirmed', value, value['state'] == 'detached' and not value['policy_committed'])
        value = actors[0].command({'action': 'delete', 'file': 'read.txt'})
        record('explicit_current_detach_allows_delete', value, value.get('ok'))
        value = call({'command': 'release_cgroup_target', 'params': {'registration_id': registered['registration_id']}})
        record('inactive_registration_released', value, value['Ok']['data']['response'] == 'released')
        restart()
        value = call(register)
        record('released_registration_stays_terminal_after_restart', value, value.get('Err', {}).get('code') == 'target_stale')
        report['state'] = 'verified' if all(row['passed'] for row in report['rows']) else 'failed'
    except Exception as error:
        report['state'] = 'blocked_or_failed'
        report['error'] = str(error)
    finally:
        if holder and holder.poll() is None:
            holder.send_signal(signal.SIGINT)
            try:
                holder.wait(timeout=10)
            except subprocess.TimeoutExpired:
                holder.kill()
                holder.wait()
        for actor in reversed(actors):
            actor.close()
        report['cleanup'] = 'Owned holder and actors exited; no active pins; synthetic files and empty cgroups retained'
        (run / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps({'state': report['state'], 'passed': sum(row['passed'] for row in report['rows']),
                          'total': len(report['rows']), 'report': str(run / 'result.json')}), flush=True)
    return 0 if report['state'] == 'verified' else 1


if __name__ == '__main__':
    binary = Path(sys.argv[1]).resolve()
    if len(sys.argv) == 3 and sys.argv[2] == '--v2':
        import shlex
        mount = Path('/data') / ('sight-delete-cgroup2-' + uuid.uuid4().hex[:12])
        mount.mkdir()
        command = 'mount -t cgroup2 none {} && exec python3 {} {} --v2-mounted {}'.format(
            shlex.quote(str(mount)), shlex.quote(str(Path(__file__).resolve())), shlex.quote(str(binary)), shlex.quote(str(mount)))
        sys.exit(subprocess.run(['unshare', '--mount', '--propagation', 'private', 'sh', '-c', command]).returncode)
    elif len(sys.argv) == 4 and sys.argv[2] == '--v2-mounted':
        sys.exit(verify(binary, 'v2_unified', Path(sys.argv[3])))
    elif len(sys.argv) == 2:
        sys.exit(verify(binary))
    else:
        raise SystemExit('usage: cgroup_delete_native_live.py <enforcer-binary> [--v2]')
