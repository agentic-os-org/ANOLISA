#!/usr/bin/env python3
"""有界目录执行真机测试；只操作新的cgroup和合成树，不替换服务。"""
import importlib.util
import json
import resource
import shlex
import sys
import uuid
from pathlib import Path

spec = importlib.util.spec_from_file_location('fixture', Path(__file__).with_name('cgroup_file_guard_live.py'))
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
run = Path('/data') / ('sight-cgroup-tree-' + uuid.uuid4().hex[:12])
run.mkdir()
root = Path('/sys/fs/cgroup/memory') / run.name
root.mkdir()
a, b = root / 'a', root / 'b'
a.mkdir()
b.mkdir()
base = run / 'files'
base.mkdir()
for name in ['read.txt', 'write.txt', 'delete.txt', 'control.txt']:
    (base / name).write_bytes(b'synthetic' * 1024)
(base / 'tree' / 'excluded').mkdir(parents=True)
(base / 'tree' / 'existing.txt').write_bytes(b'synthetic')
(base / 'tree' / 'excluded' / 'allow.txt').write_bytes(b'synthetic')
namespace = ['unshare', '--pid', '--fork', '--mount-proc', '--mount', '--propagation', 'private']
processes = []
report = {'scope': 'same-mount directory-subtree component test, not production coverage', 'rows': [], 'state': 'running'}


def record(name, actual, passed):
    report['rows'].append({'case': name, 'actual': actual, 'passed': passed})
    (run / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps(report['rows'][-1], ensure_ascii=False), flush=True)


try:
    resource.setrlimit(resource.RLIMIT_MEMLOCK, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))
    actors = []
    for index, group in enumerate([a, b]):
        actor = fixture.Process(namespace + ['python3', str(Path(__file__).with_name('cgroup_file_guard_live.py')), '--worker', str(base), str(group)], run / ('actor-%s.log' % index))
        processes.append(actor)
        actor.read()
        actors.append(actor)
    scoped = run / 'scoped-cgroup'
    scoped.mkdir()
    command = 'mount --bind {} {} && exec {}'.format(shlex.quote(str(a)), shlex.quote(str(scoped)), shlex.quote(str(Path(sys.argv[1]).resolve())))
    loader = fixture.Process(namespace + ['sh', '-c', command], run / 'loader.log')
    processes.append(loader)
    record('all_hooks_loaded', loader.read(), True)
    ordinary = loader.command({'action': 'register', 'name': 'scoped-ordinary', 'path': str(scoped), 'level': 2})
    record('scoped_bind_needs_kernel_verification', ordinary, ordinary.get('ok') is False)
    registered = loader.command({'action': 'register', 'name': 'a', 'path': str(scoped), 'level': 2, 'kernel': True})
    record('register', registered, registered.get('ok') is True)
    policy = {'version': 1, 'topology_mode': 'static_at_apply', 'targets': [{
        'path': '/tree', 'kind': 'directory_tree', 'protections': {'read': True, 'ordinary_write': True, 'delete': True},
        'exclusions': [{'path': '/tree/excluded', 'kind': 'directory_subtree'}]}]}
    apply = loader.command({'action': 'apply_structured', 'name': 'a', 'expected': 0, 'view': str(base), 'policy': policy})
    record('tree_apply', apply, apply.get('generation') == 1)
    for path in ['tree/existing.txt', 'tree/new.txt', 'tree/new-dir/new.txt']:
        (base / path).parent.mkdir(parents=True, exist_ok=True)
        if not (base / path).exists(): (base / path).write_bytes(b'new')
        for mode in ['root', 'fork', 'thread']:
            for action in ['read', 'append', 'delete']:
                value = actors[0].command({'action': action, 'file': path, 'mode': mode})
                record(path + ':' + mode + ':' + action, value, value.get('errno') == 1)
    (base / 'tree' / 'empty').mkdir()
    for operation in [
            {'action': 'symlink', 'file': 'tree/escape'},
            {'action': 'link', 'file': 'control.txt', 'destination': 'tree/imported'},
            {'action': 'link', 'file': 'tree/new.txt', 'destination': 'exported'},
            {'action': 'rename', 'file': 'tree/new-dir'},
            {'action': 'rmdir', 'file': 'tree/empty'}]:
        value = actors[0].command(operation)
        record('tree-alias-or-directory:' + operation['action'] + ':' + operation['file'], value, value.get('errno') == 1)
    for path in ['tree/excluded/allow.txt', 'tree/excluded/new.txt']:
        (base / path).write_bytes(b'allowed')
        for action in ['read', 'append', 'delete']:
            value = actors[0].command({'action': action, 'file': path})
            record('excluded:' + path + ':' + action, value, value.get('ok') is True)
    value = actors[1].command({'action': 'read', 'file': 'tree/new.txt'})
    record('unregistered_container_allows', value, value.get('ok') is True)
    invalid = json.loads(json.dumps(policy))
    invalid['targets'][0].update(path='/tree/new.txt', kind='exact_file')
    value = loader.command({'action': 'apply_structured', 'name': 'a', 'expected': 1, 'view': str(base), 'policy': invalid})
    record('exact_file_exclusion_keeps_old', value,
           value.get('ok') is False and 'exact target exclusions unsupported' in value.get('error', ''))
    value = actors[0].command({'action': 'read', 'file': 'tree/new.txt'})
    record('old_tree_still_blocks', value, value.get('errno') == 1)
    value = loader.command({'action': 'detach', 'name': 'a', 'expected': 1})
    record('detach', value, value.get('ok') is True)
    value = actors[0].command({'action': 'read', 'file': 'tree/new.txt'})
    record('tree_after_detach_allows', value, value.get('ok') is True)
    report['state'] = 'verified' if all(row['passed'] for row in report['rows']) else 'failed'
except Exception as error:
    report['state'] = 'blocked_or_failed'
    report['error'] = str(error)
finally:
    for process in reversed(processes): process.close()
    report['cleanup'] = 'Owned workers exited, non-pinned hooks unloaded; synthetic files and empty cgroups retained'
    (run / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({'state': report['state'], 'passed': sum(row['passed'] for row in report['rows']), 'total': len(report['rows']), 'report': str(run / 'result.json')}), flush=True)
