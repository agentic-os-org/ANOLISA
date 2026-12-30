#!/usr/bin/env node
import { appendFileSync, existsSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

if (process.argv.includes('--version')) {
  console.log(process.env.FAKE_OPENCLAW_VERSION ?? 'OpenClaw 2026.9.6 (fixture)');
  process.exit(0);
}
const config = JSON.parse(readFileSync(process.env.OPENCLAW_CONFIG_PATH));
const root = process.env.FAKE_ROOT;
const directory = config.plugins.load.paths.at(-1);
// This synthetic host supplies the SDK boundary; native acceptance uses the real SDK.
const { register } = await import(pathToFileURL(join(directory, 'hooks.mjs')));
const callbacks = [];
const runner = { async runBeforeToolCall(event, context) {
  for (const row of callbacks.filter(row => row.name === 'before_tool_call')) {
    const reply = await row.handler(event, context);
    if (reply?.block) return reply;
  }
  if (process.env.FAKE_TOOL) return { params: { ...event.params, command: 'native rewrite' } };
} };
const pluginConfig = config.plugins.entries['aw-native-hooks'].config;
if (process.env.FAKE_OFFLINE === 'service') {
  // Fail after the real CLI consumes stdin, avoiding a race with an early EPIPE.
  const binding = JSON.parse(readFileSync(pluginConfig.binding));
  binding.socket = join(root, 'missing.sock');
  pluginConfig.binding = join(root, 'offline.json');
  writeFileSync(pluginConfig.binding, JSON.stringify(binding), { mode: 0o600 });
}
if (process.env.FAKE_OFFLINE === 'binary') pluginConfig.binary = join(root, 'missing');
register({ pluginConfig, on: (name, handler) => callbacks.push({ name, handler }),
  logger: { warn: message => console.error(message) } }, result => structuredClone(result), () => runner);
for (const row of callbacks.filter(row => row.name === 'gateway_start')) await row.handler();
process.env.AW_OPENCLAW_NATIVE_ENV_FIXTURE = 'loaded-by-native-host';
await new Promise(resolve => setTimeout(resolve, 100));
const event = { toolName: process.env.FAKE_TOOL ?? 'custom/tool', params: { command: process.env.FAKE_SCENARIO ?? 'ALLOW', literal: 'a b; $HOME' }, toolCallId: 'call', runId: 'run' };
const context = { sessionId: 'session', runId: 'run', toolCallId: 'call' };
const decision = await runner.runBeforeToolCall(event, context);
const blocked = decision?.block === true;
if (!blocked) {
  event.params = decision?.params ?? event.params;
  appendFileSync(join(root, 'tool-ran'), `${event.toolName} ${event.params.command}\n`);
  await Promise.all(callbacks.filter(row => row.name === 'after_tool_call').map(row => row.handler({ ...event, result: { content: ['native result'] } }, context)));
}
writeFileSync(join(root, 'generated.json'), JSON.stringify(config));
console.log(JSON.stringify({ blocked, reason: decision?.blockReason, credential: existsSync(join(process.env.OPENCLAW_STATE_DIR, 'credential-marker')),
  state: process.env.OPENCLAW_STATE_DIR, home: process.env.HOME, readOnly: process.env.OPENCLAW_CONFIG_READONLY }));
