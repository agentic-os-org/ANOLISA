#!/usr/bin/env python3
"""有界真机组件验证，仅操作随机测试 cgroup 和合成文件；不代表 ACS 联合验收。"""
import ctypes
import errno
import json
import os
from pathlib import Path
import resource
import select
import subprocess
import sys
import threading
import time
import uuid


def worker(base, group):
    (group / 'cgroup.procs').write_text(str(os.getpid()))
    # 不修改业务的 UID/capability/cgroup 挂载权限，记录实际能力而不是替客户降权。
    read_fd = os.open(str(base / 'read.txt'), os.O_RDONLY)
    write_fd = os.open(str(base / 'write.txt'), os.O_RDWR)
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mmap.restype = ctypes.c_void_p
    libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_long]
    libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    libc.mprotect.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    dormant = libc.mmap(None, 4096, 0, 1, read_fd, 0)
    legacy_writable = libc.mmap(None, 4096, 3, 1, write_fd, 0)
    if dormant == ctypes.c_void_p(-1).value or legacy_writable == ctypes.c_void_p(-1).value:
        raise OSError(ctypes.get_errno(), 'preexisting mapping fixture')

    extra_mappings = []
    held_handles = {}

    def act(req):
        action = req['action']
        path = base / req.get('file', 'read.txt')
        try:
            if action == 'read':
                with path.open('rb') as stream:
                    stream.read(1)
            elif action == 'append':
                with path.open('ab') as stream:
                    stream.write(b'x')
            elif action == 'delete':
                os.unlink(str(path))
            elif action == 'uring_delete':
                process = subprocess.run([req['helper'], str(path), 'async' if req.get('async') else 'normal'],
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8)
                if process.returncode != 0:
                    raise OSError(errno.EIO, 'io_uring fixture failed: ' + process.stderr.decode(errors='replace'))
                result = json.loads(process.stdout.decode())
                result['pid'] = os.getpid()
                return result
            elif action == 'rename':
                os.rename(str(path), str(base / 'renamed.txt'))
            elif action == 'link':
                os.link(str(path), str(base / req.get('destination', 'alias.txt')))
            elif action == 'symlink':
                os.symlink(str(base / 'control.txt'), str(path))
            elif action == 'rmdir':
                os.rmdir(str(path))
            elif action == 'truncate':
                os.truncate(str(path), 1)
            elif action == 'held_read':
                os.lseek(read_fd, 0, os.SEEK_SET)
                os.read(read_fd, 1)
            elif action == 'held_write':
                os.write(write_fd, b'x')
            elif action == 'held_truncate':
                os.ftruncate(write_fd, 1)
            elif action == 'prepare_held':
                key = str(path)
                if key in held_handles:
                    raise ValueError('duplicate held fixture object')
                held_handles[key] = os.open(key, os.O_RDWR if req.get('write') else os.O_RDONLY)
            elif action == 'held_custom_read':
                os.pread(held_handles[str(path)], 1, 0)
            elif action == 'held_custom_write':
                os.pwrite(held_handles[str(path)], b'x', 0)
            elif action == 'held_custom_truncate':
                os.ftruncate(held_handles[str(path)], 1)
            elif action == 'burst_held_read':
                count = int(req.get('count', 512))
                if not 1 <= count <= 512:
                    raise ValueError('bounded audit loss fixture')
                denied = 0
                for _ in range(count):
                    try:
                        os.pread(read_fd, 1, 0)
                    except OSError as error:
                        if error.errno != errno.EPERM:
                            raise
                        denied += 1
                return {'ok': True, 'pid': os.getpid(), 'count': count, 'denied': denied}
            elif action == 'held_pread':
                os.pread(read_fd, 1, 0)
            elif action == 'held_readv':
                os.readv(read_fd, [bytearray(1)])
            elif action == 'held_pwrite':
                os.pwrite(write_fd, b'x', 0)
            elif action == 'held_writev':
                os.writev(write_fd, [b'x'])
            elif action == 'open_truncate':
                fd = os.open(str(path), os.O_WRONLY | os.O_TRUNC)
                os.close(fd)
            elif action == 'list':
                os.listdir(str(path))
            elif action == 'metadata':
                os.stat(str(path))
                os.chmod(str(path), 0o600)
                os.chown(str(path), os.geteuid(), os.getegid())
            elif action == 'bench_io':
                count = int(req.get('count', 200))
                if count < 1 or count > 1000:
                    raise ValueError('small I/O observation limit')
                fd = os.open(str(path), os.O_RDONLY)
                try:
                    started = time.perf_counter()
                    for _ in range(count):
                        os.pread(fd, 1, 0)
                    elapsed = (time.perf_counter() - started) * 1_000_000_000
                finally:
                    os.close(fd)
                return {'ok': True, 'pid': os.getpid(), 'ns_per_call': elapsed / count}
            elif action == 'mmap':
                fd = write_fd if req.get('write') else read_fd
                prot = 2 if req.get('write') else 1
                address = libc.mmap(None, 4096, prot, req.get('flags', 1), fd, 0)
                if address == ctypes.c_void_p(-1).value:
                    raise OSError(ctypes.get_errno(), 'mmap')
                libc.munmap(address, 4096)
            elif action == 'extra_mappings':
                count = int(req.get('count', 0))
                if count < 1 or count > 257 or extra_mappings:
                    raise ValueError('bounded mapping fixture expects 1..257 mappings once')
                for _ in range(count):
                    # 相同文件偏移的重复映射不会合并成一个连续VMA，不读取或修改文件。
                    address = libc.mmap(None, 4096, 1, 1, read_fd, 0)
                    if address == ctypes.c_void_p(-1).value:
                        raise OSError(ctypes.get_errno(), 'mapping capacity fixture')
                    extra_mappings.append(address)
            elif action == 'release_extra_mappings':
                for address in extra_mappings:
                    if libc.munmap(address, 4096):
                        raise OSError(ctypes.get_errno(), 'release mapping capacity fixture')
                extra_mappings.clear()
            elif action == 'mprotect':
                if libc.mprotect(dormant, 4096, 1):
                    raise OSError(ctypes.get_errno(), 'mprotect')
            elif action == 'legacy_mmap_read':
                # 新原生读写夹具在apply前先调用mprotect，把自有dormant映射设为可读。
                ctypes.string_at(dormant, 1)
            elif action == 'legacy_mmap_write':
                ctypes.memmove(legacy_writable, b'Z', 1)
            elif action == 'migrate':
                (Path(req['group']) / 'cgroup.procs').write_text(str(os.getpid()))
            elif action == 'info':
                return {'ok': True, 'pid': os.getpid(), 'pidns': os.stat('/proc/self/ns/pid').st_ino,
                        'caps': [line for line in Path('/proc/self/status').read_text().splitlines()
                                 if line.startswith(('CapEff:', 'CapBnd:', 'NoNewPrivs:'))]}
            else:
                raise ValueError('unknown fixture action')
            return {'ok': True, 'pid': os.getpid()}
        except OSError as error:
            return {'ok': False, 'pid': os.getpid(), 'errno': error.errno,
                    'errno_name': errno.errorcode.get(error.errno)}

    print(json.dumps(act({'action': 'info'})), flush=True)
    for line in sys.stdin:
        req = json.loads(line)
        if req['action'] == 'exit':
            break
        if req.get('mode') == 'fork':
            read_pipe, write_pipe = os.pipe()
            pid = os.fork()
            if pid == 0:
                os.close(read_pipe)
                os.write(write_pipe, json.dumps(act(req)).encode())
                os._exit(0)
            os.close(write_pipe)
            result = json.loads(os.read(read_pipe, 4096))
            os.close(read_pipe)
            os.waitpid(pid, 0)
        elif req.get('mode') == 'thread':
            result = []
            thread = threading.Thread(target=lambda: result.append(act(req)))
            thread.start()
            thread.join()
            result = result[0]
        else:
            result = act(req)
        print(json.dumps(result), flush=True)
    for address in extra_mappings:
        libc.munmap(address, 4096)
    libc.munmap(dormant, 4096)
    libc.munmap(legacy_writable, 4096)
    os.close(read_fd)
    os.close(write_fd)
    for fd in held_handles.values():
        os.close(fd)


