#!/usr/bin/env python3
"""真实UDS目录删除、名称/子树排除、更新和重启；不宣称完整读写防护。"""
import importlib.util
import json
import os
from pathlib import Path
import resource
import signal
import socket
import struct
import subprocess
import sys
import time
import uuid

spec = importlib.util.spec_from_file_location('fixture', Path(__file__).with_name('cgroup_file_guard_live.py'))
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


def verify(binary, hierarchy='v1_memory', mount=Path('/sys/fs/cgroup/memory')):
    run = Path('/data') / ('sight-native-directory-' + uuid.uuid4().hex[:12])
    run.mkdir(mode=0o700)
    root = mount / run.name
    root.mkdir()
    target_group, outside = root / 'target', root / 'outside'
    target_group.mkdir()
    outside.mkdir()
    view = run / 'view'
    view.mkdir()
    for name in ['read.txt', 'write.txt', 'delete.txt', 'control.txt']:
        (view / name).write_bytes(b'synthetic' * 1024)
    for name in ['parent/tree/skip', 'parent/tree/entry', 'parent/tree/sub', 'parent/tree/empty']:
        (view / name).mkdir(parents=True, exist_ok=True)
    for name in ['parent/tree/secret', 'parent/tree/skip/allow', 'parent/tree/entry/child', 'parent/tree/excluded', 'parent/tree/sub/child']:
        (view / name).write_bytes(b'synthetic')
    os.link(str(view / 'parent/tree/excluded'), str(view / 'parent/tree/alias'))
    target = {'registration_id': str(uuid.uuid4()), 'kernel_boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
              'pod_uid': str(uuid.uuid4()), 'container_id': 'native-directory-synthetic', 'hierarchy': hierarchy,
              'cgroup_id': str(target_group.stat().st_ino), 'root_level': 2, 'include_descendants': True, 'file_view_generation': 1}
    config = run / 'deployment.json'
    config.write_text(json.dumps({'version': 1, 'trusted_uid': os.geteuid(), 'targets': [
        {'target': target, 'directory': str(target_group), 'view': str(view)}]}))
    config.chmod(0o600)
    path = run / 'control.sock'
    holder = None
    actors = []
    report = {'scope': 'same-mount directory deletion native UDS, not read/write or whole-sidecar support',
              'hierarchy': hierarchy, 'rows': [], 'state': 'running'}

    def record(case, actual, passed):
        report['rows'].append({'case': case, 'actual': actual, 'passed': bool(passed)})
        (run / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps(report['rows'][-1], ensure_ascii=False), flush=True)

    def call(operation):
        payload = {'protocol_version': 5, 'request_id': str(uuid.uuid4()), 'command': {
            'command': 'cgroup', 'params': {'operation': operation}}}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(5)
            stream.connect(str(path))
            stream.sendall(json.dumps(payload).encode() + b'\n')
            data = b''
            while b'\n' not in data:
                part = stream.recv(8192)
                if not part or len(data) + len(part) > 1024 * 1024:
                    raise RuntimeError('invalid response')
                data += part
        reply = json.loads(data.split(b'\n', 1)[0])
        if reply['request_id'] != payload['request_id']:
            raise RuntimeError('correlation mismatch')
        return reply['result']

    def body(reply):
        return reply['Ok']['data']['data']

    def current_pid():
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(2)
            stream.connect(str(path))
            return struct.unpack('3i', stream.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]

    def wait_worker(previous=None):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if holder.poll() is not None:
                raise RuntimeError('holder exited')
            try:
                pid = current_pid()
                if pid != previous:
                    call({'command': 'get_capabilities'})
                    return pid
            except (OSError, RuntimeError):
                pass
            time.sleep(0.05)
        raise RuntimeError('worker timeout')

    def operation(case, name, deny=True, action='delete', mode='root', actor=0):
        value = actors[actor].command({'action': action, 'file': name, 'mode': mode})
        record(case, value, value.get('errno') == 1 if deny else value.get('ok'))

    try:
        resource.setrlimit(resource.RLIMIT_MEMLOCK, (67108864, 67108864))
        uring = run / 'uring-delete'
        subprocess.run(['cc', '-O2', '-Wall', '-Wextra', '-Werror', str(Path(__file__).with_name('cgroup_uring_delete_probe.c')),
                        '-o', str(uring)], check=True)
        namespace = ['unshare', '--pid', '--fork', '--mount-proc', '--mount', '--propagation', 'private']
        for index, group in enumerate([target_group, outside]):
            actor = fixture.Process(namespace + ['python3', str(Path(__file__).with_name('cgroup_file_guard_live.py')),
                                      '--worker', str(view), str(group)], run / ('actor-%s.log' % index))
            actors.append(actor)
            actor.read()
        with (run / 'holder.log').open('w') as log:
            holder = subprocess.Popen([str(binary)], stdout=log, stderr=log,
                env=dict(os.environ, AGENTSIGHT_CGROUP_CONFIG=str(config), AGENTSIGHT_ENFORCER_SOCKET=str(path)))
        wait_worker()
        caps = body(call({'command': 'get_capabilities'}))
        record('operation_specific_directory_delete_capability', caps, caps['directory_tree_delete_protection']
               and caps['cgroup']['delete'] and caps['cgroup']['coverage_modes'] == ['file_syscalls']
               and 'version' not in caps and 'file_read_protection' not in caps)
        register = {'command': 'register_cgroup_target', 'params': {key: target[key] for key in ['kernel_boot_id', 'hierarchy', 'cgroup_id']}}
        registered = body(call(register))
        policy = {'registration_id': registered['registration_id'], 'binding_id': str(uuid.uuid4()),
                  'policy_id': 'directory', 'policy_revision': '1', 'expected_generation': 0, 'policy_mode': 'enforce',
                  'file_protection_policy': {'version': 1, 'topology_mode': 'static_at_apply', 'targets': [{
                    'path': '/parent/tree', 'kind': 'directory_tree', 'protections': {'read': False, 'ordinary_write': False, 'delete': True},
                    'exclusions': [{'path': '/parent/tree/skip', 'kind': 'directory_subtree'},
                                   {'path': '/parent/tree/entry', 'kind': 'exact_entry'},
                                   {'path': '/parent/tree/excluded', 'kind': 'exact_entry'},
                                   {'path': '/parent/tree/future', 'kind': 'exact_entry'},
                                   {'path': '/parent/tree/late-entry', 'kind': 'exact_entry'}]}]}}
        value = body(call({'command': 'apply_cgroup_file_policy', 'params': policy}))
        record('native_directory_apply_enforced', value, value['state'] == 'enforced' and value['coverage_ready'] and value['generation'] == 1)
        for mode in ['root', 'fork', 'thread']:
            operation('existing_delete_denied_' + mode, 'parent/tree/secret', mode=mode)
        (view / 'parent/tree/new-dir').mkdir()
        (view / 'parent/tree/new-dir/new').write_bytes(b'new')
        operation('new_descendant_delete_denied', 'parent/tree/new-dir/new')
        operation('directory_name_exclusion_not_subtree', 'parent/tree/entry/child')
        operation('excluded_directory_cannot_move_protected_descendants', 'parent/tree/entry', action='rename')
        (view / 'parent/tree/late-entry').mkdir()
        (view / 'parent/tree/late-entry/child').write_bytes(b'new protected descendant')
        moved = actors[0].command({'action': 'rename', 'file': 'parent/tree/late-entry', 'destination': 'late-renamed'})
        record('new_excluded_directory_cannot_move_descendants', moved, moved.get('errno') == 1)
        operation('new_excluded_directory_child_remains_protected', 'parent/tree/late-entry/child')
        operation('same_inode_alias_not_excluded', 'parent/tree/alias')
        operation('exact_name_allowed', 'parent/tree/excluded', False)
        (view / 'parent/tree/excluded').write_bytes(b'new inode')
        operation('exact_name_new_inode_still_allowed', 'parent/tree/excluded', False)
        (view / 'parent/tree/future').write_bytes(b'new')
        operation('absent_exact_name_created_later_allowed', 'parent/tree/future', False)
        operation('subtree_exclusion_allowed', 'parent/tree/skip/allow', False)
        for forced in [False, True]:
            value = actors[0].command({'action': 'uring_delete', 'file': 'parent/tree/secret', 'helper': str(uring), 'async': forced})
            record('directory_uring_delete_denied_%s' % forced, value, value.get('submitted') and value.get('errno') == 1)
            (view / 'parent/tree/future').write_bytes(b'new')
            value = actors[0].command({'action': 'uring_delete', 'file': 'parent/tree/future', 'helper': str(uring), 'async': forced})
            record('excluded_exact_name_uring_delete_allowed_%s' % forced, value, value.get('submitted') and value.get('ok'))
        operation('delete_does_not_block_read', 'parent/tree/secret', False, action='read')
        operation('delete_does_not_block_write', 'parent/tree/secret', False, action='append')
        operation('non_target_allowed', 'parent/tree/sub/child', False, actor=1)
        for name in ['parent/tree', 'parent']:
            operation('stable_root_or_ancestor_rename_denied_' + name, name, action='rename')
        operation('protected_directory_rmdir_denied', 'parent/tree/empty', action='rmdir')
        operation('protected_tree_symlink_import_denied', 'parent/tree/symlink', action='symlink')
        invalid = json.loads(json.dumps(policy))
        invalid.update(binding_id=str(uuid.uuid4()), policy_revision='bad', expected_generation=1)
        invalid['file_protection_policy']['targets'][0]['exclusions'][0]['path'] = '/outside'
        value = call({'command': 'apply_cgroup_file_policy', 'params': invalid})
        record('outside_exclusion_rejected', value, 'Err' in value)
        operation('invalid_update_keeps_old_directory', 'parent/tree/secret')
        second = json.loads(json.dumps(policy))
        second.update(binding_id=str(uuid.uuid4()), policy_revision='2', expected_generation=1)
        second['file_protection_policy']['targets'].append({'path': '/parent/tree/skip', 'kind': 'directory_tree',
            'protections': {'read': False, 'ordinary_write': False, 'delete': True}, 'exclusions': []})
        value = body(call({'command': 'apply_cgroup_file_policy', 'params': second}))
        record('independent_target_overrides_other_target_exclusion', value, value['state'] == 'enforced' and value['generation'] == 2)
        (view / 'parent/tree/skip/new').write_bytes(b'new')
        operation('exclusion_cannot_cancel_overlap_target', 'parent/tree/skip/new')
        value = body(call({'command': 'detach_cgroup_file_policy', 'params': {
            'registration_id': registered['registration_id'], 'binding_id': policy['binding_id'], 'expected_generation': 1}}))
        record('late_old_directory_detach_terminal', value, value['state'] == 'detached')
        operation('late_old_detach_keeps_new_directory', 'parent/tree/secret')
        old = current_pid()
        status = Path('/proc/%s/status' % old).read_text().splitlines()
        if int(next(line.split()[1] for line in status if line.startswith('PPid:'))) != holder.pid:
            raise RuntimeError('not own worker')
        os.kill(old, signal.SIGKILL)
        wait_worker(old)
        value = body(call({'command': 'get_binding', 'params': {'binding_id': second['binding_id']}}))
        record('directory_state_survives_restart', value, value['state'] == 'enforced' and value['generation'] == 2)
        operation('real_directory_denial_survives_restart', 'parent/tree/secret')
        value = actors[0].command({'action': 'uring_delete', 'file': 'parent/tree/secret', 'helper': str(uring), 'async': True})
        record('directory_uring_denial_survives_restart', value, value.get('submitted') and value.get('errno') == 1)
        value = body(call({'command': 'detach_cgroup_file_policy', 'params': {
            'registration_id': registered['registration_id'], 'binding_id': second['binding_id'], 'expected_generation': 2}}))
        record('explicit_directory_detach_confirmed', value, value['state'] == 'detached' and not value['policy_committed'])
        third = json.loads(json.dumps(second))
        third.update(binding_id=str(uuid.uuid4()), policy_revision='3', expected_generation=2)
        value = body(call({'command': 'apply_cgroup_file_policy', 'params': third}))
        record('reactivate_directory_as_new_version', value, value['state'] == 'enforced' and value['generation'] == 3)
        # 仅移走并销毁本测试的空cgroup根，确认查询不会沿用缓存READY。
        value = actors[0].command({'action': 'migrate', 'group': str(outside)})
        record('owned_task_migrated_out_for_stale_target_check', value, value.get('ok'))
        target_group.rmdir()
        value = body(call({'command': 'get_binding', 'params': {'binding_id': third['binding_id']}}))
        record('destroyed_target_is_degraded_not_ready', value, value['state'] == 'degraded' and not value['coverage_ready'])
        value = body(call({'command': 'detach_cgroup_file_policy', 'params': {
            'registration_id': registered['registration_id'], 'binding_id': third['binding_id'], 'expected_generation': 3}}))
        record('degraded_binding_can_explicitly_detach', value, value['state'] == 'detached' and not value['policy_committed'])
        operation('after_detach_delete_allowed', 'parent/tree/secret', False)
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
        report['cleanup'] = 'Owned holder/actors exited; no global pins changed; synthetic files and empty cgroups retained'
        (run / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps({'state': report['state'], 'passed': sum(row['passed'] for row in report['rows']),
                          'total': len(report['rows']), 'report': str(run / 'result.json')}), flush=True)
    return 0 if report['state'] == 'verified' else 1


if __name__ == '__main__':
    binary = Path(sys.argv[1]).resolve()
    if len(sys.argv) == 3 and sys.argv[2] == '--v2':
        import shlex
        mount = Path('/data') / ('sight-dir-cgroup2-' + uuid.uuid4().hex[:12])
        mount.mkdir()
        command = 'mount -t cgroup2 none {} && exec python3 {} {} --v2-mounted {}'.format(shlex.quote(str(mount)),
            shlex.quote(str(Path(__file__).resolve())), shlex.quote(str(binary)), shlex.quote(str(mount)))
        sys.exit(subprocess.run(['unshare', '--mount', '--propagation', 'private', 'sh', '-c', command]).returncode)
    elif len(sys.argv) == 4 and sys.argv[2] == '--v2-mounted':
        sys.exit(verify(binary, 'v2_unified', Path(sys.argv[3])))
    elif len(sys.argv) == 2:
        sys.exit(verify(binary))
    else:
        raise SystemExit('usage: cgroup_directory_native_live.py <binary> [--v2]')
