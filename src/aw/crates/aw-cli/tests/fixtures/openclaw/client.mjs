#!/usr/bin/env node
import { appendFileSync, existsSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';

const args = process.argv.slice(2);
const option = name => args[args.indexOf(name) + 1];
const step = option('--step');
const input = [];
for await (const chunk of process.stdin) input.push(chunk);
const frame = JSON.parse(Buffer.concat(input));
const received = frame.aw_openclaw_completion ? JSON.parse(frame.native_input) : frame;
const closing = args.includes('--close-event');
const path = join(option('--binding'), closing ? 'cleanup.jsonl' : 'calls.jsonl');
const record = phase => appendFileSync(path, JSON.stringify({
  phase, step, completion: frame.aw_openclaw_completion, pid: process.pid, event: option('--event'), onError: option('--on-error'), received,
}) + '\n');
record('start');
if (closing) process.exit(0);
if (step === 'error') {
  process.stderr.write('fixture callback failed\n');
  process.exit(3);
}
if (step === 'signal') process.kill(process.pid, 'SIGTERM');
if (step === 'parallel-a' || step === 'parallel-b') {
  // Neither client can complete until the other has entered the callback.
  const peer = step === 'parallel-a' ? 'parallel-b' : 'parallel-a';
  writeFileSync(join(option('--binding'), step), '');
  const signal = AbortSignal.timeout(2000);
  while (!existsSync(join(option('--binding'), peer))) await delay(5, undefined, { signal });
}
if (step === 'slow') await new Promise(resolve => setTimeout(resolve, 50));
if (step === 'timeout') await new Promise(resolve => setTimeout(resolve, 10000));
record('end');
if (step === 'replace') process.stdout.write(JSON.stringify({ aw_replacement: { content: [{ type: 'text', text: 'compact' }], metadata: { kept: true } } }));
else if (step === 'replace-empty') process.stdout.write(JSON.stringify({ aw_replacement: '' }));
else if (step === 'replace-null') process.stdout.write(JSON.stringify({ aw_replacement: null }));
else if (step === 'replace-false') process.stdout.write(JSON.stringify({ aw_replacement: false }));
else if (step === 'replace-zero') process.stdout.write(JSON.stringify({ aw_replacement: 0 }));
else if (step === 'invalid') process.stdout.write('{ invalid JSON');
else if (step === 'array') process.stdout.write('[]');
else if (step === 'empty') process.stdout.write('');
else process.stdout.write(JSON.stringify(step === 'block'
  ? { block: true, blockReason: 'fixture policy' }
  : { params: { command: 'native output', unicode: '你好' }, fixture: step }));