class Process:
    def __init__(self, args, log):
        self.log = log.open('w')
        self.p = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log)
        self.buffer = b''

    def read(self):
        deadline = time.monotonic() + 30
        while b'\n' not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.p.stdout], [], [], remaining)[0]:
                raise RuntimeError('fixture timeout')
            part = os.read(self.p.stdout.fileno(), 65536)
            if not part:
                raise RuntimeError('fixture exited; see stderr log')
            self.buffer += part
        line, self.buffer = self.buffer.split(b'\n', 1)
        return json.loads(line)

    def command(self, request):
        if request.get('action') == 'register' and hasattr(self, 'hierarchy'):
            request = dict(request, hierarchy=self.hierarchy)
        self.p.stdin.write((json.dumps(request) + '\n').encode())
        self.p.stdin.flush()
        return self.read()

    def close(self):
        if self.p.poll() is None:
            try:
                self.command({'action': 'exit'})
                self.p.wait(timeout=10)
            except Exception:
                self.p.terminate()
                try:
                    self.p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.p.kill()
                    self.p.wait()
        self.log.close()


def verify(binary, hierarchy='v1_memory', mount_root=Path('/sys/fs/cgroup/memory')):
    run = Path('/data') / ('agentsight-cgroup-component-' + uuid.uuid4().hex[:12])
    run.mkdir()
    root = mount_root / run.name
    root.mkdir()
    groups = [root / name for name in ['a', 'b', 'outside']]
    for group in groups:
        group.mkdir()
    base = run / 'files'
    base.mkdir()
    for name in ['read.txt', 'write.txt', 'delete.txt', 'control.txt']:
        (base / name).write_bytes(b'synthetic' * 1024)
    namespace = ['unshare', '--pid', '--fork', '--mount-proc', '--mount', '--propagation', 'private']
    report = {'kind': 'AgentSight optional component live fixture, not ACS acceptance',
              'kernel': os.uname().release, 'hierarchy': hierarchy, 'rows': [], 'run_dir': str(run), 'state': 'running'}
    processes = []

    def save():
        (run / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))

    def record(case, actual, expected):
        row = {'case': case, 'actual': actual, 'passed': expected(actual)}
        report['rows'].append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)
        save()

    def operations(actor, label, deny, modes=('root',)):
        for mode in modes:
            for action, name in [('read', 'read.txt'), ('append', 'write.txt'), ('delete', 'delete.txt')]:
                actual = actor.command({'action': action, 'file': name, 'mode': mode})
                record(label + ':' + mode + ':' + action, actual,
                       (lambda value: value.get('errno') == 1) if deny else (lambda value: value.get('ok') is True))
                if action == 'delete' and actual.get('ok'):
                    (base / name).write_bytes(b'synthetic' * 1024)
        record(label + ':control', actor.command({'action': 'append', 'file': 'control.txt'}), lambda value: value.get('ok') is True)

    def policy(name, expected, protections=None):
        return {'action': 'apply', 'name': name, 'expected': expected,
                'files': [{'path': str(base / filename), 'protections': protections or
                           {'read': True, 'ordinary_write': True, 'delete': True}}
                          for filename in ['read.txt', 'write.txt', 'delete.txt']]}

    try:
        resource.setrlimit(resource.RLIMIT_MEMLOCK, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))
        actors = []
        for index, group in enumerate(groups):
            actor = Process(namespace + ['python3', str(Path(__file__).resolve()), '--worker', str(base), str(group)], run / ('actor-%s.log' % index))
            processes.append(actor)
            actor.info = actor.read()
            actors.append(actor)
        a, b, outside = actors
        # 5.10 task iterator受调用者PID namespace限制；本预检对照从完整视图运行。
        loader = Process([str(binary)], run / 'loader.log')
        loader.hierarchy = hierarchy
        processes.append(loader)
        ready = loader.read()
        report['actors'] = [actor.info for actor in actors]
        record('all_hooks_attached', ready, lambda value: value.get('phase') == 'ready')
        record('separate_pidns_same_local_pid', report['actors'], lambda value: len({item['pidns'] for item in value}) == 3 and all(item['pid'] == 1 for item in value))
        for name, group in [('a', groups[0]), ('b', groups[1])]:
            record('register_' + name, loader.command({'action': 'register', 'name': name, 'path': str(group), 'level': 2}), lambda value: value.get('ok') and value.get('committed') is False)
        record('register_does_not_activate', loader.command({'action': 'status'}), lambda value: value['committed'] == 0)
        record('actual_fd_allocation_identity', loader.command({'action': 'identities', 'path': str(base / 'read.txt')}),
               lambda value: value.get('ok') and value['inode'] == (base / 'read.txt').stat().st_ino)
        preflight = {'action': 'preflight', 'name': 'a', 'files': [
            {'path': str(base / 'read.txt'), 'mask': 1}, {'path': str(base / 'write.txt'), 'mask': 2}]}
        record('preexisting_mapping_preflight_rejects', loader.command(preflight),
               lambda value: value.get('ok') and value.get('complete') and value.get('unsafe_mappings', 0) >= 2 and not value.get('admitted'))
        record('unmapped_file_preflight_not_false_ready', loader.command({'action': 'preflight', 'name': 'a',
               'files': [{'path': str(base / 'control.txt'), 'mask': 1}]}),
               lambda value: value.get('ok') and value.get('complete') and value.get('unsafe_mappings') == 0
               and value.get('unfrozen_tasks', 0) > 0 and not value.get('admitted'))
        if hierarchy == 'v2_unified':
            # 仅冻结本测试的目标，检测器通过不代表生产提交期间已有冻结租约。
            try:
                (groups[0] / 'cgroup.freeze').write_text('1')
                deadline = time.monotonic() + 5
                while 'frozen 1' not in (groups[0] / 'cgroup.events').read_text():
                    if time.monotonic() >= deadline:
                        raise RuntimeError('synthetic cgroup did not freeze')
                    time.sleep(0.01)
                record('frozen_scope_unmapped_detector_passes', loader.command({
                    'action': 'preflight', 'name': 'a',
                    'files': [{'path': str(base / 'control.txt'), 'mask': 1}]}),
                    lambda value: value.get('ok') and value.get('complete')
                    and not value.get('unknown') and value.get('unfrozen_tasks') == 0
                    and value.get('unsafe_mappings') == 0 and value.get('admitted'))
                record('frozen_scope_existing_mapping_still_rejected', loader.command(preflight),
                       lambda value: value.get('ok') and value.get('complete')
                       and value.get('unfrozen_tasks') == 0 and value.get('unsafe_mappings', 0) >= 2
                       and not value.get('admitted'))
            finally:
                (groups[0] / 'cgroup.freeze').write_text('0')
        for mask in [0, 8, 4294967295]:
            record('invalid_preflight_mask_%s_rejected' % mask, loader.command({
                'action': 'preflight', 'name': 'a',
                'files': [{'path': str(base / 'read.txt'), 'mask': mask}]}),
                lambda value: not value.get('ok'))
        record('empty_preflight_set_rejected', loader.command({
            'action': 'preflight', 'name': 'a', 'files': []}), lambda value: not value.get('ok'))
        isolated = Process(namespace + [str(binary)], run / 'isolated-loader.log')
        isolated.hierarchy = hierarchy
        processes.append(isolated)
        record('isolated_loader_attached', isolated.read(), lambda value: value.get('phase') == 'ready')
        record('isolated_loader_registration', isolated.command({
            'action': 'register', 'name': 'a', 'path': str(groups[0]), 'level': 2}),
            lambda value: value.get('ok'))
        record('partial_pid_namespace_never_admitted', isolated.command(preflight),
               lambda value: value.get('ok') and value.get('unknown') and not value.get('admitted'))
        isolated.close()
        record('create_bounded_mapping_overflow_fixture', a.command({'action': 'extra_mappings', 'count': 257}),
               lambda value: value.get('ok'))
        record('mapping_capacity_overflow_never_admitted', loader.command({
            'action': 'preflight', 'name': 'a',
            'files': [{'path': str(base / 'control.txt'), 'mask': 1}]}),
            lambda value: value.get('ok') and value.get('unknown') and not value.get('admitted'))
        record('release_bounded_mapping_overflow_fixture', a.command({'action': 'release_extra_mappings'}),
               lambda value: value.get('ok'))
        record('mapping_capacity_recovered', loader.command({
            'action': 'preflight', 'name': 'a',
            'files': [{'path': str(base / 'control.txt'), 'mask': 1}]}),
            lambda value: value.get('ok') and value.get('complete') and not value.get('unknown')
            and not value.get('admitted'))
        record('wrong_level_rejected', loader.command({'action': 'register', 'name': 'wrong', 'path': str(groups[2]), 'level': 1}), lambda value: not value.get('ok'))
        record('non_cgroup_fd_rejected', loader.command({'action': 'register', 'name': 'wrong-fs', 'path': str(base), 'level': 1}), lambda value: not value.get('ok'))
        record('overlap_rejected', loader.command({'action': 'register', 'name': 'overlap', 'path': str(root), 'level': 1}), lambda value: not value.get('ok'))
        record('apply_a', loader.command(policy('a', 0)), lambda value: value.get('generation') == 1)
        operations(a, 'bound_a', True, ('root', 'fork', 'thread'))
        record('preexisting_writable_mapping_known_gap', a.command({'action': 'legacy_mmap_write'}), lambda value: value.get('ok'))
        record('preexisting_mapping_actually_changed_file', {'byte': (base / 'write.txt').read_bytes()[:1].decode()}, lambda value: value['byte'] == 'Z')
        for action in ['held_read', 'held_write', 'held_truncate', 'mprotect']:
            record(action, a.command({'action': action}), lambda value: value.get('errno') == 1)
        for req in [{'action': 'mmap'}, {'action': 'mmap', 'write': True}, {'action': 'mmap', 'flags': 2},
                    {'action': 'rename', 'file': 'delete.txt'}, {'action': 'link'}, {'action': 'truncate', 'file': 'write.txt'}]:
            record(str(req), a.command(req), lambda value: value.get('errno') == 1)
        operations(b, 'unbound_b', False)
        operations(outside, 'outside', False)
        # 恢复未登记对照删除过的对象，然后重新提交对应的新对象。
        record('update_a_after_control_replacement', loader.command(policy('a', 1)), lambda value: value.get('generation') == 2)
        deep = groups[0]
        for index in range(40):
            deep = deep / ('depth-%s' % index)
            deep.mkdir()
        record('migrate_within_40_level_subtree', a.command({'action': 'migrate', 'group': str(deep)}), lambda value: value.get('ok'))
        operations(a, 'deep_subtree', True, ('root', 'fork'))
        record('apply_b_same_inodes', loader.command(policy('b', 0)), lambda value: value.get('generation') == 1)
        operations(b, 'bound_b', True)
        record('stale_update_rejected', loader.command(policy('a', 1)), lambda value: not value.get('ok'))
        record('empty_update_rejected', loader.command({'action': 'apply', 'name': 'a', 'expected': 2, 'files': []}), lambda value: not value.get('ok'))
        operations(a, 'failed_update_retains_a', True)
        record('detach_a', loader.command({'action': 'detach', 'name': 'a', 'expected': 2}), lambda value: value.get('ok'))
        operations(a, 'detached_a', False)
        # 对照成功删除后 B 旧 inode 策略不会自动跟随路径；刷新为当前文件对象。
        record('update_b_after_control_replacement', loader.command(policy('b', 1)), lambda value: value.get('generation') == 2)
        operations(b, 'b_survives_a_detach', True)
        record('reactivate_a', loader.command(policy('a', 2)), lambda value: value.get('generation') == 3)
        record('migration_outside_allowed_by_fixture', a.command({'action': 'migrate', 'group': str(groups[2])}), lambda value: value.get('ok'))
        record('migration_escape_is_known_gap', a.command({'action': 'read'}), lambda value: value.get('ok'))
        record('identity_error_counter', loader.command({'action': 'status'}), lambda value: value.get('identity_errors') == 0)
        for index in range(6):
            extra = groups[2] / ('extra-%s' % index)
            extra.mkdir()
            record('reserve_extra_root_%s' % index, loader.command({'action': 'register', 'name': 'extra-%s' % index, 'path': str(extra), 'level': 3}), lambda value: value.get('ok'))
        ninth = groups[2] / 'ninth'
        ninth.mkdir()
        record('root_capacity_rejected', loader.command({'action': 'register', 'name': 'ninth', 'path': str(ninth), 'level': 3}), lambda value: not value.get('ok'))
        operations(b, 'capacity_failure_preserves_b', True)
        loader.command({'action': 'exit'})
        loader.p.wait(timeout=10)
        operations(b, 'component_exit_unloads_protection_known_boundary', False)
        report['known_gaps'] = ['Preexisting writable mappings permit stores', 'Writable external cgroup migration leaves scope',
                                'Unregistered replacement inode is not automatically protected', 'Component exit unloads unpinned protection',
                                'Full-capability worker is an operation test, not an adversarial administrative-capability isolation proof']
        report['state'] = 'verified' if all(row['passed'] for row in report['rows']) else 'failed_cases'
        report['passed'] = sum(row['passed'] for row in report['rows'])
        report['total'] = len(report['rows'])
    except Exception as error:
        report['state'] = 'blocked_or_failed'
        report['error'] = str(error)
    finally:
        for process in reversed(processes):
            process.close()
        report['cleanup'] = 'Owned workers and non-pinned LSM component exited; only synthetic files and empty cgroups retained'
        save()
        print(json.dumps({'state': report['state'], 'passed': report.get('passed'), 'total': report.get('total'), 'report': str(run / 'result.json')}), flush=True)
    return 0 if report['state'] == 'verified' else 1


