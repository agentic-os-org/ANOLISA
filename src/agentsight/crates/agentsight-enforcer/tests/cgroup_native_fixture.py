"""原生 cgroup 联调测试共享的 UDS 与进程收尾逻辑。"""

import json
import socket
import subprocess
import time
import uuid


MAX_FRAME = 1024 * 1024


def call(path, operation, lost=False, invalid_frame=False, extra_params=None):
    params = {'operation': operation}
    if extra_params:
        params.update(extra_params)
    request_id = str(uuid.uuid4())
    payload = {'protocol_version': 5, 'request_id': request_id,
               'command': {'command': 'cgroup', 'params': params}}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
        stream.settimeout(5)
        stream.connect(str(path))
        stream.sendall(json.dumps(payload).encode() + b'\n')
        if lost:
            return None
        with stream.makefile('rb') as reader:
            frame = reader.readline(MAX_FRAME + 1)
    if not frame.endswith(b'\n') or len(frame) > MAX_FRAME:
        raise RuntimeError('invalid native response frame')
    reply = json.loads(frame)
    error = reply.get('result', {}).get('Err', {})
    expected_invalid = (invalid_frame and reply['request_id'] == str(uuid.UUID(int=0))
                        and error.get('code') == 'invalid_frame')
    if reply['request_id'] != request_id and not expected_invalid:
        raise RuntimeError('response correlation mismatch')
    return reply['result']


def wait_ready(path, holder, timeout=10):
    deadline = time.monotonic() + timeout
    while holder.poll() is None and time.monotonic() < deadline:
        try:
            result = call(path, {'command': 'get_capabilities'})
            if result.get('Ok', {}).get('data', {}).get('response') == 'capabilities':
                return
        except (OSError, RuntimeError):
            pass
        time.sleep(0.05)
    raise RuntimeError('native cgroup holder did not become ready')


def stop_holder(holder, signal, timeout=10):
    if holder is None or holder.poll() is not None:
        return
    holder.send_signal(signal)
    try:
        holder.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        holder.kill()
        holder.wait(timeout=timeout)
