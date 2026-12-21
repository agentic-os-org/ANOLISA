#!/usr/bin/env python3
"""私有bpffs上的对象核验与无清场接管测试，不代表崩溃间隙的完整恢复保证。"""
import importlib.util
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
import uuid


spec = importlib.util.spec_from_file_location(
    'fixture', Path(__file__).with_name('cgroup_file_guard_live.py'))
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


def verify(binary):
    run = Path('/data') / ('sight-cgroup-recovery-' + uuid.uuid4().hex[:12])
    run.mkdir(mode=0o700)
    pins = run / 'pins'
    pins.mkdir(mode=0o700)
    # 主入口先隔离mount namespace；所有pins仅属于这个新的bpffs实例。
    subprocess.run(['mount', '-t', 'bpf', 'bpf', str(pins)], check=True)
    pins.chmod(0o700)
    root = Path('/sys/fs/cgroup/memory') / run.name
    root.mkdir()
    group = root / 'a'
    group.mkdir()
    base = run / 'files'
    base.mkdir()
    names = ['read.txt', 'write.txt', 'delete.txt', 'control.txt']
    for name in names:
        (base / name).write_bytes(b'synthetic' * 1024)
    report = {'scope': 'verified-object takeover while old Sight holder remains alive; not crash-gap recovery',
              'kernel': os.uname().release, 'rows': [], 'state': 'running'}
    processes = []

    def record(case, actual, passed):
        report['rows'].append({'case': case, 'actual': actual, 'passed': bool(passed)})
        (run / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps(report['rows'][-1], ensure_ascii=False), flush=True)

    try:
        resource.setrlimit(resource.RLIMIT_MEMLOCK, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))
        namespace = ['unshare', '--pid', '--fork', '--mount-proc', '--mount', '--propagation', 'private']
        actor = fixture.Process(namespace + ['python3', str(Path(__file__).with_name(
            'cgroup_file_guard_live.py')), '--worker', str(base), str(group)], run / 'actor.log')
        processes.append(actor)
        actor.read()
        writer = fixture.Process([str(binary)], run / 'writer.log')
        processes.append(writer)
        value = writer.read()
        record('writer_loaded', value, value.get('phase') == 'ready')
        registered = writer.command({'action': 'register', 'name': 'a', 'path': str(group),
                                     'level': 2, 'kernel': True})
        record('actual_target_registered', registered, registered.get('ok'))
        value = writer.command({'action': 'pin', 'path': str(pins)})
        record('private_kernel_pins', value, value.get('pinned'))
        protected = [str(base / name) for name in names[:3]]
        committed = writer.command({'action': 'apply', 'name': 'a', 'expected': 0,
                                    'files': [{'path': path, 'protections': {
                                        'read': True, 'ordinary_write': True, 'delete': True}}
                                              for path in protected]})
        record('component_commit', committed, committed.get('generation') == 1)
        before = writer.command({'action': 'kernel_state'})
        try:
            pins.chmod(0o755)
            rejected = subprocess.run([str(binary)], input=b'', stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      env=dict(os.environ, SIGHT_FIXTURE_REOPEN_PINS=str(pins)), timeout=15)
            reason = rejected.stderr.decode(errors='replace')
            record('non_private_pins_rejected', {'returncode': rejected.returncode, 'reason': reason},
                   rejected.returncode != 0 and 'private owned bpffs directory required' in reason)
            value = writer.command({'action': 'kernel_state'})
            record('rejected_open_preserves_kernel_state', value, value == before)
        finally:
            pins.chmod(0o700)
        # 仅隐藏本夹具新钩子的pin路径，原writer引用和另名pin继续保活，不删除任何对象。
        newest_link, retained_link = pins / 'link-11', pins / 'retained-new-hook'
        newest_link.rename(retained_link)
        try:
            rejected = subprocess.run([str(binary)], input=b'', stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      env=dict(os.environ, SIGHT_FIXTURE_REOPEN_PINS=str(pins)), timeout=15)
            record('missing_truncation_hook_rejects_adoption', {'returncode': rejected.returncode}, rejected.returncode != 0)
            value = writer.command({'action': 'kernel_state'})
            record('missing_hook_failure_preserves_kernel_state', value, value == before)
            value = actor.command({'action': 'held_write'})
            record('missing_hook_failure_preserves_real_denial', value, value.get('errno') == 1)
        finally:
            retained_link.rename(newest_link)
        reader = fixture.Process(['env', 'SIGHT_FIXTURE_REOPEN_PINS=' + str(pins), str(binary)],
                                 run / 'reader.log')
        processes.append(reader)
        value = reader.read()
        record('existing_links_verified_without_reattach', value, value.get('phase') == 'ready')
        expected = reader.command({'action': 'kernel_state'})
        request = {'action': 'restore', 'name': 'a', 'path': str(group),
                   'target': registered['target'], 'generation': committed['generation'],
                   'transaction_id': committed['transaction_id'], 'files': protected}
        for case, changes in [
                ('wrong_transaction', {'transaction_id': str(uuid.uuid4())}),
                ('wrong_generation', {'generation': 2}),
                ('missing_objects', {'files': []}),
                ('wrong_object', {'files': protected[1:] + [str(base / 'control.txt')]})]:
            invalid = dict(request, **changes)
            value = reader.command(invalid)
            record(case + '_rejected', value, not value.get('ok'))
            value = reader.command({'action': 'kernel_state'})
            record(case + '_preserves_pinned_state', value, value == expected)
            value = reader.command({'action': 'status'})
            record(case + '_has_no_fake_restored_binding', value, value.get('committed') == 0)
        value = reader.command(request)
        record('matching_objects_restore', value, value.get('ok'))
        value = reader.command({'action': 'kernel_state'})
        record('restore_does_not_rewrite_policy', value, value == expected)
        writer.close()
        for action, name in [('read', 'read.txt'), ('append', 'write.txt'), ('delete', 'delete.txt')]:
            value = actor.command({'action': action, 'file': name})
            record('writer_exit_retains_' + action, value, value.get('errno') == 1)
        value = actor.command({'action': 'append', 'file': 'control.txt'})
        record('unprotected_control_still_allowed', value, value.get('ok'))
        value = reader.command({'action': 'detach', 'name': 'a', 'expected': 1})
        record('restored_binding_detaches_explicitly', value, value.get('ok'))
        value = actor.command({'action': 'read', 'file': 'read.txt'})
        record('explicit_detach_allows', value, value.get('ok'))
        report['state'] = 'verified' if all(row['passed'] for row in report['rows']) else 'failed'
    except Exception as error:
        report['state'] = 'blocked_or_failed'
        report['error'] = str(error)
    finally:
        for process in reversed(processes):
            process.close()
        report['cleanup'] = 'Owned processes exited; private bpffs disappears with the test mount namespace; synthetic files and empty cgroups retained'
        (run / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps({'state': report['state'], 'passed': sum(row['passed'] for row in report['rows']),
                          'total': len(report['rows']), 'report': str(run / 'result.json')}), flush=True)
    return 0 if report['state'] == 'verified' else 1


if __name__ == '__main__':
    binary = Path(sys.argv[1]).resolve()
    if len(sys.argv) == 3 and sys.argv[2] == '--private-mount':
        sys.exit(verify(binary))
    if len(sys.argv) != 2:
        raise SystemExit('usage: cgroup_recovery_live.py <compiled-example>')
    sys.exit(subprocess.run(['unshare', '--mount', '--propagation', 'private', 'python3',
                             str(Path(__file__).resolve()), str(binary), '--private-mount']).returncode)
