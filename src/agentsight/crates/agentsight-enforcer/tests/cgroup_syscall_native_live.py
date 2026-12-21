#!/usr/bin/env python3
"""普通文件调用的原生UDS闭环；已有映射允许是明确缺口，不是完整安全保证。"""
import ctypes
import importlib.util
import json
import os
import resource
import signal
import socket
import statistics
import struct
import subprocess
import sys
import time
import uuid
from pathlib import Path

spec = importlib.util.spec_from_file_location('fixture', Path(__file__).with_name('cgroup_file_guard_live.py'))
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


def restricted_caps():
    # 只限制夹具自己启动的Sight；不降低合成业务或宿主权限。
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
        raise OSError(ctypes.get_errno(), 'set limited Sight capabilities')


def verify(binary, hierarchy='v1_memory', mount_root=Path('/sys/fs/cgroup/memory')):
    run = Path('/data') / ('sight-native-syscall-' + uuid.uuid4().hex[:12])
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
    for directory in ['read-tree', 'write-tree']:
        base = view / directory
        (base / 'excluded').mkdir(parents=True)
        for name in ['file.txt', 'skip.txt', 'excluded/file.txt']:
            (base / name).write_bytes(b'synthetic' * 1024)
    target = {'registration_id': str(uuid.uuid4()), 'kernel_boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
              'pod_uid': str(uuid.uuid4()), 'container_id': 'synthetic-syscall-not-ACS', 'hierarchy': hierarchy,
              'cgroup_id': str(group.stat().st_ino), 'root_level': 2, 'include_descendants': True, 'file_view_generation': 1}
    config = run / 'deployment.json'
    config.write_text(json.dumps({'version': 1, 'trusted_uid': os.geteuid(), 'targets': [
        {'target': target, 'directory': str(group), 'view': str(view)}]}))
    config.chmod(0o600)
    path = run / 'control.sock'
    report = {'scope': 'explicit file_syscalls; existing mappings/async/inflight outside scope',
              'hierarchy': hierarchy, 'kernel': os.uname().release, 'rows': [], 'state': 'running'}
    actors, holder = [], None

    def record(case, actual, passed):
        report['rows'].append({'case': case, 'actual': actual, 'passed': bool(passed)})
        (run / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps(report['rows'][-1], ensure_ascii=False), flush=True)

    def call(operation, lost=False, invalid_frame=False, extra_params=None):
        payload = {'protocol_version': 5, 'request_id': str(uuid.uuid4()), 'command': {
            'command': 'cgroup', 'params': {'operation': operation}}}
        if extra_params:
            payload['command']['params'].update(extra_params)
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
        reply = json.loads(data.split(b'\n', 1)[0])
        if reply['request_id'] != payload['request_id']:
            if not (invalid_frame and reply['request_id'] == str(uuid.UUID(int=0))
                    and reply.get('result', {}).get('Err', {}).get('code') == 'invalid_frame'):
                raise RuntimeError('response correlation mismatch')
        return reply['result']

    def body(value):
        return value['Ok']['data']['data']

    def ready(value, policy, generation):
        return (value.get('binding_id') == policy['binding_id'] and value.get('policy_revision') == policy['policy_revision']
                and value.get('policy_id') == policy['policy_id']
                and value.get('target', {}).get('registration_id') == policy['registration_id']
                and value.get('coverage_mode') == 'file_syscalls' and value.get('state') == 'enforced'
                and value.get('policy_committed') is True and value.get('coverage_ready') is True
                and value.get('generation') == generation and 'existing_memory_mappings_outside_scope' in value.get('gaps', []))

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
            except OSError:
                pass
            time.sleep(0.05)
        raise RuntimeError('worker startup/restart timed out')

    def restart():
        old = pid()
        fields = Path('/proc/%s/status' % old).read_text().splitlines()
        if int(next(line.split()[1] for line in fields if line.startswith('PPid:'))) != holder.pid:
            raise RuntimeError('not an owned worker')
        os.kill(old, signal.SIGKILL)
        new = wait_worker(old)
        record('owned_worker_restart', {'old': old, 'new': new}, old != new)

    def item(name, read=False, write=False, directory=False, exclusions=None):
        return {'path': '/' + name, 'kind': 'directory_tree' if directory else 'exact_file',
                'protections': {'read': read, 'ordinary_write': write, 'delete': False}, 'exclusions': exclusions or []}

    def policy(revision, generation, items, registration=None):
        return {'registration_id': registration or registered['registration_id'], 'binding_id': str(uuid.uuid4()),
                'policy_id': 'native-syscalls', 'policy_revision': revision, 'expected_generation': generation,
                'coverage_mode': 'file_syscalls', 'policy_mode': 'enforce',
                'file_protection_policy': {'version': 1, 'topology_mode': 'static_at_apply', 'targets': items}}

    def apply(value, invalid_frame=False):
        return call({'command': 'apply_cgroup_file_policy', 'params': value}, invalid_frame=invalid_frame)

    def get(value):
        return call({'command': 'get_binding', 'params': {'binding_id': value['binding_id']}})

    def audit(after=0, limit=64):
        return body(call({'command': 'get_cgroup_audit', 'params': {'after_sequence': after, 'limit': limit}}))

    def operation(label, action, name, deny=True, actor=0, mode='root', **extra):
        value = actors[actor].command(dict(action=action, file=name, mode=mode, **extra))
        record(label, value, value.get('errno') == 1 if deny else value.get('ok'))

    def benchmark():
        return [actors[0].command({'action': 'bench_io', 'file': 'control.txt', 'count': 200})['ns_per_call'] for _ in range(5)]

    try:
        limit = os.environ.get('SIGHT_NATIVE_MEMLOCK_BYTES', '67108864')
        resource.setrlimit(resource.RLIMIT_MEMLOCK, (resource.RLIM_INFINITY, resource.RLIM_INFINITY)
                           if limit == 'unlimited' else (int(limit), int(limit)))
        report['fixture_memlock'] = limit
        namespace = ['unshare', '--pid', '--fork', '--mount-proc', '--mount', '--propagation', 'private']
        for index, scope in enumerate([group, outside]):
            actor = fixture.Process(namespace + ['python3', str(Path(__file__).with_name('cgroup_file_guard_live.py')),
                                                '--worker', str(view), str(scope)], run / ('actor-%s.log' % index))
            actors.append(actor)
            actor.read()
        operation('prepare_existing_readable_mapping', 'mprotect', 'read.txt', deny=False)
        before = benchmark()
        env = dict(os.environ, AGENTSIGHT_CGROUP_CONFIG=str(config), AGENTSIGHT_ENFORCER_SOCKET=str(path))
        with (run / 'holder.log').open('w') as log:
            holder = subprocess.Popen([str(binary)], env=env, stdout=log, stderr=log,
                                      preexec_fn=restricted_caps if os.environ.get('SIGHT_NATIVE_MINIMAL_CAPS') == '1' else None)
        wait_worker()
        fields = dict(line.split(':', 1) for line in Path('/proc/%s/status' % holder.pid).read_text().splitlines() if ':' in line)
        profile = {key: fields[key].strip() for key in ['CapEff', 'CapBnd', 'NoNewPrivs']}
        record('actual_limited_holder_profile', profile, os.environ.get('SIGHT_NATIVE_MINIMAL_CAPS') != '1' or
               (int(profile['CapEff'], 16) == int(profile['CapBnd'], 16) == 0xc000000000 and profile['NoNewPrivs'] == '1'))
        caps = body(call({'command': 'get_capabilities'}))
        record('ordinary_capabilities_not_full_guarantee', caps,
               caps['cgroup'] == {'read': True, 'write': True, 'delete': True, 'coverage_modes': ['file_syscalls']}
               and all(field not in caps for field in ['version', 'file_read_protection', 'ordinary_write_protection',
                                                       'file_syscall_read_protection', 'file_syscall_write_protection']))
        legacy = call({'command': 'get_capabilities'}, invalid_frame=True, extra_params={'version': 2})
        record('legacy_inner_version_rejected_without_fallback', legacy, legacy.get('Err', {}).get('code') == 'invalid_frame')
        register = {'command': 'register_cgroup_target', 'params': {
            key: target[key] for key in ['kernel_boot_id', 'hierarchy', 'cgroup_id']}}
        registered = body(call(register))
        empty_audit = audit()
        record('empty_audit_query_has_no_fake_events', empty_audit,
               not empty_audit['events'] and empty_audit['next_sequence'] == 0 and caps['audit_ready'])
        first = policy('1', 0, [item('read.txt', read=True), item('write.txt', write=True)])
        full = dict(first)
        full.pop('coverage_mode')
        value = apply(full)
        record('legacy_full_read_write_stays_rejected', value, value.get('Err', {}).get('code') == 'unsupported_environment')
        value = body(apply(first))
        record('first_scoped_read_write_enforced', value, ready(value, first, 1))
        updated_caps = body(call({'command': 'get_capabilities'}))
        record('read_write_capabilities_do_not_follow_active_rules', updated_caps, updated_caps['cgroup'] == caps['cgroup'])
        record('same_scoped_request_idempotent', body(apply(first)), ready(body(apply(first)), first, 1))
        for mode in ['root', 'fork', 'thread']:
            operation('read_denied_' + mode, 'read', 'read.txt', mode=mode)
            operation('append_denied_' + mode, 'append', 'write.txt', mode=mode)
        for action in ['held_read', 'held_pread', 'held_readv']:
            operation(action + '_denied', action, 'read.txt')
        for action in ['held_write', 'held_pwrite', 'held_writev', 'held_truncate']:
            operation(action + '_denied', action, 'write.txt')
        original = (view / 'write.txt').read_bytes()
        for action in ['truncate', 'open_truncate']:
            operation(action + '_denied', action, 'write.txt')
        record('denied_truncation_has_no_content_effect', {'size': (view / 'write.txt').stat().st_size},
               (view / 'write.txt').read_bytes() == original)
        first_page = audit(limit=1)
        full_page = audit()
        record('audit_limit_and_cursor_are_real', first_page, len(first_page['events']) == 1
               and first_page['next_sequence'] == first_page['events'][0]['sequence'])
        record('denial_audit_has_exact_binding_and_file', full_page,
               not full_page['history_lost'] and full_page['kernel_dropped'] == 0 and full_page['malformed_events'] == 0
               and all(event['binding_id'] == first['binding_id'] and event['generation'] == 1
                       and event['registration_id'] == registered['registration_id'] and event['error'] == 1
                       and int(event['inode']) in [(view / 'read.txt').stat().st_ino, (view / 'write.txt').stat().st_ino]
                       and event['kernel_pid'] > 0 and event['kernel_tid'] > 0 for event in full_page['events'])
               and {event['operation'] for event in full_page['events']} >= {1, 2})
        audit_cursor = full_page['next_sequence']
        operation('read_only_rule_allows_append', 'append', 'read.txt', deny=False)
        operation('write_only_rule_allows_read', 'read', 'write.txt', deny=False)
        operation('protected_metadata_not_blocked', 'metadata', 'write.txt', deny=False)
        operation('unprotected_content_allowed', 'append', 'control.txt', deny=False)
        operation('outside_read_allowed', 'read', 'read.txt', deny=False, actor=1)
        operation('outside_append_allowed', 'append', 'write.txt', deny=False, actor=1)
        operation('existing_readable_mapping_is_explicit_gap', 'legacy_mmap_read', 'read.txt', deny=False)
        operation('existing_writable_mapping_is_explicit_gap', 'legacy_mmap_write', 'write.txt', deny=False)
        record('mapping_change_reaches_file_not_claimed_blocked', {'prefix': (view / 'write.txt').read_bytes()[:1].decode()},
               (view / 'write.txt').read_bytes()[:1] == b'Z')
        after = benchmark()
        report['small_io_observation'] = {'without_guard_median_ns': statistics.median(before),
                                         'active_guard_median_ns': statistics.median(after), 'iterations_per_sample': 200,
                                         'samples': 5, 'includes_python_loop': True, 'performance_acceptance': 'not established'}
        record('unprotected_small_io_observation', report['small_io_observation'], min(before + after) > 0)
        allowed_audit = audit(audit_cursor)
        record('allowed_operations_do_not_fake_denial_events', allowed_audit,
               not allowed_audit['events'] and allowed_audit['next_sequence'] == audit_cursor)
        full_update = policy('full-update', 1, first['file_protection_policy']['targets'])
        full_update['coverage_mode'] = 'full'
        value = apply(full_update)
        record('full_update_cannot_silently_use_syscall_mode', value, value.get('Err', {}).get('code') == 'unsupported_environment')
        operation('full_update_failure_keeps_read_protection', 'held_read', 'read.txt')
        invalid_mode = dict(full_update, coverage_mode='unsafe-ignore-mapping')
        value = apply(invalid_mode, invalid_frame=True)
        record('unknown_mode_is_rejected', value, value.get('Err', {}).get('code') == 'invalid_frame')
        (view / 'linked.txt').symlink_to(view / 'control.txt')
        symlink = policy('symlink', 1, [item('linked.txt', read=True)])
        value = apply(symlink)
        record('symlink_resolution_rejected', value, 'Err' in value)
        operation('symlink_failure_keeps_write_protection', 'held_write', 'write.txt')
        missing = policy('missing', 1, [item('missing.txt', read=True)])
        value = apply(missing)
        record('failed_resolution_retains_scoped_policy', value, 'Err' in value and ready(body(get(first)), first, 1))
        second = policy('2', 1, first['file_protection_policy']['targets'])
        value = apply(dict(second, expected_generation=0))
        record('stale_generation_rejected', value, value.get('Err', {}).get('code') == 'generation_conflict')
        record('new_scoped_version_enforced', body(apply(second)), ready(body(get(second)), second, 2))
        value = body(call({'command': 'detach_cgroup_file_policy', 'params': {
            'registration_id': registered['registration_id'], 'binding_id': first['binding_id'], 'expected_generation': 1}}))
        record('old_detach_is_terminal_only', value, value['state'] == 'detached' and not value['policy_committed'])
        operation('old_detach_does_not_remove_new_read_rule', 'read', 'read.txt')
        operation('old_detach_does_not_remove_new_write_rule', 'held_write', 'write.txt')
        versions = audit()
        record('audit_preserves_old_and_new_binding_versions', versions,
               {event['binding_id'] for event in versions['events']} >= {first['binding_id'], second['binding_id']})
        trees = []
        for name, read in [('read-tree', True), ('write-tree', False)]:
            trees.append(item(name, read=read, write=not read, directory=True, exclusions=[
                {'path': '/' + name + '/skip.txt', 'kind': 'exact_entry'},
                {'path': '/' + name + '/excluded', 'kind': 'directory_subtree'}]))
        operation('prepare_directory_read_fd', 'prepare_held', 'read-tree/file.txt', deny=False)
        operation('prepare_directory_write_fd', 'prepare_held', 'write-tree/file.txt', deny=False, write=True)
        third = policy('3', 2, trees)
        record('directory_scoped_policy_enforced', body(apply(third)), ready(body(get(third)), third, 3))
        for directory, action in [('read-tree', 'read'), ('write-tree', 'append')]:
            operation(directory + '_existing_denied', action, directory + '/file.txt')
            (view / directory / 'new.txt').write_bytes(b'new')
            operation(directory + '_future_denied', action, directory + '/new.txt', mode='fork')
            operation(directory + '_exact_exclusion_allowed', action, directory + '/skip.txt', deny=False)
            operation(directory + '_subtree_exclusion_allowed', action, directory + '/excluded/file.txt', deny=False)
            operation(directory + '_listing_allowed', 'list', directory, deny=False)
        operation('directory_preexisting_read_fd_denied', 'held_custom_read', 'read-tree/file.txt')
        operation('directory_preexisting_write_fd_denied', 'held_custom_write', 'write-tree/file.txt')
        operation('directory_preexisting_truncate_fd_denied', 'held_custom_truncate', 'write-tree/file.txt')
        operation('directory_read_only_allows_write', 'append', 'read-tree/file.txt', deny=False)
        operation('directory_write_only_allows_read', 'read', 'write-tree/file.txt', deny=False)
        operation('removed_exact_read_rule_allows_held_fd', 'held_read', 'read.txt', deny=False)
        operation('directory_outside_read_allowed', 'read', 'read-tree/file.txt', deny=False, actor=1)
        os.link(str(view / 'read-tree/file.txt'), str(view / 'outside-hardlink'))
        hardlink_update = policy('hardlink', 3, trees)
        value = apply(hardlink_update)
        record('existing_hardlink_update_rejected', value, value.get('Err', {}).get('code') == 'unsupported_policy')
        operation('hardlink_failure_keeps_directory_read', 'read', 'read-tree/file.txt')
        (view / 'outside-hardlink').unlink()
        deep = group
        for index in range(40):
            deep = deep / ('depth-%s' % index)
            deep.mkdir()
        operation('enter_new_deep_descendant', 'migrate', 'control.txt', deny=False, group=str(deep))
        operation('deep_descendant_directory_read_denied', 'read', 'read-tree/file.txt', mode='thread')
        restart()
        fields = dict(line.split(':', 1) for line in Path('/proc/%s/status' % pid()).read_text().splitlines() if ':' in line)
        worker_profile = {key: fields[key].strip() for key in ['CapEff', 'CapBnd', 'NoNewPrivs']}
        record('worker_restart_retains_capability_profile', worker_profile, worker_profile == profile)
        record('scoped_state_survives_worker_restart', body(get(third)), ready(body(get(third)), third, 3))
        operation('directory_write_survives_restart', 'append', 'write-tree/file.txt')
        restart_audit = audit()
        record('audit_state_survives_worker_restart', restart_audit,
               restart_audit['next_sequence'] >= audit_cursor and restart_audit['malformed_events'] == 0
               and any(event['binding_id'] == third['binding_id'] for event in restart_audit['events']))
        fourth = policy('4', 3, trees)
        call({'command': 'apply_cgroup_file_policy', 'params': fourth}, lost=True)
        deadline = time.monotonic() + 5
        while 'Ok' not in get(fourth) and time.monotonic() < deadline:
            time.sleep(0.02)
        record('lost_reply_scoped_commit_reconciles', body(get(fourth)), ready(body(get(fourth)), fourth, 4))
        record('lost_reply_scoped_retry_same_generation', body(apply(fourth)), ready(body(get(fourth)), fourth, 4))
        new_group = root / 'recreated-container'
        new_group.mkdir()
        new_target = dict(target, cgroup_id=str(new_group.stat().st_ino), container_id='synthetic-recreated-syscall')
        temporary = run / 'deployment.next'
        temporary.write_text(json.dumps({'version': 1, 'trusted_uid': os.geteuid(), 'targets': [
            {'target': new_target, 'directory': str(new_group), 'view': str(view)}]}))
        temporary.chmod(0o600)
        os.replace(str(temporary), str(config))
        new_registered = body(call({'command': 'register_cgroup_target', 'params': {
            key: new_target[key] for key in ['kernel_boot_id', 'hierarchy', 'cgroup_id']}}))
        new_policy = policy('new-container', 0, [item('read.txt', read=True)], new_registered['registration_id'])
        record('refreshed_container_scoped_policy_enforced', body(apply(new_policy)), ready(body(get(new_policy)), new_policy, 1))
        operation('move_outside_actor_into_new_container', 'migrate', 'control.txt', deny=False, actor=1, group=str(new_group))
        operation('refreshed_container_read_denied', 'read', 'read.txt', actor=1)
        operation('original_container_still_protected', 'read', 'read-tree/file.txt')
        for selected, generation in [(new_policy, 1), (fourth, 4)]:
            value = body(call({'command': 'detach_cgroup_file_policy', 'params': {
                'registration_id': selected['registration_id'], 'binding_id': selected['binding_id'], 'expected_generation': generation}}))
            record('explicit_scoped_detach_' + str(generation), value, value['state'] == 'detached' and not value['policy_committed'])
        operation('explicit_detach_allows_read', 'read', 'read-tree/file.txt', deny=False)
        operation('explicit_detach_allows_append', 'append', 'write-tree/file.txt', deny=False)
        operation('explicit_detach_allows_held_write', 'held_write', 'write.txt', deny=False)
        operation('explicit_detach_allows_held_truncate', 'held_truncate', 'write.txt', deny=False)
        operation('explicit_detach_allows_directory_held_read', 'held_custom_read', 'read-tree/file.txt', deny=False)
        operation('explicit_detach_allows_directory_held_write', 'held_custom_write', 'write-tree/file.txt', deny=False)

        # 真正销毁旧根并在同名路径重建，不能只用并存的两个容器证明生命周期接入。
        fifth = policy('before-recreation', 4, trees)
        record('activate_before_real_container_recreation', body(apply(fifth)), ready(body(get(fifth)), fifth, 5))
        operation('move_owned_actor_out_before_root_removal', 'migrate', 'control.txt', deny=False, group=str(outside))
        while deep != group:
            parent = deep.parent
            deep.rmdir()
            deep = parent
        group.rmdir()
        old_state = body(get(fifth))
        record('destroyed_old_container_is_not_ready', old_state,
               old_state['state'] == 'degraded' and not old_state['coverage_ready'])
        group.mkdir()
        rebuilt_target = dict(target, cgroup_id=str(group.stat().st_ino), container_id='synthetic-recreated-same-path')
        record('same_path_has_new_kernel_identity', {'old': target['cgroup_id'], 'new': rebuilt_target['cgroup_id']},
               rebuilt_target['cgroup_id'] != target['cgroup_id'])
        value = call(register)
        record('old_identity_at_reused_path_rejected', value, value.get('Err', {}).get('code') == 'target_stale')
        temporary.write_text(json.dumps({'version': 1, 'trusted_uid': os.geteuid(), 'targets': [
            {'target': rebuilt_target, 'directory': str(group), 'view': str(view)}]}))
        temporary.chmod(0o600)
        os.replace(str(temporary), str(config))
        rebuilt = body(call({'command': 'register_cgroup_target', 'params': {
            key: rebuilt_target[key] for key in ['kernel_boot_id', 'hierarchy', 'cgroup_id']}}))
        record('recreated_same_path_registers_without_restart', rebuilt,
               rebuilt['registration_id'] != registered['registration_id'] and rebuilt['cgroup_id'] == rebuilt_target['cgroup_id'])
        restored_policy = policy('after-recreation', 0, trees, rebuilt['registration_id'])
        record('recreated_container_policy_enforced', body(apply(restored_policy)),
               ready(body(get(restored_policy)), restored_policy, 1))
        operation('owned_actor_enters_recreated_container', 'migrate', 'control.txt', deny=False, group=str(group))
        operation('recreated_container_read_denied', 'held_custom_read', 'read-tree/file.txt')
        operation('recreated_container_write_denied', 'held_custom_write', 'write-tree/file.txt')
        value = body(call({'command': 'detach_cgroup_file_policy', 'params': {
            'registration_id': fifth['registration_id'], 'binding_id': fifth['binding_id'], 'expected_generation': 5}}))
        record('destroyed_old_binding_detaches_explicitly', value, value['state'] == 'detached' and not value['policy_committed'])
        value = call({'command': 'release_cgroup_target', 'params': {'registration_id': fifth['registration_id']}})
        record('destroyed_old_registration_released', value, value.get('Ok', {}).get('data', {}).get('response') == 'released')
        operation('old_release_does_not_remove_recreated_policy', 'held_custom_read', 'read-tree/file.txt')
        value = body(call({'command': 'detach_cgroup_file_policy', 'params': {
            'registration_id': restored_policy['registration_id'], 'binding_id': restored_policy['binding_id'], 'expected_generation': 1}}))
        record('recreated_binding_detaches_explicitly', value, value['state'] == 'detached' and not value['policy_committed'])
        operation('recreated_binding_detach_allows_read', 'held_custom_read', 'read-tree/file.txt', deny=False)
        loss_policy = policy('audit-loss', 1, [item('read.txt', read=True)], rebuilt['registration_id'])
        record('audit_loss_fixture_policy_active', body(apply(loss_policy)), ready(body(get(loss_policy)), loss_policy, 2))
        # 只停止本夹具自有Sight消费者，业务演员照常执行；验证审计丢失不改变拒绝结果。
        os.kill(holder.pid, signal.SIGSTOP)
        try:
            burst = actors[0].command({'action': 'burst_held_read', 'file': 'read.txt', 'count': 512})
        finally:
            os.kill(holder.pid, signal.SIGCONT)
        record('audit_overflow_does_not_weaken_denial', burst, burst.get('denied') == burst.get('count') == 512)
        loss = audit()
        record('kernel_audit_loss_is_explicit', loss, loss['kernel_dropped'] > 0)
        status = body(get(loss_policy))
        record('audit_loss_does_not_fake_audit_ready_or_lose_enforcement', status,
               status['audit_ready'] is False and ready(status, loss_policy, 2))
        record('bounded_audit_history_does_not_claim_complete', audit(), audit()['history_lost'])
        value = body(call({'command': 'detach_cgroup_file_policy', 'params': {
            'registration_id': loss_policy['registration_id'], 'binding_id': loss_policy['binding_id'], 'expected_generation': 2}}))
        record('audit_loss_still_allows_explicit_detach', value, value['state'] == 'detached' and not value['policy_committed'])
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
        report['cleanup'] = 'Owned holder/actors exited; non-pinned hooks unloaded; synthetic evidence and empty cgroups retained'
        (run / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps({'state': report['state'], 'passed': sum(row['passed'] for row in report['rows']),
                          'total': len(report['rows']), 'report': str(run / 'result.json')}), flush=True)
    return 0 if report['state'] == 'verified' else 1


if __name__ == '__main__':
    binary = Path(sys.argv[1]).resolve()
    if len(sys.argv) == 3 and sys.argv[2] == '--v2':
        import shlex
        mount = Path('/data') / ('sight-syscall-cgroup2-' + uuid.uuid4().hex[:12])
        mount.mkdir()
        command = 'mount -t cgroup2 none {} && exec python3 {} {} --v2-mounted {}'.format(
            shlex.quote(str(mount)), shlex.quote(str(Path(__file__).resolve())), shlex.quote(str(binary)), shlex.quote(str(mount)))
        sys.exit(subprocess.run(['unshare', '--mount', '--propagation', 'private', 'sh', '-c', command]).returncode)
    elif len(sys.argv) == 4 and sys.argv[2] == '--v2-mounted':
        sys.exit(verify(binary, 'v2_unified', Path(sys.argv[3])))
    elif len(sys.argv) == 2:
        sys.exit(verify(binary))
    else:
        raise SystemExit('usage: cgroup_syscall_native_live.py <enforcer-binary> [--v2]')