def verify_v2(binary):
    import shlex
    mount = Path('/data') / ('sight-cgroup2-view-' + uuid.uuid4().hex[:12])
    mount.mkdir()
    # 只在独立mount namespace挂统一树，不解绑v1控制器、不改变宿主/ACS配置。
    command = 'mount -t cgroup2 none {} && exec python3 {} {} --v2-mounted {}'.format(
        shlex.quote(str(mount)), shlex.quote(str(Path(__file__).resolve())),
        shlex.quote(str(binary)), shlex.quote(str(mount)))
    return subprocess.run(['unshare', '--mount', '--propagation', 'private', 'sh', '-c', command]).returncode


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[2] == '--v2':
        sys.exit(verify_v2(Path(sys.argv[1]).resolve()))
    elif len(sys.argv) == 4 and sys.argv[2] == '--v2-mounted':
        sys.exit(verify(Path(sys.argv[1]).resolve(), 'v2_unified', Path(sys.argv[3])))
    elif len(sys.argv) == 4 and sys.argv[1] == '--worker':
        worker(Path(sys.argv[2]), Path(sys.argv[3]))
    elif len(sys.argv) == 2:
        sys.exit(verify(Path(sys.argv[1]).resolve()))
    else:
        raise SystemExit('usage: cgroup_file_guard_live.py <compiled-example>')
