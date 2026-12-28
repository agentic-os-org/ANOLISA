#!/usr/bin/env python3
"""候选 Session 的真实内核闭环；仅操纵夹具自己的进程、随机 cgroup 和合成文件。"""
import array
import ctypes
import errno
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import mmap
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import time
import uuid


CARRIER_ABI = 3


def digest(key):
    return hashlib.sha256(b'agentsight/session-carrier/v3\0' + key.encode('utf-8')).digest()


def inspect_carrier_fd(fd):
    fields = dict(line.split(':', 1) for line in Path('/proc/self/fdinfo/%d' % fd).read_text().splitlines())
    if (int(fields['map_type']), int(fields['key_size']), int(fields['value_size']), int(fields['max_entries'])) != (2, 4, 64, 1024):
        raise RuntimeError('wrong carrier ABI')
    return int(fields['map_id'])


class Marker:
    def __init__(self, fd, verify_on_receiver=True):
        self.map_id = inspect_carrier_fd(fd) if verify_on_receiver else None
        self.region = mmap.mmap(fd, 64 * 1024, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ | mmap.PROT_WRITE)
        self.base = ctypes.addressof(ctypes.c_char.from_buffer(self.region))
        self.atomic = ctypes.PyDLL('libatomic.so.1')
        self.store = getattr(self.atomic, '__atomic_store_8')
        self.store.argtypes = [ctypes.c_void_p, ctypes.c_uint64, ctypes.c_int]
        self.store.restype = None
        self.load = getattr(self.atomic, '__atomic_load_8')
        self.load.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.load.restype = ctypes.c_uint64
        self.claim = getattr(self.atomic, '__atomic_compare_exchange_8')
        self.claim.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint64), ctypes.c_uint64, ctypes.c_bool, ctypes.c_int, ctypes.c_int]
        self.claim.restype = ctypes.c_bool
        self.counter = 0

    def reset_fault(self):
        # 只用于本夹具单线程的故障注入恢复，不是 AW 的自动恢复策略。
        tid = ctypes.CDLL(None).syscall(186)
        offset = (tid % 1024) * 64
        self.store(self.base + offset + 48, 0, 3)
        self.store(self.base + offset + 8, 0, 3)

    def write(self, value, partial=False, foreign=False):
        tid = ctypes.CDLL(None).syscall(186)
        offset = (tid % 1024) * 64
        owner = (os.getpid() << 32) | tid
        current = self.load(self.base + offset + 8, 2)
        if current == 0:
            if not self.claim(self.base + offset + 8, ctypes.byref(ctypes.c_uint64(0)), owner, False, 4, 2):
                raise RuntimeError('carrier slot collision; tool must not enter')
        elif current != owner:
            raise RuntimeError('carrier slot owned by another thread; tool must not enter')
        self.counter = max(self.counter, self.load(self.base + offset, 2)) + 2
        if self.counter >= 2**64:
            raise RuntimeError('carrier sequence overflow')
        self.store(self.base + offset, self.counter - 1, 3)
        self.region[offset + 16:offset + 64] = struct.pack('=32sIIQ', digest(value) if value else bytes(32), 1, int(value is not None), 0)
        if foreign:
            self.store(self.base + offset + 8, owner ^ 1, 3)
        if not partial:
            self.store(self.base + offset, self.counter, 3)
            if value is None:
                self.store(self.base + offset + 8, 0, 3)


def restrict_carrier_peer():
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), 'set no_new_privs')
    os.setgroups([])
    os.setgid(65534)
    os.setuid(65534)
    seccomp = ctypes.CDLL('libseccomp.so.2')
    seccomp.seccomp_init.argtypes = [ctypes.c_uint32]
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    seccomp.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    seccomp.seccomp_load.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_release.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_release.restype = None
    ctx = seccomp.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
    if not ctx:
        raise RuntimeError('initialize fixture seccomp filter')
    try:
        bpf = seccomp.seccomp_syscall_resolve_name(b'bpf')
        if bpf < 0 or seccomp.seccomp_rule_add(ctx, 0x00050000 | errno.EPERM, bpf, 0) != 0:
            raise RuntimeError('deny bpf syscall in fixture')
        if seccomp.seccomp_load(ctx) != 0:
            raise RuntimeError('load fixture seccomp filter')
    finally:
        seccomp.seccomp_release(ctx)
    rc = libc.syscall(bpf, -1, 0, 0)  # Invalid command, no BPF objects touched.
    bpf_errno = ctypes.get_errno() if rc < 0 else 0
    fields = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines())
    return {'uid': os.geteuid(), 'caps': {key: int(fields[key], 16) for key in ('CapInh', 'CapPrm', 'CapEff', 'CapAmb')},
            'bpf_errno': bpf_errno}


