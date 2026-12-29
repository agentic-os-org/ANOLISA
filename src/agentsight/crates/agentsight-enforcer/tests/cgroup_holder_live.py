#!/usr/bin/env python3
"""同sidecar持有者/工作进程重启真机验证，不代表成功apply或整个sidecar恢复。"""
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
    run = Path('/data') / ('sight-cgroup-holder-' + uuid.uuid4().hex[:12])
    run.mkdir(mode=0o700)
    root = mount_root / run.name
    root.mkdir()
    group = root / 'container'
    group.mkdir()
    view = run / 'view'
    view.mkdir()
    (view / 'synthetic').write_text('synthetic')
    config = run / 'deployment.json'
    target = {'registration_id': str(uuid.uuid4()), 'kernel_boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
              'pod_uid': str(uuid.uuid4()), 'container_id': 'holder-synthetic-not-ACS', 'hierarchy': hierarchy,
              'cgroup_id': str(group.stat().st_ino), 'root_level': 2, 'include_descendants': True, 'file_view_generation': 1}
    config.write_text(json.dumps({'version': 1, 'trusted_uid': os.geteuid(), 'targets': [
        {'target': target, 'directory': str(group), 'view': str(view)}]}))
    config.chmod(0o600)
    path = run / 'control.sock'
    report = {'scope': 'worker restart with live Sight holder; no successful apply or whole-sidecar claim',
              'kernel': os.uname().release, 'hierarchy': hierarchy, 'rows': [], 'state': 'running'}
    parent = None
    last_worker = None

    def record(case, actual, passed):
        report['rows'].append({'case': case, 'actual': actual, 'passed': bool(passed)})
        (run / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps(report['rows'][-1], ensure_ascii=False), flush=True)

    def call(operation, cgroup=True):
        command = {'command': 'cgroup', 'params': {'operation': operation}} if cgroup else operation
        request = {'protocol_version': 5, 'request_id': str(uuid.uuid4()), 'command': command}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(5)
            stream.connect(str(path))
            stream.sendall(json.dumps(request).encode() + b'\n')
            data = b''
            while b'\n' not in data:
                part = stream.recv(8192)
                if not part or len(data) + len(part) > 1024 * 1024:
                    raise RuntimeError('response truncated or oversized')
                data += part
        reply = json.loads(data.split(b'\n', 1)[0])
        if reply['request_id'] != request['request_id']:
            raise RuntimeError('response correlation mismatch')
        return reply['result']

    def worker_pid():
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(2)
            stream.connect(str(path))
            return struct.unpack('3i', stream.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]

    def wait_for_worker(previous=None):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if parent.poll() is not None:
                raise RuntimeError('Sight holder unexpectedly exited')
            try:
                pid = worker_pid()
                if pid != previous:
                    call({'command': 'get_capabilities'})
                    return pid
            except (OSError, RuntimeError):
                pass
            time.sleep(0.05)
        raise RuntimeError('worker restart timed out')

    def assert_child(pid):
        lines = Path('/proc/%s/status' % pid).read_text().splitlines()
        ppid = int(next(line.split()[1] for line in lines if line.startswith('PPid:')))
        if ppid != parent.pid:
            raise RuntimeError('refusing to signal a process not owned by this holder fixture')

    def memory(pid):
        text = Path('/proc/%s/smaps_rollup' % pid).read_text()
        return {line.split(':')[0]: int(line.split()[1]) for line in text.splitlines()
                if line.startswith(('Rss:', 'Pss:'))}

    def bpf_maps(pid):
        maps = {}
        for entry in Path('/proc/%s/fdinfo' % pid).iterdir():
            fields = dict(line.split(':', 1) for line in entry.read_text().splitlines() if ':' in line)
            if 'map_id' not in fields:
                continue
            identity = int(fields['map_id'])
            query = subprocess.run(['bpftool', '-j', 'map', 'show', 'id', str(identity)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
            if query.returncode != 0:
                raise RuntimeError('cannot measure owned BPF map')
            value = json.loads(query.stdout)
            if isinstance(value, list):
                value = value[0]
            maps[identity] = value
        return list(maps.values())

    try:
        resource.setrlimit(resource.RLIMIT_MEMLOCK, (64 * 1024 * 1024, 64 * 1024 * 1024))
        env = dict(os.environ, AGENTSIGHT_CGROUP_CONFIG=str(config), AGENTSIGHT_ENFORCER_SOCKET=str(path))
        # Shared deployment settings must not opt a plain cgroup holder into sessions.
        env.pop('AGENTSIGHT_SESSION_ENABLED', None)
        env.update(AGENTSIGHT_SESSION_CONFIG=str(run / 'absent.json'), AGENTSIGHT_SESSION_BOOTSTRAP_FD='invalid')
        with (run / 'holder.log').open('w') as log:
            parent = subprocess.Popen([str(binary)], stdout=log, stderr=log, env=env)
        last_worker = wait_for_worker()
        assert_child(last_worker)
        invalid_socket = run / 'forged-worker.sock'
        forged_env = dict(os.environ, AGENTSIGHT_CGROUP_WORKER='1',
                          AGENTSIGHT_CGROUP_TRUSTED_UID=str(os.geteuid()), AGENTSIGHT_ENFORCER_SOCKET=str(invalid_socket))
        forged_env.pop('AGENTSIGHT_CGROUP_CONFIG', None)
        forged = subprocess.run([str(binary)], env=forged_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        record('worker_without_parent_channel_fails_closed', {'returncode': forged.returncode},
               forged.returncode > 0 and not invalid_socket.exists())
        record('separate_holder_and_worker', {'holder': parent.pid, 'worker': last_worker}, parent.pid != last_worker)
        caps = call({'command': 'get_capabilities'})
        session = call({'command': 'session', 'params': {'command': 'get_capabilities'}})
        coverage = session['Ok']['data']['data']['data']
        record('session_settings_ignored_by_default', coverage,
               not coverage['file_syscalls'] and not coverage['shell_inheritance'])
        fields = caps['Ok']['data']['data']
        record('process_recovery_not_sidecar_recovery', caps,
               fields['enforcer_restart_recovery'] and not fields['pinned_restart_recovery']
               and 'nonfreezing_admission_unavailable' in fields['gaps'])
        register = {'command': 'register_cgroup_target', 'params': {
            key: target[key] for key in ['kernel_boot_id', 'hierarchy', 'cgroup_id']}}
        registered = call(register)['Ok']['data']['data']
        record('minimal_registration', registered, registered['cgroup_id'] == target['cgroup_id'])
        snapshots = {'holder': memory(parent.pid), 'worker': memory(last_worker)}
        record('actual_idle_process_memory_kib', snapshots,
               all(value['Rss'] > 0 and value['Pss'] > 0 for value in snapshots.values()))
        maps = bpf_maps(parent.pid)
        record('owned_bpf_map_allocation', maps, len(maps) == 8
               and all(int(value.get('bytes_memlock', 0)) > 0 for value in maps))
        duplicate = subprocess.run([str(binary)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=10)
        record('duplicate_holder_rejected_before_kernel_initialization',
               {'returncode': duplicate.returncode, 'stderr': duplicate.stderr.decode(errors='replace')},
               duplicate.returncode != 0 and b'Sight holder active' not in duplicate.stderr)
        record('duplicate_does_not_change_registration', call(register)['Ok']['data']['data'],
               call(register)['Ok']['data']['data'] == registered)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.connect(str(path))
            stream.sendall(b'{"protocol_version":5')
        again = call(register)['Ok']['data']['data']
        record('partial_external_frame_does_not_change_registration', again, again == registered)
        policy = {'registration_id': registered['registration_id'], 'binding_id': str(uuid.uuid4()),
                  'policy_id': 'fixture', 'policy_revision': '1', 'expected_generation': 0, 'policy_mode': 'enforce',
                  'file_protection_policy': {'version': 1, 'topology_mode': 'static_at_apply', 'targets': [
                      {'path': '/synthetic', 'kind': 'exact_file', 'protections': {
                          'read': True, 'ordinary_write': False, 'delete': False}, 'exclusions': []}]}}
        value = call({'command': 'apply_cgroup_file_policy', 'params': policy})
        record('unsupported_admission_not_fake_enforced', value, value.get('Err', {}).get('code') == 'unsupported_environment'
               and 'nonfreezing mapping admission unavailable' in value.get('Err', {}).get('message', ''))
        record('business_rejection_keeps_relay_healthy', call(register)['Ok']['data']['data'],
               call(register)['Ok']['data']['data'] == registered)
        if env.get('ACTPLANE_PINNED_PROFILE') == 'cgroup-only':
            worker_maps = bpf_maps(last_worker)
            record('no_pid_maps_in_worker', worker_maps, not worker_maps)
            for command in ('health', 'list_bindings', 'subscribe_security_events'):
                value = call({'command': command}, cgroup=False)
                record('reject_pid_' + command, value, value.get('Err', {}).get('code') == 'unsupported_environment')
        else:
            value = call({'command': 'list_bindings'}, cgroup=False)
            record('old_pid_binding_command_still_reachable', value, value['Ok']['response'] == 'bindings')
        for index, signum in enumerate([signal.SIGKILL, signal.SIGINT]):
            previous = last_worker
            assert_child(previous)
            os.kill(previous, signum)
            last_worker = wait_for_worker(previous)
            assert_child(last_worker)
            record('worker_restarted_%s' % index, {'old': previous, 'new': last_worker}, last_worker != previous)
            value = call(register)['Ok']['data']['data']
            record('same_registration_after_restart_%s' % index, value, value == registered)
            value = call({'command': 'list_bindings'})
            record('no_fake_binding_after_restart_%s' % index, value, value['Ok']['data']['data'] == [])
        value = call({'command': 'release_cgroup_target', 'params': {'registration_id': registered['registration_id']}})
        record('explicit_release', value, value['Ok']['data']['response'] == 'released')
        previous = last_worker
        assert_child(previous)
        os.kill(previous, signal.SIGKILL)
        last_worker = wait_for_worker(previous)
        value = call(register)
        record('released_tombstone_survives_restart', value, value.get('Err', {}).get('code') == 'target_stale')
        assert_child(last_worker)
        os.kill(parent.pid, signal.SIGKILL)
        parent.wait(timeout=5)
        deadline = time.monotonic() + 5
        stopped = False
        while time.monotonic() < deadline:
            try:
                text = Path('/proc/%s/status' % last_worker).read_text()
                if '\nState:\tZ' in text:
                    stopped = True
                    break
            except FileNotFoundError:
                stopped = True
                break
            time.sleep(0.05)
        record('holder_loss_stops_orphan_worker', {'stopped': stopped}, stopped)
        try:
            call({'command': 'get_capabilities'})
            unavailable = False
        except (OSError, RuntimeError):
            unavailable = True
        record('holder_loss_cannot_claim_ready', {'unavailable': unavailable}, unavailable)
        report['state'] = 'verified' if all(row['passed'] for row in report['rows']) else 'failed'
    except Exception as error:
        report['state'] = 'blocked_or_failed'
        report['error'] = str(error)
    finally:
        if parent and parent.poll() is None:
            parent.send_signal(signal.SIGINT)
            try:
                parent.wait(timeout=10)
            except subprocess.TimeoutExpired:
                parent.kill()
                parent.wait()
        report['cleanup'] = 'Owned holder exited; worker has parent-death protection; synthetic files and cgroups retained'
        (run / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps({'state': report['state'], 'passed': sum(row['passed'] for row in report['rows']),
                          'total': len(report['rows']), 'report': str(run / 'result.json')}), flush=True)
    return 0 if report['state'] == 'verified' else 1


if __name__ == '__main__':
    binary = Path(sys.argv[1]).resolve()
    if len(sys.argv) == 3 and sys.argv[2] == '--v2':
        import shlex
        mount = Path('/data') / ('sight-holder-cgroup2-' + uuid.uuid4().hex[:12])
        mount.mkdir()
        command = 'mount -t cgroup2 none {} && exec python3 {} {} --v2-mounted {}'.format(
            shlex.quote(str(mount)), shlex.quote(str(Path(__file__).resolve())),
            shlex.quote(str(binary)), shlex.quote(str(mount)))
        sys.exit(subprocess.run(['unshare', '--mount', '--propagation', 'private', 'sh', '-c', command]).returncode)
    elif len(sys.argv) == 4 and sys.argv[2] == '--v2-mounted':
        sys.exit(verify(binary, 'v2_unified', Path(sys.argv[3])))
    elif len(sys.argv) == 2:
        sys.exit(verify(binary))
    else:
        raise SystemExit('usage: cgroup_holder_live.py <enforcer-binary> [--v2]')
