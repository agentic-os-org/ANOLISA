#!/usr/bin/env bash
# Exercise the native DSH bundle without requiring a DSH installation.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d /tmp/tokenless-dsh-adapter-test.XXXXXX)"
trap 'rm -rf "$TMP"' EXIT

make -C "$ROOT" stamp-adapter-templates >/dev/null
node --input-type=module - "$ROOT" "$TMP" <<'NODE'
import assert from 'node:assert/strict'
import {
  chmodSync,
  existsSync,
  mkdirSync,
  readFileSync,
  symlinkSync,
  unlinkSync,
  writeFileSync,
} from 'node:fs'
import { join } from 'node:path'

const [root, tmp] = process.argv.slice(2)
const binary = join(tmp, 'tokenless')
const logFile = join(tmp, 'requests.jsonl')
const missingBinary = join(tmp, 'missing-tokenless')
const originalPath = process.env.PATH
writeFileSync(
  binary,
  '#!/usr/bin/env node\n' +
    'const { appendFileSync } = require("node:fs");\n' +
    'process.stdin.setEncoding("utf8"); let input = "";\n' +
    'process.stdin.on("data", chunk => input += chunk);\n' +
    'process.stdin.on("end", () => {\n' +
    '  const request = JSON.parse(input);\n' +
    '  appendFileSync(process.env.TOKENLESS_TEST_LOG, JSON.stringify({ argv: process.argv.slice(2), dataDir: process.env.TOKENLESS_DATA_DIR, statsDb: process.env.TOKENLESS_STATS_DB, stashDb: process.env.TOKENLESS_STASH_DB, request }) + "\\n");\n' +
    '  const mode = process.env.TOKENLESS_TEST_MODE;\n' +
    '  if (request.protocol_version !== 2) process.exit(2);\n' +
    '  if (mode === "fail") process.exit(7);\n' +
    '  if (mode === "timeout") { setTimeout(() => {}, 10000); return; }\n' +
    '  if (mode === "invalid") { process.stdout.write("{"); return; }\n' +
    '  if (mode === "applied-terminated" && request.operation === "post_tool") {\n' +
    '    process.stdout.write(JSON.stringify({ protocol_version: 2, operation: request.operation, attribution: request.attribution, result: { output: "{\\"ok\\":true}\\n", disposition: "applied" } }));\n' +
    '    return;\n' +
    '  }\n' +
    '  if (mode === "applied-multibyte" && request.operation === "post_tool") {\n' +
    '    process.stdout.write(JSON.stringify({ protocol_version: 2, operation: request.operation, attribution: request.attribution, result: { output: "界".repeat(8), disposition: "applied" } }));\n' +
    '    return;\n' +
    '  }\n' +
    '  const result = request.operation === "pre_tool"\n' +
    '    ? { arguments: { ...request.input.arguments, command: "tokenless rtk git status" }, action: "block_and_suggest", output_optimization: "rtk" }\n' +
    '    : ["applied", "wrong-version", "future-version"].includes(mode)\n' +
    '    ? { output: "{\\"ok\\":true}", disposition: "applied" }\n' +
    '    : mode === "tool-error"\n' +
    '      ? { output: request.input.content, disposition: "tool_error", additional_context: "Install the missing dependency and retry." }\n' +
    '      : { output: request.input.content, disposition: "passthrough" };\n' +
    '  process.stdout.write(JSON.stringify({ protocol_version: mode === "wrong-version" ? 1 : mode === "future-version" ? 3 : 2, operation: mode === "wrong-operation" ? "invalid" : request.operation, attribution: request.attribution, result }));\n' +
    '});\n',
)
chmodSync(binary, 0o755)
process.env.TOKENLESS_TEST_LOG = logFile
process.env.PATH = `${tmp}:${originalPath}`

