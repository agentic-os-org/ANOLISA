import assert from 'node:assert/strict'
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { afterEach, describe, it } from 'node:test'
import { fileURLToPath } from 'node:url'
import { apply } from '../src/host/index.js'
import { RETRIEVE_TOOL_NAME } from '../src/host/recovery.js'
import { createMockCordis, findFileRecursive, makeLargeDiff, waitForReady } from './helpers.mjs'

const TEST_DIR = dirname(fileURLToPath(import.meta.url))
const PLUGIN_DIR = resolve(TEST_DIR, '..')
const EXPECTED_VERSION = process.env.TOKENLESS_EXPECTED_VERSION || '0.9.9'

function locateRealBinary() {
  if (process.env.TOKENLESS_BIN) return process.env.TOKENLESS_BIN
  const host = `${process.platform}-${process.arch}`
  const exe = process.platform === 'win32' ? 'tokenless.exe' : 'tokenless'
  return findFileRecursive(join(PLUGIN_DIR, '.cache', 'extracted', `v${EXPECTED_VERSION}`, host), exe)
}

const tempDirs = []
function makeTemp(prefix) {
  const dir = mkdtempSync(join(tmpdir(), prefix))
  tempDirs.push(dir)
  return dir
}

afterEach(() => {
  while (tempDirs.length > 0) rmSync(tempDirs.pop(), { recursive: true, force: true })
})

