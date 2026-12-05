#!/usr/bin/env python3
"""Strict tool output through the real Pi SDK, HTTP model and sec-core Provider."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time

from sdk_attach import call, run_application


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--aw', type=Path, required=True)
    parser.add_argument('--root', type=Path, required=True, help='locked npm installation')
    parser.add_argument('--sec-core-provider', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--sdk-bridge', type=Path,
                        help='SDK pi.mjs module to exercise cooperative attach')
    parser.add_argument('--result-shapes', action='store_true',
                        help='test single, mirrored and divergent output with partial masking')
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    fixture = Path(__file__).resolve().parent
    results = []
    worker = 'result-shapes.mjs' if args.result_shapes else 'strict-native.mjs'
    scenarios = ['clean', 'risk', 'error', 'invalid', 'timeout', 'metadata', 'extra',
                 'tool-error', 'native-error', 'cancel', 'after-metadata', 'after-extra',
                 'mutation-content', 'mutation-metadata', 'mutation-extra', 'mutation-after',
                 'after-structured', 'structured-replacement']
    if args.result_shapes:
        scenarios = ['paired-strict', 'paired-report', 'single-strict',
                     'divergent-strict', 'divergent-report']
    for scenario in scenarios:
        with tempfile.TemporaryDirectory(prefix='aw-pi-strict-') as temporary:
            root = Path(temporary)
            (root / 'node_modules').symlink_to(args.root.resolve() / 'node_modules')
            for filename in ['submission.mjs', 'submission-native.mjs', worker, 'strict-scanner.py']:
                shutil.copy(fixture / filename, root / filename)
            requests, forbidden = [], []
            class Model(BaseHTTPRequestHandler):
                def log_message(self, *_args):
                    pass

                def do_POST(self):
                    body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    requests.append(body)
                    encoded = json.dumps(body)
                    if 'PRIVATE_OUTPUT_SECRET' in encoded and scenario != 'divergent-report':
                        forbidden.append(body)
                        self.send_error(500, 'rejected input reached model')
                        return
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.end_headers()
                    assert self.path == '/v1/responses', self.path
                    tool = body['input'][-1].get('role') == 'user'
                    item = ({'type': 'function_call', 'id': 'fc_fixture', 'call_id': 'reused-tool-id',
                             'name': 'bash' if args.result_shapes else 'test', 'arguments': '{"command":"printf safe"}', 'status': 'completed'}
                            if tool else {'type': 'message', 'id': 'msg_fixture', 'role': 'assistant',
                                          'status': 'completed', 'content': [{'type': 'output_text', 'text': 'OK', 'annotations': []}]})
                    events = [
                        {'type': 'response.created', 'response': {'id': 'resp_fixture', 'status': 'in_progress'}},
                        {'type': 'response.output_item.added', 'output_index': 0, 'item': item},
                        {'type': 'response.output_item.done', 'output_index': 0, 'item': item},
                        {'type': 'response.completed', 'response': {'id': 'resp_fixture', 'status': 'completed',
                            'output': [item], 'usage': {'input_tokens': 1, 'output_tokens': 1, 'total_tokens': 2}}},
                    ]
                    for event in events:
                        self.wfile.write(('event: ' + event['type'] + '\ndata: ' + json.dumps(event) + '\n\n').encode())
                    self.wfile.flush()

            server = ThreadingHTTPServer(('127.0.0.1', 0), Model)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            env = {key: value for key, value in os.environ.items() if not key.startswith('AW_')}
            env.update(FAKE_ROOT=str(root), HOME=str(root), PI_TEST_ROOT=str(root),
                       PI_STRICT_CASE=scenario, PI_MODEL_URL=f'http://127.0.0.1:{server.server_port}/v1')
            config = {'apiVersion': 'aw/v1alpha1', 'kind': 'AWConfiguration', 'metadata': {'name': 'pi-strict'}, 'spec': {
                'daemon': {'startup': 'on_demand', 'endpoint': 'auto', 'state_dir': str(root / 'state')},
                'execution': {'guarantee': 'native_hook', 'default_event_budget_ms': 8000},
                'audit': {'enabled': True, 'payload': 'metadata_only'},
                'agents': {'pi': {'adapter': 'pi', 'argv': [shutil.which('node'), str(root / worker)]}},
                'providers': {'security': {'protocol': 'aw-provider/v1alpha1',
                    'transport': {'type': 'stdio', 'location': 'agent', 'argv': [str(args.sec_core_provider.resolve()),
                        '--cli', str(root / 'strict-scanner.py'), '--socket', str(root / 'scanner.sock')]},
                    'timeout_ms': 6000 if args.result_shapes else 1500, 'max_output_bytes': 65536,
                    'config': {'version': 1, 'mode': 'block', 'pii': {'input_mode': 'observe', 'output_mode': 'replace_result'}}}},
                'events': {'tool.after': {'enabled': True, 'required': True, 'steps': [
                    {'id': 'pii', 'provider': 'security', 'operation': 'scan_tool_output',
                     'effects': ['observe', 'replace_result'], 'on_error': 'withhold_result'}]}}}}
            if args.result_shapes:
                config['spec']['providers']['security']['config']['pii']['output_mode'] = 'mask'
                if scenario.endswith('-report'):
                    config['spec']['events']['tool.after']['steps'][0]['on_error'] = 'report'
            path = root / 'aw.json'
            path.write_text(json.dumps(config))
            path.chmod(0o600)
            aw = str(args.aw.resolve())
            try:
                code, out, err = run_application(
                    aw, root / worker, path, root, env, bridge=args.sdk_bridge,
                )
                (output / (scenario + '.stderr')).write_text(err)
                (output / (scenario + '-model.json')).write_text(json.dumps(requests, indent=2))
                assert not forbidden, ('unchecked output reached HTTP model', scenario, forbidden)
                assert code == 0, (scenario, out, err)
                if args.result_shapes:
                    assert len(requests) == 2, (scenario, requests)
                    model_output = json.dumps(requests[-1]['input'][-1])
                    expected = {'divergent-report': 'prefix PRIVATE_OUTPUT_SECRET suffix',
                                'divergent-strict': 'withheld by policy'}
                    assert expected.get(scenario, 'prefix [MASKED] suffix') in model_output, model_output
                    if scenario.startswith('divergent'):
                        records = [json.loads(line)['record'] for path in (root / 'state/journal').glob('*.jsonl')
                                   for line in path.read_text().splitlines()]
                        action = 'report' if scenario.endswith('report') else 'withhold_result'
                        assert any(record.get('failure') == 'provider' and record['failure_action'] == action
                                   for record in records), (scenario, records)
                shutil.copy(root / 'events.json', output / (scenario + '-events.json'))
                status = json.loads(call([aw, 'service', 'status', '--config', path], root, env)[1])['result']
                assert status['bindings'] == 0 and status['events'] == 0, status
                assert status['resources']['usage']['invocations'] == 0, status
                results.append({**json.loads(out), 'http_requests': len(requests), 'status': 'passed'})
            finally:
                try:
                    call([aw, 'service', 'stop', '--config', path], root, env, timeout=15)
                    deadline = time.monotonic() + 5
                    while (root / 'state/aw.sock').exists() and time.monotonic() < deadline:
                        time.sleep(.05)
                    assert not (root / 'state/aw.sock').exists(), 'AW socket survived stop'
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=5)
                    assert not thread.is_alive()
    (output / 'results.json').write_text(json.dumps(results, indent=2))
    print(json.dumps({'passed': True, 'cases': len(results)}))


if __name__ == '__main__':
    main()