const pluginPath = join(root, 'adapters/tokenless/dsh/dist/index.js')
const plugin = await import(`file://${pluginPath}`)
// DSH checks every DSH peer before installing or loading a profile bundle.
const adapters = join(root, 'adapters/tokenless')
const manifest = JSON.parse(readFileSync(join(adapters, 'manifest.json'), 'utf8'))
const bundle = JSON.parse(readFileSync(join(adapters, 'dsh/package.json'), 'utf8'))
const supported = '>=0.1.0-rc.2 <0.2.0 || >=0.3.0-rc.3 <0.4.0-0'
assert.equal(manifest.targets.dsh.compatibleVersions, supported)
assert.equal(bundle.peerDependencies['@deepseek-ai/dsh-llm'], supported)
assert.equal(bundle.peerDependencies['@deepseek-ai/dsh-tools'], supported)
const cordisPatch = readFileSync(
  join(root, 'adapters/tokenless/dsh/cordis.patch.yml'),
  'utf8',
)
assert.match(cordisPatch, /name:\s+['"]@anolisa\/dsh-tokenless['"]/)
assert.doesNotMatch(cordisPatch, /name:\s+\.\/dist\/index\.js/)

function register(config = {}, hooks) {
  let callback
  let preTool
  let shellEnvContributor
  const ctx = {
    on(event, listener) {
      if (event === 'tools/pre-execute') preTool = listener
      else {
        assert.equal(event, 'tools/post-execute')
        callback = listener
      }
    },
    shellEnv: {
      register(contributor) {
        shellEnvContributor = contributor
      },
    },
  }
  plugin.apply(ctx, config, hooks)
  assert.equal(typeof callback, 'function')
  callback.shellEnvContributor = shellEnvContributor
  callback.preTool = preTool
  return callback
}

function clearRequests() {
  if (existsSync(logFile)) unlinkSync(logFile)
}

function requests() {
  if (!existsSync(logFile)) return []
  return readFileSync(logFile, 'utf8')
    .trim()
    .split('\n')
    .filter(Boolean)
    .map((line) => JSON.parse(line))
}

function success(text = '{"long":"this payload is intentionally long"}', value = { ok: true }) {
  return {
    isError: false,
    value,
    content: [{ type: 'text', text }],
  }
}

const downstreamContext = {
  id: 'downstream-context',
  role: 'user',
  content: [{ type: 'text', text: 'downstream policy context' }],
}
const exec = {
  name: 'api_call',
  callId: 'call-1',
  signal: new AbortController().signal,
  agent: {
    id: 'session-1',
    session: { header: { cwd: tmp } },
  },
}
delete process.env.TOKENLESS_DATA_DIR
delete process.env.TOKENLESS_STATS_DB
delete process.env.TOKENLESS_STASH_DB
assert.equal(register({ tokenlessBin: binary }).preTool, undefined, 'pre-tool RTK is off by default')
for (const enabled of [true, 1, 'true', 'TRUE', 'yes', '1']) {
  assert.equal(typeof register({ tokenlessBin: binary, rtkEnabled: enabled }).preTool, 'function', String(enabled))
}
for (const disabled of [false, 0, 'false', '0', '', null, undefined]) {
  assert.equal(register({ tokenlessBin: binary, rtkEnabled: disabled }).preTool, undefined, String(disabled))
}
const listener = register({ tokenlessBin: binary, rtkEnabled: true })
const shellExec = { ...exec, name: 'bash', arguments: { command: 'git status', description: 'status' } }
const shellSnapshot = structuredClone(shellExec.arguments)
const allow = { kind: 'allow' }
const deny = { kind: 'deny', reason: 'host policy' }
assert.deepEqual(await listener.preTool(shellExec, async () => deny), deny)
assert.equal(requests().length, 0)
const suggestion = await listener.preTool(shellExec, async () => allow)
assert.equal(suggestion.kind, 'deny')
assert.match(suggestion.reason, /Re-execute as: tokenless rtk git status/)
assert.deepEqual(shellExec.arguments, shellSnapshot, 'already-audited arguments stay immutable')
assert.deepEqual(requests()[0].request.input.capabilities, {
  replace_arguments: false, block_and_suggest: true,
})
await listener.preTool({ ...shellExec, name: 'pwsh' }, async () => allow)
assert.equal(requests().at(-1).request.input.tool_name, 'PowerShell')
const retry = { ...shellExec, callId: 'retry', arguments: { command: 'tokenless rtk git status' } }
clearRequests()
assert.equal(await listener.preTool(retry, async () => allow), allow)
await listener(retry, success(), async () => ({ kind: 'accept' }))
assert.equal(requests()[0].request.input.output_optimization, 'rtk')
assert.equal(requests()[0].request.input.capabilities.recovery.kind, 'none')
clearRequests()
assert.equal(await listener.preTool(retry, async () => allow), allow)
assert.equal(requests()[0].request.operation, 'pre_tool', 'retry exemption is consumed')
await listener(retry, success(), async () => ({ kind: 'accept' }))
assert.equal(requests().at(-1).request.input.output_optimization, 'none')
// A later policy rejection or an aborted result must also consume the exemption.
for (const rejected of [false, true]) {
  await listener.preTool(shellExec, async () => allow)
  const controller = new AbortController()
  if (!rejected) controller.abort()
  const ended = { ...retry, signal: controller.signal }
  await listener(ended, success(), async () => rejected ? { kind: 'reject' } : { kind: 'accept' })
  clearRequests()
  await listener.preTool(retry, async () => allow)
  assert.equal(requests()[0].request.operation, 'pre_tool')
}
clearRequests()
await listener({ ...retry, agent: { id: 'different-agent' } }, success(), async () => ({ kind: 'accept' }))
assert.equal(requests()[0].request.input.output_optimization, 'none')
clearRequests()
assert.equal(register({ rtkEnabled: false }).preTool, undefined)
assert.equal(await listener.preTool({ ...shellExec, parent: Symbol('nested') }, async () => allow), allow)
assert.equal(requests().length, 0)
for (const mode of ['fail', 'invalid', 'wrong-operation']) {
  process.env.TOKENLESS_TEST_MODE = mode
  assert.equal(await listener.preTool(shellExec, async () => allow), allow)
}
delete process.env.TOKENLESS_TEST_MODE
clearRequests()
assert.equal(plugin.name, 'anolisa-tokenless')
assert.deepEqual(plugin.inject, ['tools', 'shellEnv'])
assert.deepEqual(listener.shellEnvContributor.variables, {
  DSH_TOKENLESS_DATA_DIR: {
    description: 'Workspace-local Tokenless state used by Marker recovery.',
  },
  DSH_TOKENLESS_STATS_DB: {
    description: 'Tokenless statistics database selected by the DSH host.',
  },
  DSH_TOKENLESS_STASH_DB: {
    description: 'Tokenless Stash database selected by the DSH host.',
  },
})
assert.deepEqual(listener.shellEnvContributor.resolve(exec), {
  DSH_TOKENLESS_DATA_DIR: join(tmp, '.tokenless'),
})

// DSH contributes host facts; Core owns detection, compression, and selection.
process.env.TOKENLESS_TEST_MODE = 'applied'
clearRequests()
let nextCalled = false
const applied = await listener(exec, success(), async () => {
  nextCalled = true
  return { kind: 'accept', additionalContexts: [downstreamContext] }
})
assert.equal(nextCalled, true)
assert.deepEqual(applied.content, [{ type: 'text', text: '{"ok":true}' }])
assert.deepEqual(applied.additionalContexts, [downstreamContext])
assert.equal(readFileSync(join(tmp, '.tokenless', '.gitignore'), 'utf8'), '*\n')
assert.deepEqual(requests(), [{
  argv: ['compress'],
  dataDir: join(tmp, '.tokenless'),
  request: {
    protocol_version: 2,
    operation: 'post_tool',
    attribution: {
      agent_id: 'dsh',
      session_id: 'session-1',
      tool_use_id: 'call-1',
    },
    input: {
      result_kind: 'tool',
      tool_name: 'api_call',
      content: '{"long":"this payload is intentionally long"}',
      status: 'success',
      content_origin: 'api_response',
      output_optimization: 'none',
      capabilities: {
        replace_output: true,
        recovery: { kind: "shell" },
        replace_with_text: true,
      },
    },
  },
}])

// The host bash tool renders a finished run as stdout, then a marked stderr
// section behind a single newline, then status markers such as an exit code.
// A truncated stream carries its spill notice inside that stream's text.
function streamText(output) {
  if (typeof output === 'string') return output
  if (!output.truncated) return output.text
  return `${output.text}\n[output truncated; full output: ${output.spillPath ?? '(unavailable)'}]`
}

function renderResult(stdout, stderr, markers = []) {
  let body = streamText(stdout)
  const err = streamText(stderr)
  if (err.length > 0) {
    if (body.length > 0 && !body.endsWith('\n')) body += '\n'
    body += `[stderr]\n${err}`
  }
  if (markers.length === 0) return body
  if (!body.endsWith('\n')) body += '\n'
  return body + markers.join('\n')
}

// Successful foreground shell output with both streams compresses the longer
// one and re-renders the framing when that shrinks output. Stdout usually ends
// with a newline, so no extra one separates the sections.
const shellSuccessExec = { ...exec, name: 'Bash', arguments: { command: 'cargo test' } }
const shellStdout = 'compiler output line\n'.repeat(40)
const shellStderr = 'warning: unused variable\n'
const shellValue = (stdout = shellStdout) => ({
  kind: 'foreground',
  exitCode: 0,
  signal: null,
  timedOut: false,
  stdout: { text: stdout, truncated: false },
  stderr: { text: shellStderr, truncated: false },
})
const compressedStreams = `{"ok":true}\n[stderr]\n${shellStderr}`
clearRequests()
const shellApplied = await listener(
  shellSuccessExec,
  success(renderResult(shellStdout, shellStderr), shellValue()),
  async () => ({ kind: 'accept' }),
)
assert.deepEqual(shellApplied.content, [{
  type: 'text',
  text: compressedStreams,
}])
const shellRequest = requests()[0].request
assert.equal(shellRequest.input.content, shellStdout)
assert.equal(shellRequest.input.status, 'success')
assert.equal(shellRequest.input.content_origin, 'command_output')
assert.equal(shellRequest.input.capabilities.replace_output, true)
assert.equal(shellRequest.input.capabilities.replace_with_text, true)
assert.equal(shellRequest.input.result_kind, 'tool')

// Stdout that does not end with a newline gets the separating newline.
const unterminatedStdout = 'compiler output without final newline'
clearRequests()
const unterminatedApplied = await listener(
  shellSuccessExec,
  success(renderResult(unterminatedStdout, shellStderr), shellValue(unterminatedStdout)),
  async () => ({ kind: 'accept' }),
)
assert.deepEqual(unterminatedApplied.content, [{
  type: 'text',
  text: compressedStreams,
}])
assert.equal(requests()[0].request.input.content, unterminatedStdout)

// Status markers the host appends after the streams survive the re-render.
for (const markers of [['[exit code: 1]'], ['[timed out after 5000ms]', '[exit code: 1]']]) {
  clearRequests()
  const markedApplied = await listener(
    shellSuccessExec,
    success(renderResult(shellStdout, shellStderr, markers), shellValue()),
    async () => ({ kind: 'accept' }),
  )
  assert.deepEqual(markedApplied.content, [{
    type: 'text',
    text: renderResult('{"ok":true}', shellStderr, markers),
  }])
  assert.equal(requests()[0].request.input.content, shellStdout)
}

// When re-rendering would not shrink the result, keep the original decision.
const briefStdout = 'hi'
const briefStderr = 'w'
const briefDecision = { kind: 'accept' }
clearRequests()
assert.strictEqual(await listener(
  shellSuccessExec,
  success(renderResult(briefStdout, briefStderr), {
    ...shellValue(briefStdout),
    stderr: { text: briefStderr, truncated: false },
  }),
  async () => briefDecision,
), briefDecision)
assert.equal(requests()[0].request.input.content, briefStdout)

// A truncated stdout carries its truncation notice inside the rendered text,
// so the result keeps the rendered-content path instead of rewriting it.
const truncatedStdout = { text: shellStdout, truncated: true }
clearRequests()
const truncApplied = await listener(
  shellSuccessExec,
  success(renderResult(truncatedStdout, shellStderr), {
    ...shellValue(),
    stdout: truncatedStdout,
  }),
  async () => ({ kind: 'accept' }),
)
assert.deepEqual(truncApplied.content, [{ type: 'text', text: '{"ok":true}' }])
assert.equal(
  requests()[0].request.input.content,
  renderResult(truncatedStdout, shellStderr),
)
// The notice stays out of Core's reach when the structured stdout itself
// already ends with it; the host then appends its own spill notice as well.
const noticedStdout = `${shellStdout}\n[output truncated; full output: command output]`
const noticedStdoutValue = { text: noticedStdout, truncated: true }
clearRequests()
const innerNoticeApplied = await listener(
  shellSuccessExec,
  success(renderResult(noticedStdoutValue, shellStderr), {
    ...shellValue(),
    stdout: noticedStdoutValue,
  }),
  async () => ({ kind: 'accept' }),
)
assert.deepEqual(innerNoticeApplied.content, [{ type: 'text', text: '{"ok":true}' }])
assert.equal(requests()[0].request.input.content, renderResult(noticedStdoutValue, shellStderr))

// Stdout without a stderr section keeps the rendered path, status markers
// included.
const stdoutOnly = { ...shellValue(), stderr: { text: '', truncated: false } }
for (const rendered of [shellStdout, renderResult(shellStdout, '', ['[exit code: 0]'])]) {
  clearRequests()
  const stdoutOnlyApplied = await listener(
    shellSuccessExec,
    success(rendered, stdoutOnly),
    async () => ({ kind: 'accept' }),
  )
  assert.deepEqual(stdoutOnlyApplied.content, [{ type: 'text', text: '{"ok":true}' }])
  assert.equal(requests()[0].request.input.content, rendered)
}

// A truncated stderr keeps its truncation notice verbatim in the host tail
// while the complete stdout is compressed.
const truncatedStderr = { text: shellStderr, truncated: true }
clearRequests()
const noticedApplied = await listener(
  shellSuccessExec,
  success(renderResult(shellStdout, truncatedStderr), {
    ...shellValue(),
    stderr: truncatedStderr,
  }),
  async () => ({ kind: 'accept' }),
)
assert.deepEqual(noticedApplied.content, [{
  type: 'text',
  text: renderResult('{"ok":true}', truncatedStderr),
}])
assert.equal(requests()[0].request.input.content, shellStdout)

// Rendered text that is not the stream frame keeps the rendered path, so
// nothing the host wrote is discarded: text that does not start with the
// frame, or a frame placed behind other host text.
const emptyStdout = {
  ...shellValue(),
  stdout: { text: '', truncated: false },
}
for (const [rendered, value] of [
  [`stderr:\n${shellStderr}`, emptyStdout],
  [`${shellStdout}${shellStderr}`, shellValue()],
  [`stdout:\n${shellStdout}stderr:\n${shellStderr}`, shellValue()],
  [`prefix\n${renderResult(shellStdout, shellStderr)}`, shellValue()],
]) {
  clearRequests()
  const renderedApplied = await listener(
    shellSuccessExec,
    success(rendered, value),
    async () => ({ kind: 'accept' }),
  )
  assert.deepEqual(renderedApplied.content, [{ type: 'text', text: '{"ok":true}' }])
  assert.equal(requests()[0].request.input.content, rendered)
}

// A projection replaced by a later waterfall listener is sent as rendered
// text: the adapter does not rebuild it from the structured streams.
clearRequests()
const replacedProjection = {
  kind: 'accept',
  content: [{ type: 'text', text: renderResult(shellStdout, shellStderr) }],
}
const replacedApplied = await listener(
  shellSuccessExec,
  success(renderResult(shellStdout, shellStderr), shellValue()),
  async () => replacedProjection,
)
assert.deepEqual(replacedApplied.content, [{ type: 'text', text: '{"ok":true}' }])
assert.equal(
  requests()[0].request.input.content,
  renderResult(shellStdout, shellStderr),
)

// A result whose stderr is longer than its stdout offers stderr, the stream
// that carries most of the text. Stdout, the section marker and the host tail
// stay verbatim, so stderr-heavy successes such as install logs keep their
// compression instead of handing Core a three-byte stdout.
const brief = 'ok\n'
const heavyStderr = 'warning: unused variable\n'.repeat(40)
const stderrValue = (stdout, stderr = heavyStderr, truncated = false) => ({
  ...shellValue(stdout),
  stderr: { text: stderr, truncated },
})
clearRequests()
const heavyApplied = await listener(
  shellSuccessExec,
  success(renderResult(brief, heavyStderr), stderrValue(brief)),
  async () => ({ kind: 'accept' }),
)
assert.deepEqual(heavyApplied.content, [{
  type: 'text',
  text: renderResult(brief, '{"ok":true}'),
}])
const heavyRequest = requests()[0].request
assert.equal(heavyRequest.input.content, heavyStderr)
assert.equal(heavyRequest.input.status, 'success')
assert.equal(heavyRequest.input.content_origin, 'command_output')
assert.equal(heavyRequest.input.capabilities.replace_output, true)
assert.equal(heavyRequest.input.capabilities.replace_with_text, true)

// Empty stdout leaves stderr as the only stream, behind its section marker.
clearRequests()
const stderrOnlyApplied = await listener(
  shellSuccessExec,
  success(renderResult('', heavyStderr), stderrValue('')),
  async () => ({ kind: 'accept' }),
)
assert.deepEqual(stderrOnlyApplied.content, [{ type: 'text', text: '[stderr]\n{"ok":true}' }])
assert.equal(requests()[0].request.input.content, heavyStderr)

// Stdout that does not end with a newline keeps its separating newline in
// front of the compressed stderr section.
const bareStdout = 'ok'
clearRequests()
const bareApplied = await listener(
  shellSuccessExec,
  success(renderResult(bareStdout, heavyStderr), stderrValue(bareStdout)),
  async () => ({ kind: 'accept' }),
)
assert.deepEqual(bareApplied.content, [{
  type: 'text',
  text: renderResult(bareStdout, '{"ok":true}'),
}])
assert.equal(requests()[0].request.input.content, heavyStderr)

// Status markers behind a dominant stderr survive the re-render.
for (const markers of [['[exit code: 1]'], ['[timed out after 5000ms]', '[exit code: 1]']]) {
  clearRequests()
  const heavyMarked = await listener(
    shellSuccessExec,
    success(renderResult(brief, heavyStderr, markers), stderrValue(brief)),
    async () => ({ kind: 'accept' }),
  )
  assert.deepEqual(heavyMarked.content, [{
    type: 'text',
    text: renderResult(brief, '{"ok":true}', markers),
  }])
  assert.equal(requests()[0].request.input.content, heavyStderr)
}

// Streams of equal length keep stdout as the offered stream.
const tied = 'same length stream\n'
clearRequests()
const tiedApplied = await listener(
  shellSuccessExec,
  success(renderResult(tied, tied), stderrValue(tied, tied)),
  async () => ({ kind: 'accept' }),
)
assert.deepEqual(tiedApplied.content, [{
  type: 'text',
  text: renderResult('{"ok":true}', tied),
}])
assert.equal(requests()[0].request.input.content, tied)

// A dominant stderr that would not shrink keeps the original decision.
const tinyDecision = { kind: 'accept' }
clearRequests()
assert.strictEqual(await listener(
  shellSuccessExec,
  success(renderResult('hi', 'warn'), stderrValue('hi', 'warn')),
  async () => tinyDecision,
), tinyDecision)
assert.equal(requests()[0].request.input.content, 'warn')

// A replacement exactly as long as the rendered text keeps the original too.
const equalStdout = 'same length\n'
const equalDecision = { kind: 'accept' }
for (const [rendered, value] of [
  [renderResult(equalStdout, equalStdout), stderrValue(equalStdout, equalStdout)],
  [renderResult('ab', 'k'.repeat(11)), stderrValue('ab', 'k'.repeat(11))],
]) {
  clearRequests()
  assert.strictEqual(await listener(
    shellSuccessExec,
    success(rendered, value),
    async () => equalDecision,
  ), equalDecision)
}

// UTF-16 length is not the model-visible size: a shorter multibyte string can
// still be larger in UTF-8 bytes, so it must not replace the rendered result.
process.env.TOKENLESS_TEST_MODE = 'applied-multibyte'
const multibyteStdout = 'a'.repeat(20)
const multibyteRendered = renderResult(multibyteStdout, 'b')
const multibyteValue = {
  kind: 'foreground',
  exitCode: 0,
  signal: null,
  timedOut: false,
  stdout: { text: multibyteStdout, truncated: false },
  stderr: { text: 'b', truncated: false },
}
const multibyteDecision = { kind: 'accept' }
clearRequests()
assert.strictEqual(await listener(
  shellSuccessExec,
  success(multibyteRendered, multibyteValue),
  async () => multibyteDecision,
), multibyteDecision)
assert.equal(requests()[0].request.input.content, multibyteStdout)
process.env.TOKENLESS_TEST_MODE = 'applied'

// The host places the truncation notice behind a truncated stream, so a
// dominant stderr that is truncated is not offered: the result keeps the
// rendered path rather than losing the notice.
const heavyTruncatedStderr = { text: heavyStderr, truncated: true }
clearRequests()
const heavyTruncated = await listener(
  shellSuccessExec,
  success(renderResult(brief, heavyTruncatedStderr), stderrValue(brief, heavyStderr, true)),
  async () => ({ kind: 'accept' }),
)
assert.deepEqual(heavyTruncated.content, [{ type: 'text', text: '{"ok":true}' }])
assert.equal(requests()[0].request.input.content, renderResult(brief, heavyTruncatedStderr))

// Rendered text that does not start with the frame keeps the rendered path
// for a dominant stderr too.
for (const [rendered, value] of [
  [`stderr:\n${heavyStderr}`, stderrValue('')],
  [`prefix\n${renderResult(brief, heavyStderr)}`, stderrValue(brief)],
]) {
  clearRequests()
  const heavyRendered = await listener(
    shellSuccessExec,
    success(rendered, value),
    async () => ({ kind: 'accept' }),
  )
  assert.deepEqual(heavyRendered.content, [{ type: 'text', text: '{"ok":true}' }])
  assert.equal(requests()[0].request.input.content, rendered)
}

// A projection replaced by a later listener is still sent as rendered text
// when stderr is the longer stream.
clearRequests()
const heavyProjection = {
  kind: 'accept',
  content: [{ type: 'text', text: renderResult(brief, heavyStderr) }],
}
const heavyReplaced = await listener(
  shellSuccessExec,
  success(renderResult(brief, heavyStderr), stderrValue(brief)),
  async () => heavyProjection,
)
assert.deepEqual(heavyReplaced.content, [{ type: 'text', text: '{"ok":true}' }])
assert.equal(requests()[0].request.input.content, renderResult(brief, heavyStderr))

// A replacement that already ends with a newline gets no second one before
// the stderr section or the status markers, whichever stream was offered.
process.env.TOKENLESS_TEST_MODE = 'applied-terminated'
const unterminatedStderr = 'warning: unused variable'.repeat(3)
for (const [rendered, value, expected] of [
  [renderResult(shellStdout, shellStderr), shellValue(), renderResult('{"ok":true}\n', shellStderr)],
  [renderResult(brief, heavyStderr, ['[exit code: 1]']), stderrValue(brief), renderResult(brief, '{"ok":true}\n', ['[exit code: 1]'])],
  [renderResult(shellStdout, unterminatedStderr, ['[exit code: 1]']), stderrValue(shellStdout, unterminatedStderr), renderResult('{"ok":true}\n', unterminatedStderr, ['[exit code: 1]'])],
]) {
  clearRequests()
  const terminatedApplied = await listener(
    shellSuccessExec,
    success(rendered, value),
    async () => ({ kind: 'accept' }),
  )
  assert.deepEqual(terminatedApplied.content, [{ type: 'text', text: expected }])
}
// Stderr that the host ended with its own line break keeps exactly one in
// front of the markers.
clearRequests()
const plainStderrApplied = await listener(
  shellSuccessExec,
  success(renderResult(brief, unterminatedStderr, ['[exit code: 1]']), stderrValue(brief, unterminatedStderr)),
  async () => ({ kind: 'accept' }),
)
assert.deepEqual(plainStderrApplied.content, [{
  type: 'text',
  text: renderResult(brief, '{"ok":true}\n', ['[exit code: 1]']),
}])
assert.equal(requests()[0].request.input.content, unterminatedStderr)
process.env.TOKENLESS_TEST_MODE = 'applied'

// A CLI found only through an absolute plugin path cannot support the bare
// command emitted by a Marker.
const isolatedPath = join(tmp, 'isolated-path')
mkdirSync(isolatedPath)
symlinkSync(process.execPath, join(isolatedPath, 'node'))
process.env.PATH = isolatedPath
for (const [responseCompressionEnabled, replacement] of [
  [false, 'none'], [true, 'lossless_only'],
]) {
  const preTool = register({
    tokenlessBin: binary, rtkEnabled: true, responseCompressionEnabled,
  }).preTool
  clearRequests()
  await preTool(shellExec, async () => allow)
  assert.equal(requests()[0].request.input.capabilities.post_tool_replacement, replacement)
}
clearRequests()
await listener(exec, success('ordinary output'), async () => ({ kind: 'accept' }))
assert.equal(
  requests()[0].request.input.capabilities.recovery.kind, "none",
)
process.env.PATH = `${tmp}:${originalPath}`

// A different bare CLI cannot recover payloads written by the selected CLI.
const mismatchedPath = join(tmp, 'mismatched-path')
mkdirSync(mismatchedPath)
symlinkSync(process.execPath, join(mismatchedPath, 'node'))
writeFileSync(join(mismatchedPath, 'tokenless'), '#!/bin/sh\nexit 1\n')
chmodSync(join(mismatchedPath, 'tokenless'), 0o755)
process.env.PATH = mismatchedPath
clearRequests()
await listener(exec, success('ordinary output'), async () => ({ kind: 'accept' }))
assert.equal(
  requests()[0].request.input.capabilities.recovery.kind, "none",
)
process.env.PATH = `${tmp}:${originalPath}`

// Relative PATH entries cannot identify the future Shell call's executable
// because DSH runs that call from the session workspace, not the plugin cwd.
const pluginCwd = join(tmp, 'plugin-cwd')
const relativeWorkspace = join(tmp, 'relative-workspace')
mkdirSync(pluginCwd)
mkdirSync(relativeWorkspace)
symlinkSync(binary, join(pluginCwd, 'tokenless'))
const originalCwd = process.cwd()
process.chdir(pluginCwd)
process.env.PATH = `.:${originalPath}`
clearRequests()
await listener({
  ...exec,
  agent: {
    ...exec.agent,
    session: { header: { cwd: relativeWorkspace } },
  },
}, success('ordinary output'), async () => ({ kind: 'accept' }))
assert.equal(
  requests()[0].request.input.capabilities.recovery.kind, "none",
)
process.chdir(originalCwd)
process.env.PATH = `${tmp}:${originalPath}`

// DSH receives file-level database overrides under managed names while Core
// keeps the original host environment.
const customDataDir = join(tmp, 'custom-state')
process.env.TOKENLESS_DATA_DIR = customDataDir
process.env.TOKENLESS_STATS_DB = join(customDataDir, 'custom-stats.db')
process.env.TOKENLESS_STASH_DB = join(customDataDir, 'custom-stash.db')
assert.deepEqual(listener.shellEnvContributor.resolve(exec), {
  DSH_TOKENLESS_DATA_DIR: customDataDir,
  DSH_TOKENLESS_STATS_DB: join(customDataDir, 'custom-stats.db'),
  DSH_TOKENLESS_STASH_DB: join(customDataDir, 'custom-stash.db'),
})
clearRequests()
await listener(exec, success('ordinary output'), async () => ({ kind: 'accept' }))
assert.equal(requests()[0].statsDb, join(customDataDir, 'custom-stats.db'))
assert.equal(requests()[0].stashDb, join(customDataDir, 'custom-stash.db'))
delete process.env.TOKENLESS_DATA_DIR
delete process.env.TOKENLESS_STATS_DB
delete process.env.TOKENLESS_STASH_DB

// Existing adapter-owned ignore rules are preserved while the state-wide rule
// is appended before Core can persist complete tool output.
const existingWorkspace = join(tmp, 'existing-workspace')
mkdirSync(join(existingWorkspace, '.tokenless'), { recursive: true })
writeFileSync(join(existingWorkspace, '.tokenless', '.gitignore'), '*.tmp\n')
process.env.TOKENLESS_TEST_MODE = 'passthrough'
clearRequests()
const existingDecision = { kind: 'accept' }
const existingResult = await listener(
  {
    ...exec,
    agent: { ...exec.agent, session: { header: { cwd: existingWorkspace } } },
  },
  success('ordinary output'),
  async () => existingDecision,
)
assert.strictEqual(existingResult, existingDecision)
assert.equal(requests().length, 1)
assert.equal(
  readFileSync(join(existingWorkspace, '.tokenless', '.gitignore'), 'utf8'),
  '*.tmp\n*\n',
)

// Plain text still reaches Core instead of being classified by the adapter.
process.env.TOKENLESS_TEST_MODE = 'passthrough'
clearRequests()
const plainDecision = { kind: 'accept' }
const plain = await listener(exec, success('ordinary plain text'), async () => plainDecision)
assert.strictEqual(plain, plainDecision)
assert.equal(requests()[0].request.input.content, 'ordinary plain text')

// Successful marker-directed recovery is labeled so Core cannot compress it again.
process.env.TOKENLESS_TEST_MODE = 'passthrough'
const marker = '<<tokenless:0123456789abcdef01234567>>'
for (const command of [
  `tokenless retrieve '${marker}'`,
  `tokenless retrieve "${marker}"`,
  'tokenless retrieve ABCDEF0123456789ABCDEF01',
]) {
  clearRequests()
  const decision = { kind: 'accept' }
  const retrieve = await listener(
    { ...exec, name: 'Bash', arguments: { command } },
    success('full payload', { exitCode: 0 }),
    async () => decision,
  )
  assert.strictEqual(retrieve, decision)
  const sentRequest = requests()[0].request
  assert.equal(sentRequest.input.result_kind, 'retrieve', command)
  assert.equal(sentRequest.input.capabilities.recovery.kind, "none", command)
}

// Similar shell syntax remains an ordinary recoverable tool result.
for (const command of [
  `relative/tokenless retrieve '${marker}'`,
  `/usr/bin/tokenless retrieve '${marker}'`,
  `'/usr/local/bin/tokenless' retrieve '${marker}'`,
  `'/tmp/tokenless test/tokenless' retrieve '${marker}'`,
  `tokenless retrieve ${marker}`,
  'tokenless retrieve 0123456789abcdef01234567 # comment',
  'tokenless retrieve 0123456789abcdef0123456\\7',
  "tokenless retrieve $'0123456789abcdef01234567'",
  'tokenless retrieve\n0123456789abcdef01234567',
  'tokenless retrieve 0123456789abcdef01234567\u00a0',
  `tokenless retrieve '${marker}' | jq .`,
  `tokenless retrieve '${marker}' > recovered.json`,
  `tokenless retrieve '${marker}'; echo done`,
  `tokenless retrieve '${marker}' extra`,
  'tokenless retrieve <<tokenless:not-a-hash>>',
]) {
  clearRequests()
  await listener(
    { ...exec, name: 'Bash', arguments: { command } },
    success('ordinary output', { exitCode: 0 }),
    async () => ({ kind: 'accept' }),
  )
  const sentRequest = requests()[0].request
  assert.equal(sentRequest.input.result_kind, 'tool', command)
  assert.equal(sentRequest.input.capabilities.recovery.kind, "shell", command)
}

clearRequests()
await listener(
  { ...exec, name: 'web_search', arguments: { command: `tokenless retrieve '${marker}'` } },
  success('ordinary output', { exitCode: 0 }),
  async () => ({ kind: 'accept' }),
)
assert.equal(requests()[0].request.input.result_kind, 'tool')
assert.equal(requests()[0].request.input.capabilities.recovery.kind, "shell")

// A downstream content projection is the model-visible input sent to Core.
clearRequests()
await listener(exec, success('original'), async () => ({
  kind: 'accept',
  content: [{ type: 'text', text: 'downstream replacement' }],
}))
assert.equal(requests()[0].request.input.content, 'downstream replacement')

// Content origin is an explicit host translation, not an adapter policy knob.
const categories = JSON.parse(readFileSync(
  join(root, 'adapters/tokenless/common/hooks/tool_categories.json'),
  'utf8',
))
for (const name of categories.layer_1_skip.tools) {
  clearRequests()
  await listener({ ...exec, name }, success(), async () => ({ kind: 'accept' }))
  assert.equal(requests()[0].request.input.content_origin, 'file_content', name)
}
for (const name of categories.layer_2_shell.tools) {
  clearRequests()
  await listener({ ...exec, name }, success(undefined, { exitCode: 0 }), async () => ({ kind: 'accept' }))
  assert.equal(requests()[0].request.input.content_origin, 'command_output', name)
}
clearRequests()
await listener(exec, success(), async () => ({ kind: 'accept' }))
assert.equal(requests()[0].request.input.content_origin, 'api_response')
assert.equal(requests()[0].request.input.command, undefined)

// Core classifies plain file prints as file_read from the shell command line.
clearRequests()
await listener(
  { ...exec, name: 'Bash', arguments: { command: 'cat page.html' } },
  success(undefined, { exitCode: 0 }),
  async () => ({ kind: 'accept' }),
)
assert.equal(requests()[0].request.input.command, 'cat page.html')

// Unsafe replacement shapes and a blocking downstream policy remain untouched.
clearRequests()
const block = {
  kind: 'block',
  feedback: [{ type: 'text', text: 'policy blocked this result' }],
  additionalContexts: [downstreamContext],
}
assert.strictEqual(await listener(exec, success(), async () => block), block)
assert.equal(requests().length, 0)

const mixedDecision = { kind: 'accept' }
assert.strictEqual(await listener(exec, {
  isError: false,
  value: { ok: true },
  content: [
    { type: 'text', text: 'text' },
    { type: 'image', attachment: { id: 'image-1' } },
  ],
}, async () => mixedDecision), mixedDecision)
assert.equal(requests().length, 0)

const valueDecision = {
  kind: 'accept',
  value: { canonical: true },
  additionalContexts: [downstreamContext],
}
assert.strictEqual(await listener(exec, success(), async () => valueDecision), valueDecision)
assert.equal(requests().length, 0)

// Raw and structured command failures delegate diagnosis to Core.
process.env.TOKENLESS_TEST_MODE = 'tool-error'
clearRequests()
const rawFailure = await listener(exec, {
  isError: true,
  error: { message: 'command not found: jq', info: { name: 'Error', code: 'FAILED' } },
  content: [{ type: 'text', text: 'jq could not run' }],
}, async () => ({ kind: 'accept', additionalContexts: [downstreamContext] }))
assert.equal(rawFailure.additionalContexts.length, 2)
assert.strictEqual(rawFailure.additionalContexts[0], downstreamContext)
assert.match(rawFailure.additionalContexts[1].content[0].text, /Install the missing dependency/)
assert.equal(rawFailure.additionalContexts[1].source.plugin, 'anolisa-tokenless')
let request = requests()[0].request
assert.equal(request.input.status, 'error')
assert.equal(request.input.capabilities.replace_output, false)
assert.equal(request.input.capabilities.replace_with_text, false)
assert.match(request.input.content, /command not found: jq/)

clearRequests()
await listener(exec, {
  isError: true,
  error: { message: 'generic failure' },
  content: [{ type: 'text', text: 'stale display content' }],
}, async () => ({
  kind: 'accept',
  content: [{ type: 'text', text: 'permission denied after downstream replacement' }],
}))
assert.match(requests()[0].request.input.content, /permission denied after downstream replacement/)
assert.doesNotMatch(requests()[0].request.input.content, /stale display content/)

const bashExec = {
  ...exec,
  name: 'Bash',
  arguments: { command: `tokenless retrieve '${marker}'` },
}
clearRequests()
const commandFailure = await listener(bashExec, success('rendered command output', {
  kind: 'foreground',
  exitCode: 1,
  timedOut: false,
  stdout: { text: 'command stdout must not drive diagnosis', truncated: false },
  stderr: { text: 'permission denied', truncated: false },
}), async () => ({ kind: 'accept' }))
assert.equal(commandFailure.additionalContexts.length, 1)
request = requests()[0].request
assert.equal(request.input.status, 'error')
assert.equal(request.input.result_kind, 'tool')
assert.equal(request.input.capabilities.recovery.kind, "none")
assert.equal(request.input.content_origin, 'command_output')
assert.equal(request.input.content, 'permission denied')

clearRequests()
await listener(bashExec, success('permission denied\n[exit code: 1]', {
  kind: 'foreground',
  exitCode: 1,
  timedOut: false,
  stdout: { text: 'permission denied', truncated: false },
  stderr: { text: '', truncated: false },
}), async () => ({ kind: 'accept' }))
request = requests()[0].request
assert.equal(request.input.status, 'error')
assert.equal(request.input.content_origin, 'command_output')
assert.equal(request.input.capabilities.replace_output, false)
assert.equal(request.input.content, 'permission denied')

clearRequests()
await listener(bashExec, success('(no output)\n[exit code: 1]', {
  kind: 'foreground',
  exitCode: 1,
  timedOut: false,
  stdout: { text: '', truncated: false },
  stderr: { text: '', truncated: false },
}), async () => ({ kind: 'accept' }))
request = requests()[0].request
assert.equal(request.input.status, 'error')
assert.equal(request.input.content, '')

const pwshExec = { ...exec, name: 'pwsh' }
clearRequests()
await listener(pwshExec, success('rendered PowerShell output', {
  kind: 'foreground',
  exitCode: 1,
  signal: null,
  timedOut: false,
  stdout: { text: '', truncated: false },
  stderr: { text: 'access denied', truncated: false },
}), async () => ({ kind: 'accept' }))
request = requests()[0].request
assert.equal(request.input.status, 'error')
assert.equal(request.input.content_origin, 'command_output')
assert.equal(request.input.capabilities.replace_output, true)
assert.equal(request.input.exit_code, 1)
assert.equal('stderr' in request.input, false)
assert.equal('cwd' in request.input, false)
assert.equal('original_command' in request.input, false)
assert.equal(request.input.content, 'rendered PowerShell output')

// Replaceable structured command errors apply replacement without appending additional_context.
const prevMode = process.env.TOKENLESS_TEST_MODE
process.env.TOKENLESS_TEST_MODE = 'applied'
const errorText = 'verbose compile log\n'.repeat(30)
clearRequests()
const appliedError = await listener(pwshExec, {
  isError: false,
  value: { kind: 'foreground', exitCode: 2, signal: null, timedOut: false, stdout: { text: errorText }, stderr: { text: 'warn' } },
  content: [{ type: 'text', text: errorText }],
}, async () => ({ kind: 'accept', additionalContexts: [downstreamContext] }))
assert.deepEqual(appliedError.content, [{ type: 'text', text: '{"ok":true}' }])
assert.deepEqual(appliedError.additionalContexts, [downstreamContext])
assert.equal(requests()[0].request.input.exit_code, 2)
assert.equal('stderr' in requests()[0].request.input, false)
assert.equal('cwd' in requests()[0].request.input, false)
if (prevMode === undefined) delete process.env.TOKENLESS_TEST_MODE
else process.env.TOKENLESS_TEST_MODE = prevMode

clearRequests()
await listener(bashExec, success('[killed by signal: SIGTERM]', {
  kind: 'foreground',
  exitCode: null,
  signal: 'SIGTERM',
  timedOut: false,
  stdout: { text: '', truncated: false },
  stderr: { text: '', truncated: false },
}), async () => ({ kind: 'accept' }))
request = requests()[0].request
assert.equal(request.input.status, 'error')
assert.equal(request.input.content_origin, 'command_output')
assert.equal(request.input.capabilities.replace_output, false)
assert.equal(request.input.content, 'terminated by signal: SIGTERM')

// Shell-shaped business data from an API tool remains a successful result.
process.env.TOKENLESS_TEST_MODE = 'applied'
clearRequests()
const businessResult = await listener(exec, success('business record', {
  exitCode: 1,
  timedOut: true,
  stderr: { text: 'archived failure text' },
}), async () => ({ kind: 'accept' }))
assert.deepEqual(businessResult.content, [{ type: 'text', text: '{"ok":true}' }])
assert.equal(requests()[0].request.input.status, 'success')

// A downstream command value is authoritative and can still receive guidance.
process.env.TOKENLESS_TEST_MODE = 'tool-error'
clearRequests()
const replacementValue = {
  kind: 'foreground',
  exitCode: 1,
  stderr: { text: 'connection refused', truncated: false },
}
const replacementFailure = await listener(bashExec, success(), async () => ({
  kind: 'accept',
  value: replacementValue,
  additionalContexts: [downstreamContext],
}))
assert.strictEqual(replacementFailure.value, replacementValue)
assert.equal(replacementFailure.additionalContexts.length, 2)
request = requests()[0].request
assert.equal(request.input.status, 'error')
assert.equal(request.input.capabilities.replace_output, false)
assert.equal(request.input.content, 'connection refused')

// Let DSH validate an invalid downstream value instead of rejecting in Tokenless.
const circularError = {}
circularError.self = circularError
const circularValue = {
  kind: 'foreground',
  exitCode: 1,
  stderr: { text: 'permission denied', truncated: false },
  error: circularError,
}
clearRequests()
const circularFailure = await listener(bashExec, success(), async () => ({
  kind: 'accept',
  value: circularValue,
}))
assert.strictEqual(circularFailure.value, circularValue)
assert.match(requests()[0].request.input.content, /permission denied/)

// DSH cancellation is distinguished from a tool error when it reaches the seam.
process.env.TOKENLESS_TEST_MODE = 'passthrough'
clearRequests()
await listener(exec, {
  isError: true,
  error: {
    message: 'operation aborted',
    info: { name: 'AbortError', code: 'ABORTED_BEFORE_DISPATCH' },
  },
  content: [{ type: 'text', text: 'operation aborted' }],
}, async () => ({ kind: 'accept' }))
assert.equal(requests()[0].request.input.status, 'interrupted')

clearRequests()
let abortedNextCalled = false
const abortedDecision = { kind: 'accept' }
const aborted = await listener({
  ...exec,
  signal: AbortSignal.abort(),
}, success(), async () => {
  abortedNextCalled = true
  return abortedDecision
})
assert.equal(abortedNextCalled, true)
assert.strictEqual(aborted, abortedDecision)
assert.equal(requests().length, 0)

// Code Mode child success is not replaceable, but failures still get guidance.
clearRequests()
const parentDecision = { kind: 'accept' }
assert.strictEqual(await listener(
  { ...exec, parent: {} },
  success(),
  async () => parentDecision,
), parentDecision)
assert.equal(requests().length, 0)

process.env.TOKENLESS_TEST_MODE = 'tool-error'
const parentFailure = await listener({ ...bashExec, parent: {} }, success('failed', {
  exitCode: 1,
  stderr: { text: 'permission denied', truncated: false },
}), async () => ({ kind: 'accept' }))
assert.equal(parentFailure.additionalContexts.length, 1)

// Disabling compression does not disable Core-owned error diagnostics.
const disabledListener = register({
  tokenlessBin: binary,
  responseCompressionEnabled: false,
})
clearRequests()
assert.strictEqual(await disabledListener(exec, success(), async () => plainDecision), plainDecision)
assert.equal(requests().length, 0)
const disabledFailure = await disabledListener(exec, {
  isError: true,
  error: { message: 'permission denied' },
  content: [{ type: 'text', text: 'permission denied' }],
}, async () => ({ kind: 'accept' }))
assert.equal(disabledFailure.additionalContexts.length, 1)

// Missing binaries, non-zero exits, timeouts, and malformed responses fail open.
async function failOpen(mode, callback = listener) {
  process.env.TOKENLESS_TEST_MODE = mode
  clearRequests()
  const original = success()
  const snapshot = structuredClone(original)
  const decision = { kind: 'accept', content: original.content }
  const actual = await callback(exec, original, async () => decision)
  assert.strictEqual(actual, decision)
  assert.deepEqual(original, snapshot)
  assert.deepEqual(decision.content, snapshot.content)
}
await failOpen('fail')
await failOpen('invalid')
await failOpen('wrong-version')
await failOpen('future-version')
await failOpen('wrong-operation')
const timeoutListener = register({ tokenlessBin: binary, timeoutMs: 20 })
await failOpen('timeout', timeoutListener)
const missingListener = register({ tokenlessBin: missingBinary })
await failOpen('missing', missingListener)
assert.equal(requests().length, 0)

// Attribution remains configurable without restoring compression policy knobs.
process.env.TOKENLESS_TEST_MODE = 'passthrough'
clearRequests()
const attributedListener = register({ tokenlessBin: binary, agentId: 'custom-dsh' })
await attributedListener({
  name: 'api_call',
  signal: new AbortController().signal,
}, success(), async () => ({ kind: 'accept' }))
assert.deepEqual(requests()[0].request.attribution, { agent_id: 'custom-dsh' })

// Optional hooks must never break fail-open or trigger duplicate telemetry reports.
{
  const original = success()
  const decision = { kind: 'accept', content: original.content }
  const events = []
  const throwResolve = register({ tokenlessBin: binary }, {
    resolveBinary() { throw new Error('resolver failed') },
    onOperation(ev) { events.push(ev); throw new Error('telemetry failed') },
  })
  assert.strictEqual(await throwResolve(exec, original, async () => decision), decision)
  assert.equal(events.length, 1)
  assert.match(events[0].error.message, /resolver failed/)

  const skipEvents = []
  const skipListener = register({ tokenlessBin: binary }, {
    resolveBinary() { return undefined },
    onOperation(ev) { skipEvents.push(ev); throw new Error('telemetry failed') },
  })
  assert.strictEqual(await skipListener(exec, original, async () => decision), decision)
  assert.equal(skipEvents.length, 1)
  assert.equal(skipEvents[0].skipped, 'binary_unavailable')

  process.env.TOKENLESS_TEST_MODE = 'applied'
  const okEvents = []
  const throwOnOk = register({ tokenlessBin: binary }, {
    onOperation(ev) { okEvents.push(ev); throw new Error('telemetry failed') },
  })
  const applied = await throwOnOk(exec, original, async () => ({ kind: 'accept' }))
  assert.deepEqual(applied.content, [{ type: 'text', text: '{"ok":true}' }])
  assert.equal(okEvents.length, 1)
  assert.equal(okEvents[0].response.disposition, 'applied')

  process.env.TOKENLESS_TEST_MODE = 'fail'
  const errEvents = []
  const throwOnErr = register({ tokenlessBin: binary }, {
    onOperation(ev) { errEvents.push(ev); throw new Error('telemetry failed') },
  })
  assert.strictEqual(await throwOnErr(exec, original, async () => decision), decision)
  assert.equal(errEvents.length, 1)
  assert.ok(errEvents[0].error)
}

console.log('native DSH adapter tests passed')
NODE