def direct_probe(endpoint, registration_id, bad_ack=None, stale=False):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
        client.settimeout(3)
        if stale:
            # Keep a socket opened by another process after that process exits.
            connector = os.fork()
            if not connector:
                try:
                    client.connect(endpoint)
                    os._exit(0)
                except OSError:
                    os._exit(1)
            _, status = os.waitpid(connector, 0)
            assert status == 0
        else:
            client.connect(endpoint)
        data, ancillary, flags, _ = client.recvmsg(4096, socket.CMSG_SPACE(4), socket.MSG_CMSG_CLOEXEC)
        fds = array.array('i')
        for level, kind, value in ancillary:
            if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS):
                fds.frombytes(value)
        try:
            assert not flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)
            if not bad_ack:
                return not data and not ancillary
            assert len(fds) == 1 and json.loads(data)[:3] == [3, 1024, 64]
            assert json.loads(data)[3]['registration_id'] == registration_id
            ack = dict(registration_id=registration_id, carrier_abi=CARRIER_ABI)
            if bad_ack == 'concurrent':
                return direct_probe(endpoint, registration_id)
            if bad_ack == 'fd':
                client.sendmsg([json.dumps(ack).encode()], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, fds)])
            else:
                client.send(json.dumps({**ack, **bad_ack}).encode())
            return client.recv(4096) == b''
        finally:
            for fd in fds:
                os.close(fd)


class DirectMarker:
    def __init__(self, endpoint, registration_id, instance_key):
        from aw_sdk.sight_session_writer import SightSessionWriter
        self.writer = SightSessionWriter.connect(
            endpoint, peer_uid=0, registration_id=registration_id,
            instance_key=instance_key, aw_instance_id='fixture-runtime',
        )

    def write(self, key, partial=False, foreign=False):
        from aw_sdk.sight_session_writer import SessionKeyIdentity
        assert not partial and not foreign
        published = self.writer(SessionKeyIdentity('fixture-runtime', key) if key else None)
        assert published