describe('adapter integration with real tokenless binary', () => {
  const realBin = locateRealBinary()

  it('compresses in headless mode, recovers original via tokenless_retrieve without global PATH, and survives restart', { skip: !realBin }, async () => {
    const origPath = process.env.PATH
    const origHome = process.env.HOME
    const origDataDir = process.env.TOKENLESS_DATA_DIR
    const origBin = process.env.TOKENLESS_BIN
    const workspace = makeTemp('tl-ws-')
    const dshHome = makeTemp('tl-dsh-')
    const fakeHome = makeTemp('tl-home-')
    const emptyBinDir = makeTemp('tl-emptypath-')
    // Confirm no `tokenless` exists on PATH.
    process.env.PATH = `${emptyBinDir}:${dirname(process.execPath)}`
    process.env.HOME = fakeHome
    delete process.env.TOKENLESS_DATA_DIR
    delete process.env.TOKENLESS_BIN

    try {
      // 1. While binary is not yet prepared, calls pass through unchanged (fail-open).
      const pendingHost = createMockCordis({ withConnection: true, dshHome })
      apply(pendingHost.ctx, { tokenlessBin: realBin, autoPrepare: false })
      const rawDiff = makeLargeDiff()
      const agent = { id: 'sess-1', session: { id: 'sess-1', header: { cwd: workspace }, readEvents: async () => [] } }
      const pendingDecision = await pendingHost.emitPostExecute(
        { name: 'bash', callId: 'call-0', agent, arguments: { command: 'git diff' } },
        { isError: false, content: [{ type: 'text', text: rawDiff }], value: { exit_code: 0 } },
      )
      assert.equal(pendingDecision.content, undefined)
      pendingHost.dispose()

      // 2. Full flow with connection (RPC) + real binary (no global tokenless on PATH).
      const host = createMockCordis({ withConnection: true, dshHome })
      apply(host.ctx, { tokenlessBin: realBin })
      const diag = await waitForReady(host.callRpc)
      assert.equal(diag.binary.cliVersion, EXPECTED_VERSION)
      assert.ok(diag.binary.rtkVersion, 'Expected embedded RTK version')
      // Only tokenless_retrieve may be registered as a model-callable tool.
      assert.deepEqual([...host.tools.keys()], [RETRIEVE_TOOL_NAME])

      // shellEnv only publishes DSH_* keys and does not mutate PATH.
      assert.equal(host.shellEnvs.length, 1)
      const shellVars = host.shellEnvs[0].resolve({ agent })
      for (const key of Object.keys(shellVars)) {
        assert.ok(key.startsWith('DSH_'), `Unexpected non-DSH env key: ${key}`)
      }
      assert.equal(shellVars.DSH_TOKENLESS_BIN, realBin)
      assert.equal(process.env.PATH, `${emptyBinDir}:${dirname(process.execPath)}`)

      const decision = await host.emitPostExecute(
        { name: 'bash', callId: 'call-1', agent, arguments: { command: 'git diff' } },
        { isError: false, content: [{ type: 'text', text: rawDiff }], value: { exit_code: 0 } },
      )
      assert.equal(decision.kind, 'accept')
      assert.ok(Array.isArray(decision.content) && decision.content.length === 1)
      const compressed = decision.content[0].text
      assert.ok(compressed.length < rawDiff.length, `Expected compressed (${compressed.length}) < raw (${rawDiff.length})`)
      assert.ok(compressed.includes('tokenless_retrieve'), `Expected tool recovery instruction in:\n${compressed}`)

      // Workspace .tokenless/.gitignore was created cleanly.
      const gitignore = readFileSync(join(workspace, '.tokenless', '.gitignore'), 'utf8')
      assert.ok(gitignore.split(/\r?\n/).includes('*'))

      // Recover original text via tokenless_retrieve tool.
      const hashMatch = /hash_or_marker=([0-9a-f]{24})/.exec(compressed)
      assert.ok(hashMatch, 'Expected 24-hex hash_or_marker in compressed output')
      const hash = hashMatch[1]
      const retrieveTool = host.tools.get(RETRIEVE_TOOL_NAME)
      const retrieved = await retrieveTool.execute({ hash_or_marker: hash }, { agent, callId: 'call-ret-1' })
      assert.equal(retrieved.hash, hash)
      assert.equal(retrieved.payload, rawDiff)
      const rendered = retrieveTool.output.render({ hash_or_marker: hash }, retrieved)
      assert.equal(rendered[0].text, rawDiff)

      // Post-execute on tokenless_retrieve must NOT re-compress the retrieved text.
      const retrievePost = await host.emitPostExecute(
        { name: RETRIEVE_TOOL_NAME, callId: 'call-ret-1', agent, arguments: { hash_or_marker: hash } },
        { isError: false, content: rendered, value: retrieved },
      )
      assert.equal(retrievePost.content, undefined)

      // Unauthorized hash is rejected.
      await assert.rejects(
        () => retrieveTool.execute({ hash_or_marker: 'deadbeefdeadbeefdeadbeef' }, { agent, callId: 'call-bad' }),
      )

      // Dashboard RPC reflects the real compression record.
      const dash = await host.callRpc('dashboard', { range: 'today' })
      assert.ok(dash.overview.savedTokens > 0)
      assert.equal(dash.overview.callCount, 1)
      assert.equal(dash.sessions.total, 1)
      assert.equal(dash.sessions.items[0].sessionId, 'sess-1')

      host.dispose()

      // 3. Resumed session on a fresh plugin instance (simulating restart/upgrade).
      // Reasoning blocks must not authorize recovery of a stashed marker.
      const reasoningHost = createMockCordis({ withConnection: true, dshHome })
      apply(reasoningHost.ctx, { tokenlessBin: realBin })
      await waitForReady(reasoningHost.callRpc)
      const reasoningAgent = {
        id: 'sess-1',
        session: {
          id: 'sess-1',
          header: { cwd: workspace },
          readEvents: async (fromSeq = 0) => {
            const log = [{
              seq: 0,
              type: 'assistant/message',
              data: { message: { role: 'assistant', content: [{ type: 'reasoning', text: compressed }] } },
            }]
            return log.slice(fromSeq)
          },
        },
      }
      await reasoningHost.emitPreStep({ agent: reasoningAgent, messages: [], turn: 2, step: 1 })
      await assert.rejects(
        () => reasoningHost.tools.get(RETRIEVE_TOOL_NAME)
          .execute({ hash_or_marker: hash }, { agent: reasoningAgent, callId: 'call-ret-reasoning' }),
      )
      reasoningHost.dispose()

      // DSH 0.3.x stores tool/result text under event.data.message.content.
      const resumedHost = createMockCordis({ withConnection: true, dshHome })
      apply(resumedHost.ctx, { tokenlessBin: realBin })
      await waitForReady(resumedHost.callRpc)
      const resumedAgent = {
        id: 'sess-1',
        session: {
          id: 'sess-1',
          header: { cwd: workspace },
          readEvents: async (fromSeq = 0) => {
            const log = [{
              seq: 0,
              type: 'tool/result',
              data: { message: { role: 'tool', content: [{ type: 'text', text: compressed }] } },
            }]
            return log.slice(fromSeq)
          },
        },
      }
      await resumedHost.emitPreStep({ agent: resumedAgent, messages: [], turn: 2, step: 1 })
      const resumedRetrieved = await resumedHost.tools.get(RETRIEVE_TOOL_NAME)
        .execute({ hash_or_marker: hash }, { agent: resumedAgent, callId: 'call-ret-2' })
      assert.equal(resumedRetrieved.payload, rawDiff)
      resumedHost.dispose()

      // 4. Aborting the first scan while readEvents() is pending must not advance lastSeq.
      const abortHost = createMockCordis({ withConnection: true, dshHome })
      apply(abortHost.ctx, { tokenlessBin: realBin })
      await waitForReady(abortHost.callRpc)
      const readOffsets = []
      const ac1 = new AbortController()
      const log = [{
        seq: 0,
        type: 'tool/result',
        data: { message: { role: 'tool', content: [{ type: 'text', text: compressed }] } },
      }]
      const abortAgent = {
        id: 'sess-1',
        session: {
          id: 'sess-1',
          header: { cwd: workspace },
          readEvents: async (fromSeq = 0) => {
            readOffsets.push(fromSeq)
            if (readOffsets.length === 1) ac1.abort()
            return log.slice(fromSeq)
          },
        },
      }
      await abortHost.emitPreStep({ agent: abortAgent, messages: [], turn: 2, step: 1, signal: ac1.signal })
      await abortHost.emitPreStep({ agent: abortAgent, messages: [], turn: 2, step: 2 })
      assert.deepEqual(readOffsets, [0, 0])
      const afterAbortRetrieved = await abortHost.tools.get(RETRIEVE_TOOL_NAME)
        .execute({ hash_or_marker: hash }, { agent: abortAgent, callId: 'call-ret-3' })
      assert.equal(afterAbortRetrieved.payload, rawDiff)
      abortHost.dispose()
    } finally {
      process.env.PATH = origPath
      if (origHome === undefined) delete process.env.HOME; else process.env.HOME = origHome
      if (origDataDir === undefined) delete process.env.TOKENLESS_DATA_DIR; else process.env.TOKENLESS_DATA_DIR = origDataDir
      if (origBin === undefined) delete process.env.TOKENLESS_BIN; else process.env.TOKENLESS_BIN = origBin
    }
  })

  it('keeps RTK opt-in by default and suggests absolute bundled CLI path when enabled', { skip: !realBin }, async () => {
    const workspace = makeTemp('tl-rtk-ws-')
    const dshHome = makeTemp('tl-rtk-dsh-')
    const agent = { id: 'sess-rtk', session: { id: 'sess-rtk', header: { cwd: workspace }, readEvents: async () => [] } }

    const defaultHost = createMockCordis({ withConnection: true, dshHome })
    apply(defaultHost.ctx, { tokenlessBin: realBin })
    await waitForReady(defaultHost.callRpc)
    const d1 = await defaultHost.emitPreExecute({ name: 'bash', callId: 'c1', agent, arguments: { command: 'git status' } })
    assert.equal(d1.kind, 'allow')
    defaultHost.dispose()

    const rtkHost = createMockCordis({ withConnection: true, dshHome })
    apply(rtkHost.ctx, { tokenlessBin: realBin, rtkEnabled: true })
    await waitForReady(rtkHost.callRpc)
    const d2 = await rtkHost.emitPreExecute({ name: 'bash', callId: 'c2', agent, arguments: { command: 'git status' } })
    assert.equal(d2.kind, 'deny')
    assert.ok(d2.reason.startsWith('[tokenless:rewrite] Re-execute as: '), d2.reason)
    assert.ok(d2.reason.includes(realBin), `Expected bundled CLI path in rewrite: ${d2.reason}`)
    assert.ok(d2.reason.includes('rtk'), `Expected rtk subcommand in rewrite: ${d2.reason}`)
    rtkHost.dispose()
  })

  it('fails open when CLI errors and still compresses with no connection service (panel closed)', { skip: !realBin }, async () => {
    const workspace = makeTemp('tl-headless-')
    const dshHome = makeTemp('tl-headless-dsh-')
    const agent = { id: 'sess-h', session: { id: 'sess-h', header: { cwd: workspace }, readEvents: async () => [] } }

    // Headless mode (no connection service).
    const headless = createMockCordis({ withConnection: false, dshHome })
    apply(headless.ctx, { tokenlessBin: realBin })
    await new Promise((r) => setTimeout(r, 250))
    const rawDiff = makeLargeDiff()
    const dec = await headless.emitPostExecute(
      { name: 'bash', callId: 'ch1', agent, arguments: { command: 'git diff' } },
      { isError: false, content: [{ type: 'text', text: rawDiff }], value: { exit_code: 0 } },
    )
    assert.ok(dec.content[0].text.length < rawDiff.length)
    headless.dispose()

    // Broken CLI binary fails open and preserves real tool error.
    const badDir = makeTemp('tl-badcli-')
    const badBin = join(badDir, 'tokenless')
    writeFileSync(badBin, '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "tokenless 0.9.9"; exit 0; fi\necho "boom" >&2\nexit 1\n', { mode: 0o755 })
    const badHost = createMockCordis({ withConnection: true, dshHome: makeTemp('tl-bad-dsh-') })
    apply(badHost.ctx, { tokenlessBin: badBin })
    await waitForReady(badHost.callRpc)
    const errDec = await badHost.emitPostExecute(
      { name: 'bash', callId: 'cb1', agent, arguments: { command: 'false' } },
      { isError: true, error: { message: 'command failed' }, content: [{ type: 'text', text: 'real error' }] },
    )
    assert.equal(errDec.kind, 'accept')
    assert.equal(errDec.content, undefined)
    const diag = await badHost.callRpc('diagnostics')
    assert.ok(diag.lifecycle.lastError, 'Expected lastError to be captured in diagnostics')
    badHost.dispose()
  })

  it('compresses non-command JSON responses and structured command errors, and reports dry-run config', { skip: !realBin }, async () => {
    const origHome = process.env.HOME
    const workspace = makeTemp('tl-types-ws-')
    const dshHome = makeTemp('tl-types-dsh-')
    const fakeHome = makeTemp('tl-types-home-')
    process.env.HOME = fakeHome
    try {
      const host = createMockCordis({ withConnection: true, dshHome })
      apply(host.ctx, { tokenlessBin: realBin })
      await waitForReady(host.callRpc)
      const agent = { id: 'sess-types', session: { id: 'sess-types', header: { cwd: workspace }, readEvents: async () => [] } }

      // Non-command API response (pretty-printed JSON array).
      const bigJson = JSON.stringify(
        Array.from({ length: 120 }, (_, i) => ({
          id: i + 1,
          name: `service-endpoint-${i + 1}`,
          status: i % 2 === 0 ? 'healthy' : 'degraded',
          region: 'us-east-1',
          description: `Automated inventory record number ${i + 1} with repeated metadata fields`,
        })),
        null,
        2,
      )
      const apiDec = await host.emitPostExecute(
        { name: 'fetch_inventory', callId: 'c-json', agent, arguments: { url: 'https://example.invalid/api' } },
        { isError: false, content: [{ type: 'text', text: bigJson }], value: { ok: true } },
      )
      assert.ok(Array.isArray(apiDec.content) && apiDec.content[0].text.length < bigJson.length)

      // Structured command error (exit_code: 1) with compressible output preserves error semantics.
      const errDiff = makeLargeDiff()
      const cmdErrDec = await host.emitPostExecute(
        { name: 'bash', callId: 'c-err', agent, arguments: { command: 'git diff --exit-code' } },
        { isError: false, content: [{ type: 'text', text: errDiff }], value: { exit_code: 1 } },
      )
      assert.ok(Array.isArray(cmdErrDec.content) && cmdErrDec.content[0].text.length < errDiff.length)

      // Dry-run & stats-disabled config visibility in dashboard and diagnostics.
      const tlCfgDir = join(fakeHome, '.tokenless')
      mkdirSync(tlCfgDir, { recursive: true })
      writeFileSync(join(tlCfgDir, 'config.json'), JSON.stringify({ compression_enabled: false, stats_enabled: false }))
      const dash = await host.callRpc('dashboard', { range: 'today' })
      assert.equal(dash.configState.dryRun, true)
      assert.equal(dash.configState.statsEnabled, false)
      assert.equal(dash.overview.callCount, 2)
      host.dispose()
    } finally {
      if (origHome === undefined) delete process.env.HOME; else process.env.HOME = origHome
    }
  })
})