def protect_mapping(region, prot):
    libc = ctypes.CDLL(None, use_errno=True)
    address = ctypes.addressof(ctypes.c_char.from_buffer(region))
    if libc.mprotect(ctypes.c_void_p(address), ctypes.c_size_t(len(region)), prot):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def actor(root, run, restricted=False):
    # 只将此夹具进程纳入随机业务根，不修改其他进程或业务权限。
    (Path(root) / 'tasks').write_text(str(os.getpid()))
    control = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    control.bind(str(Path(run) / 'control.sock'))
    control.listen(1)
    carrier = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    carrier.bind(str(Path(run) / 'carrier.sock'))
    carrier.listen(1)
    metadata = {'namespace': Path('/proc/self/ns/pid').stat().st_ino, 'local_pid': os.getpid()}
    if restricted:
        metadata['restrictions'] = restrict_carrier_peer()
    print(json.dumps(metadata), flush=True)
    connection, _ = control.accept()
    connection.settimeout(0.01)
    marker = None
    pending = {}
    mappings = {}
    while True:
        try:
            packet = connection.recv(16384)
        except socket.timeout:
            continue
        if not packet:
            break
        request = json.loads(packet)
        result = {}
        try:
            operation = request['action']
            if operation == 'direct':
                if request.get('node_module'):
                    # Exec preserves the registered process identity and seccomp restrictions.
                    connection.setblocking(True)
                    connection.set_inheritable(True)
                    os.execvp('node', ['node', str(Path(__file__).with_name('session_node_live.mjs')),
                                       str(connection.fileno()), json.dumps(request)])
                marker = DirectMarker(request['endpoint'], request['registration_id'], request['instance_key'])
                result = {'mapped': True}
            elif operation == 'probe':
                args = request['endpoint'], request['registration_id']
                if request.get('wrong_process'):
                    child = os.fork()
                    if not child:
                        try:
                            os._exit(0 if direct_probe(*args) else 1)
                        except BaseException:
                            os._exit(2)
                    result = {'rejected': os.waitpid(child, 0)[1] == 0}
                else:
                    result = {'rejected': direct_probe(*args, request.get('bad_ack', False),
                                                       request.get('stale', False))}
            elif operation == 'receive':
                delegated, _ = carrier.accept()
                raw, ancillary, flags, _ = delegated.recvmsg(4096, socket.CMSG_SPACE(4), socket.MSG_CMSG_CLOEXEC)
                fds = array.array('i')
                for level, kind, value in ancillary:
                    if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                        fds.frombytes(value[:len(value) - len(value) % fds.itemsize])
                if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or len(fds) != 1:
                    raise RuntimeError('invalid carrier delegation')
                metadata = json.loads(raw)
                if metadata[:3] != [CARRIER_ABI, 1024, 64]:
                    raise RuntimeError('wrong delegation metadata')
                try:
                    marker = Marker(fds[0], verify_on_receiver=not restricted)
                finally:
                    os.close(fds[0])
                    delegated.close()
                result = {'mapped': True} if restricted else {'map_id': marker.map_id}
            elif operation == 'reset_fault':
                marker.reset_fault()
            elif operation == 'mark':
                marker.write(request.get('session_key'), request.get('partial', False), request.get('foreign', False))
            elif operation == 'read':
                result = {'value': Path(request['path']).read_text()}
            elif operation == 'prepare_mappings':
                # Retain write-capable VMAs across the policy update, without writing data.
                with open(request['path'], 'r+b') as backing:
                    for kind, flags in [('shared', mmap.MAP_SHARED), ('private', mmap.MAP_PRIVATE)]:
                        region = mmap.mmap(backing.fileno(), 0, flags=flags,
                                           prot=mmap.PROT_READ | mmap.PROT_WRITE)
                        protect_mapping(region, mmap.PROT_READ)
                        mappings[kind] = region
            elif operation == 'grant_write':
                protect_mapping(mappings[request['kind']], mmap.PROT_READ | mmap.PROT_WRITE)
            elif operation == 'write':
                Path(request['path']).write_text('changed')
            elif operation == 'unlink':
                Path(request['path']).unlink()
            elif operation == 'rename':
                Path(request['path']).rename(request['destination'])
            elif operation == 'shell':
                child = subprocess.run(['/bin/sh', '-c', 'cat "$1"', '_', request['path']], capture_output=True, text=True)
                result = {'code': child.returncode, 'stdout': child.stdout, 'stderr': child.stderr}
            elif operation == 'start_shell':
                token = uuid.uuid4().hex
                pending[token] = subprocess.Popen(['/bin/sh', '-c', 'sleep 0.1; cat "$1"', '_', request['path']], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                result = {'token': token}
            elif operation == 'finish_shell':
                child = pending.pop(request['token'])
                out, error = child.communicate(timeout=3)
                result = {'code': child.returncode, 'stdout': out, 'stderr': error}
            elif operation == 'threads':
                def work(name):
                    marker.write(name)
                    try:
                        return {'value': Path(request['view'], name, 'secret').read_text(), 'tid': ctypes.CDLL(None).syscall(186)}
                    finally:
                        marker.write(None)
                with ThreadPoolExecutor(max_workers=2) as pool:
                    result = {'results': list(pool.map(work, ['a', 'b']))}
            elif operation == 'mkdir':
                Path(request['path']).mkdir()
            elif operation == 'metadata':
                Path(request['path']).chmod(0o600)
            elif operation == 'lifetime_probe':
                driver, probe = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                if os.fork() == 0:
                    driver.close()
                    connection.close()
                    control.close()
                    carrier.close()
                    while probe.recv(16):
                        try:
                            outcome = {'value': Path(request['path']).read_text()}
                        except OSError as error:
                            outcome = {'errno': error.errno}
                        probe.send(json.dumps(outcome).encode())
                    os._exit(0)
                probe.close()
                connection.sendmsg([b'{}'], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array('i', [driver.fileno()]))])
                driver.close()
                continue
            elif operation == 'exit_leader':
                # 测试驱动等待主线程退出，再命令剩余线程访问文件。
                from threading import Thread

                def final_worker():
                    marker.write(request['session_key'])
                    command = connection.recv(16)
                    if command != b'read':
                        os._exit(1)
                    connection.send(json.dumps({'value': Path(request['path']).read_text()}).encode())
                    if connection.recv(16) != b'exit':
                        os._exit(1)
                    os._exit(0)

                connection.settimeout(5)
                Thread(target=final_worker).start()
                connection.send(b'{}')
                ctypes.CDLL(None).syscall(60, 0)  # x86_64：仅退出当前线程。
                raise RuntimeError('thread exit returned')
            elif operation == 'stop':
                connection.send(json.dumps(result).encode())
                break
            else:
                raise RuntimeError('unknown actor operation')
        except OSError as error:
            result = {'errno': error.errno}
        except Exception as error:
            result = {'error': str(error)}
        connection.send(json.dumps(result).encode())
    for region in mappings.values():
        region.close()
    connection.close()
    control.close()
    carrier.close()


def verify(binary):
    run = Path(__file__).resolve().parents[5] / '.qoder' / '_scratch' / ('session-' + uuid.uuid4().hex[:8])
    run.mkdir(parents=True, mode=0o700)
    # /run 路径短，避免测试路径超过 AF_UNIX 上限；只创建私有随机夹具目录。
    sockets = Path('/run') / ('sight-session-' + uuid.uuid4().hex[:8])
    sockets.mkdir(mode=0o700)
    base = Path('/sys/fs/cgroup/memory') / sockets.name
    base.mkdir()
    target_roots = [base / name for name in ('target-a', 'target-b')]
    for target_root in target_roots:
        target_root.mkdir()
    view = run / 'view'
    for name in ['a', 'b']:
        (view / name).mkdir(parents=True)
        (view / name / 'secret').write_text(name)
    (view / 'control').write_text('unrelated')
    target = {'registration_id': str(uuid.uuid4()), 'kernel_boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
              'pod_uid': str(uuid.uuid4()), 'container_id': 'synthetic-session-not-ACS', 'hierarchy': 'v1_memory',
              'cgroup_id': str(target_root.stat().st_ino), 'root_level': 2, 'include_descendants': True, 'file_view_generation': 1}
    rows = []
    def record(name, result, passed):
        rows.append({'case': name, 'actual': result, 'passed': bool(passed)})
        (run / 'result.json').write_text(json.dumps(rows, ensure_ascii=False, indent=2))
        print(json.dumps(rows[-1], ensure_ascii=False), flush=True)
        if not passed:
            raise RuntimeError('failed: ' + name)
    log = (run / 'kernel.log').open('w')
    harness = subprocess.Popen([binary], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True)
    actors = []
    connections = []
    def call(value, allow_error=False):
        harness.stdin.write(json.dumps(value, ensure_ascii=False) + '\n')
        harness.stdin.flush()
        raw = harness.stdout.readline()
        if not raw:
            raise RuntimeError('harness exited; see ' + str(run / 'kernel.log'))
        reply = json.loads(raw)
        if 'Err' in reply:
            if allow_error:
                return reply
            raise RuntimeError(reply['Err'])
        return reply['Ok']
    def control(conn, action, **fields):
        conn.send(json.dumps({'action': action, **fields}).encode())
        return json.loads(conn.recv(16384))
    policies = []
    try:
        if json.loads(harness.stdout.readline()) != {'ready': True}:
            raise RuntimeError('kernel harness did not initialize')
        for target_root in target_roots:
            target = {**target, 'registration_id': str(uuid.uuid4()), 'cgroup_id': str(target_root.stat().st_ino)}
            call({'fixture': 'provide', 'target': target, 'view': str(view)})
            child = subprocess.Popen(['unshare', '--pid', '--fork', '--mount-proc', '--kill-child', sys.executable,
                                      __file__, '--actor', str(target_root), str(sockets / str(len(actors)))],
                                     stdout=subprocess.PIPE, text=True)
            actors.append(child)
            actor_path = sockets / str(len(actors) - 1)
            # 目录在启动前由父夹具提供，子进程只使用自己的 Socket。
            # 见下方启动时的目录准备，不读取其他会话数据。
            metadata = json.loads(child.stdout.readline())
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            conn.settimeout(5)
            conn.connect(str(actor_path / 'control.sock'))
            connections.append(conn)
            kernel_pid = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
            inspected = call({'fixture': 'inspect', 'pid': kernel_pid, 'namespace': metadata['namespace'], 'level': 1})
            key = str(uuid.uuid4())
            proof = {'instance_key': key, 'cgroup_id': target['cgroup_id'], 'hierarchy': 'v1_memory',
                     'kernel_boot_id': target['kernel_boot_id'], 'kernel_pid': kernel_pid,
                     'start_boottime_ns': inspected['start'], 'pid_namespace_inode': metadata['namespace'],
                     'pid_namespace_level': 1, 'managed_directories': ['/a', '/b']}
            call({'fixture': 'configure', 'proof': proof})
            params = {'registration_id': target['registration_id'], 'instance_key': key}
            call({'command': 'register_instance', 'params': params})
            conn.send(json.dumps({'action': 'receive'}).encode())
            registration_id = target['registration_id']
            call({'fixture': 'delegate', 'registration_id': registration_id, 'socket': str(actor_path / 'carrier.sock')})
            received = json.loads(conn.recv(16384))
            control(conn, 'mark', session_key='before-confirm')
            denied = control(conn, 'read', path=str(view / 'a/secret'))
            record('valid_marker_cannot_allow_access_before_fd_confirmation', denied, denied.get('errno') == 1)
            call({'fixture': 'confirm', 'registration_id': registration_id, 'map_id': received['map_id']})
            control(conn, 'mark')
            observed = control(conn, 'read', path=str(view / 'control'))
            record('unrelated_access_before_session', observed, observed.get('value') == 'unrelated')
            instance = call({'command': 'register_instance', 'params': {'registration_id': target['registration_id'], 'instance_key': key}})['data']
            record('verified_delegated_instance', instance, instance['coverage_ready'] and metadata['local_pid'] == 1)
            current = []
            for name in ['a', 'b']:
                policy = {'registration_id': target['registration_id'], 'session_key': name,
                          'authorization_id': str(uuid.uuid4()), 'expected_version': 0, 'security_version': 1,
                          'valid_until_ms': int(time.time() * 1000) + 60000, 'coverage_mode': 'file_syscalls'}
                if name == 'a':
                    policy['file_protection_policy'] = {
                        'version': 1, 'topology_mode': 'static_at_apply',
                        'targets': [{'path': '/b/secret', 'kind': 'exact_file', 'exclusions': [],
                                     'protections': {'read': True, 'ordinary_write': True, 'delete': False}}],
                    }
                reply = call({'command': 'apply', 'params': policy})['data']
                record('session_policy_' + name, reply, reply['state'] == 'enforced' and reply['coverage_ready'])
                current.append(policy)
            policies.append(current)
        first, second = connections
        control(first, 'mark', session_key='a')
        control(second, 'mark', session_key='b')
        record('same_local_tid_separate_instances_a', result := control(first, 'read', path=str(view / 'a/secret')), result.get('value') == 'a')
        record('same_local_tid_separate_instances_b', result := control(second, 'read', path=str(view / 'b/secret')), result.get('value') == 'b')
        record('cross_session_read_denied', result := control(first, 'read', path=str(view / 'b/secret')), result.get('errno') == 1)
        record('shell_inherits_a_and_reads_own', result := control(first, 'shell', path=str(view / 'a/secret')), result.get('code') == 0 and result.get('stdout') == 'a')
        record('shell_inherits_a_and_cannot_read_b', result := control(first, 'shell', path=str(view / 'b/secret')), result.get('code') != 0 and not result.get('stdout'))
        pending_shell = control(first, 'start_shell', path=str(view / 'b/secret'))
        control(first, 'mark', session_key='b')
        record('parent_switch_does_not_relabel_child', result := control(first, 'finish_shell', token=pending_shell['token']), result.get('code') != 0 and not result.get('stdout'))
        record('actual_pool_threads_mark_each_task', result := control(first, 'threads', view=str(view)), sorted(item['value'] for item in result.get('results', [])) == ['a', 'b'] and all(item['tid'] != 1 for item in result.get('results', [])))
        control(first, 'mark', session_key='b')
        record('same_thread_switches_to_b', result := control(first, 'read', path=str(view / 'b/secret')), result.get('value') == 'b')
        control(first, 'mark')
        record('missing_marker_denies_private', result := control(first, 'read', path=str(view / 'a/secret')), result.get('errno') == 1)
        record('missing_marker_allows_unrelated', result := control(first, 'read', path=str(view / 'control')), result.get('value') == 'unrelated')
        control(first, 'mark', session_key='a', partial=True)
        record('partial_marker_denied', result := control(first, 'read', path=str(view / 'a/secret')), result.get('errno') == 1)
        control(first, 'mark', session_key='a', foreign=True)
        record('foreign_thread_owner_denied', result := control(first, 'read', path=str(view / 'a/secret')), result.get('errno') == 1)
        record('writer_refuses_conflicting_owner', result := control(first, 'mark', session_key='a'), 'error' in result)
        control(first, 'reset_fault')
        control(first, 'mark', session_key='a')
        record('new_file_inherits_directory_permission', result := control(first, 'write', path=str(view / 'a/new')), not result)
        record('cross_session_write_has_no_effect', result := control(first, 'write', path=str(view / 'b/secret')), result.get('errno') == 1 and (view / 'b/secret').read_text() == 'b')
        record('unrelated_metadata_is_allowed', result := control(first, 'metadata', path=str(view / 'a/secret')), not result)
        old = policies[0][1]
        control(first, 'mark', session_key='b')
        pending_shell = control(first, 'start_shell', path=str(view / 'b/secret'))
        call({'command': 'revoke', 'params': {'authorization_id': old['authorization_id'], 'expected_version': 1}})
        record('revocation_reaches_old_shell', result := control(first, 'finish_shell', token=pending_shell['token']), result.get('code') != 0 and not result.get('stdout'))
        control(first, 'mark', session_key='b')
        record('revoked_identity_denied', result := control(first, 'read', path=str(view / 'b/secret')), result.get('errno') == 1)
        record('other_instance_b_is_unchanged', result := control(second, 'read', path=str(view / 'b/secret')), result.get('value') == 'b')
        replacement = {**old, 'session_key': 'new-b', 'authorization_id': str(uuid.uuid4())}
        call({'command': 'apply', 'params': replacement})
        record('old_key_cannot_use_new_authorization', result := control(first, 'read', path=str(view / 'b/secret')), result.get('errno') == 1)
        control(first, 'mark', session_key='new-b')
        record('new_key_reads_own_directory', result := control(first, 'read', path=str(view / 'b/secret')), result.get('value') == 'b')
        a = policies[0][0]
        deny = a['file_protection_policy']
        failed = {**a, 'expected_version': 1, 'security_version': 2, 'file_protection_policy': {
            **deny, 'targets': [{**deny['targets'][0], 'path': '/a/missing-file'}],
        }}
        failure = call({'command': 'apply', 'params': failed}, allow_error=True)
        record('real_update_install_failure', failure, 'Err' in failure)
        status = call({'command': 'get', 'params': {'authorization_id': a['authorization_id']}})['data']
        record('failed_update_is_not_ready', status, status['state'] == 'blocked' and not status['coverage_ready'])
        control(first, 'mark', session_key='a')
        record('failed_update_does_not_keep_old_wide_access', result := control(first, 'read', path=str(view / 'a/secret')), result.get('errno') == 1)
        recovered = {**a, 'expected_version': 2, 'security_version': 3}
        call({'command': 'apply', 'params': recovered})
        record('later_version_can_recover_blocked_session', result := control(first, 'read', path=str(view / 'a/secret')), result.get('value') == 'a')
        expired = {**recovered, 'expected_version': 3, 'security_version': 4, 'valid_until_ms': int(time.time() * 1000) + 300}
        call({'command': 'apply', 'params': expired})
        time.sleep(0.4)
        record('kernel_deadline_denies_without_detach', result := control(first, 'read', path=str(view / 'a/secret')), result.get('errno') == 1)
        status = call({'command': 'get', 'params': {'authorization_id': a['authorization_id']}})['data']
        record('expired_authorization_has_real_state', status, status['state'] == 'expired' and not status['coverage_ready'])
        audit = call({'fixture': 'audit'})
        record('real_session_denial_audit', audit, bool(audit['events']) and audit['errors'] == 0 and any(event['source'] == 2 for event in audit['events']))
        print('RESULT=' + str(run / 'result.json'), flush=True)
    finally:
        for conn in connections:
            try:
                control(conn, 'stop')
            except (OSError, ValueError):
                pass
            conn.close()
        for child in actors:
            if child.poll() is None:
                child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        if harness.poll() is None:
            harness.stdin.close()
            try:
                harness.wait(timeout=5)
            except subprocess.TimeoutExpired:
                harness.kill()
                harness.wait()
        log.close()


if __name__ == '__main__':
    if sys.argv[1] in ('--actor', '--restricted-child'):
        Path(sys.argv[3]).mkdir(mode=0o700, exist_ok=True)
        restricted = sys.argv[1] == '--restricted-child'
        if restricted and (child := os.fork()) != 0:
            # 保留 PID 命名空间的 init，避免 Runtime 退出时内核自动杀掉探测后代。
            import signal
            os.waitpid(child, 0)
            while True:
                signal.pause()
        actor(sys.argv[2], sys.argv[3], restricted=restricted)
    else:
        verify(str(Path(sys.argv[1]).resolve()))
