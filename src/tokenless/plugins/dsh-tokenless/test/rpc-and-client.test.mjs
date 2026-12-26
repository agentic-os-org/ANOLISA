import assert from 'node:assert/strict'
import { dirname, join, resolve } from 'node:path'
import { describe, it } from 'node:test'
import { fileURLToPath } from 'node:url'
import vm from 'node:vm'
import { bundleClient } from '../scripts/build.mjs'
import { createTokenlessApi } from '../src/client/api.js'
import { createDashboard } from '../src/client/Dashboard.js'
import { createDiagnosticsModal } from '../src/client/DiagnosticsModal.js'
import { locales } from '../src/client/locales.js'
import { formatCleanupResult } from '../src/client/StorageModal.js'
import { handleRpcFetchRequest, registerRpcRoute, RPC_ENDPOINT, RPC_PATH } from '../src/host/rpc.js'

const TEST_DIR = dirname(fileURLToPath(import.meta.url))
const PLUGIN_DIR = resolve(TEST_DIR, '..')

const DSH_PLATFORM_MODULES = new Set([
  'react',
  'react/jsx-runtime',
  'react-dom',
  'react-dom/client',
  '@deepseek-ai/cordis',
  'zod',
  '@tanstack/react-virtual',
  '@deepseek-ai/dsh-client-store',
  '@deepseek-ai/dsh-client-ui-slots',
  '@deepseek-ai/dsh-client-ui-primitives',
  '@deepseek-ai/dsh-client-ui-dockkit',
])

describe('rpc and client bundle', () => {
  it('validates client-request envelopes and matches DSH server-response schema', async () => {
    const handlers = {
      ping: async (params) => ({ pong: params.x ?? 1 }),
      boom: async () => { throw new Error('expected failure') },
    }
    const post = (body) => handleRpcFetchRequest(
      new Request(`http://localhost${RPC_PATH}`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: typeof body === 'string' ? body : JSON.stringify(body),
      }),
      handlers,
    ).then((r) => r.json())

    const ok = await post({ type: 'client-request', rpcId: 'r1', method: RPC_ENDPOINT, payload: { action: 'ping', params: { x: 42 } } })
    assert.deepEqual(ok, { type: 'server-response', rpcId: 'r1', result: { ok: true, value: { pong: 42 } } })

    const badJson = await post('{not-json')
    assert.equal(badJson.result.ok, false)
    assert.equal(typeof badJson.result.error.details, 'object')

    const badMethod = await post({ type: 'client-request', rpcId: 'r2', method: 'other', payload: { action: 'ping' } })
    assert.equal(badMethod.result.ok, false)
    assert.equal(badMethod.result.error.code, 'tokenless/bad-request')

    const unknown = await post({ type: 'client-request', rpcId: 'r3', method: RPC_ENDPOINT, payload: { action: 'missing' } })
    assert.equal(unknown.result.ok, false)
    assert.equal(unknown.result.error.code, 'tokenless/unknown-action')

    const boom = await post({ type: 'client-request', rpcId: 'r4', method: RPC_ENDPOINT, payload: { action: 'boom' } })
    assert.equal(boom.result.ok, false)
    assert.equal(boom.result.error.message, 'expected failure')
    assert.deepEqual(boom.result.error.details, {})
  })

  it('rejects non-owner principals on connection.rpc fallback channel', async () => {
    let mountedHandler
    const ctx = {
      inject(_names, cb) {
        cb({
          connection: {
            rpc: {
              handle(channel, handler) {
                assert.equal(channel, '/tokenless')
                mountedHandler = handler
              },
            },
          },
          effect() {},
        })
      },
    }
    const rpc = registerRpcRoute(ctx, { diagnostics: async () => ({ ok: 1 }) })
    assert.equal(rpc.getStatus().transport, 'connection.rpc')

    const denied = await mountedHandler('rpc', { action: 'diagnostics' }, undefined, { principal: { kind: 'guest' } })
    assert.equal(denied.ok, false)
    assert.equal(denied.error.code, 'tokenless/forbidden')

    const allowed = await mountedHandler('rpc', { action: 'diagnostics' }, undefined, { principal: { kind: 'owner' } })
    assert.deepEqual(allowed, { ok: true, value: { ok: 1 } })
  })

  it('round-trips createTokenlessApi and falls back on HTTP 404', async () => {
    const calls = []
    const api = createTokenlessApi({
      rpc: {
        async call(channel, endpoint, payload) {
          calls.push([channel, endpoint, payload.action])
          if (channel === '/api') throw new Error('transport failure for /api/tokenless/rpc: HTTP 404')
          return { ok: true, value: { status: 'ready' } }
        },
      },
    })
    const res = await api.retryInit()
    assert.deepEqual(res, { status: 'ready' })
    assert.deepEqual(calls, [
      ['/api', 'tokenless/rpc', 'retryInit'],
      ['/tokenless', 'rpc', 'retryInit'],
    ])

    let cleanPayload
    const cleanApi = createTokenlessApi({
      rpc: {
        async call(_channel, _endpoint, payload) {
          cleanPayload = payload
          return { ok: true, value: { deletedRows: 1 } }
        },
      },
    })
    await cleanApi.storageClean('delete-30d', {
      action: 'clear-all',
      confirm: false,
      cutoffAt: 12345,
      targets: [{ dbId: 'db1', maxRowId: 7, clearEpoch: 0 }],
    })
    assert.deepEqual(cleanPayload, {
      action: 'storageClean',
      params: {
        action: 'delete-30d',
        confirm: true,
        cutoffAt: 12345,
        targets: [{ dbId: 'db1', maxRowId: 7, clearEpoch: 0 }],
      },
    })
  })

  it('bundles dist/client.js using only DSH baseline platform modules and registers native slots', () => {
    const code = bundleClient(join(PLUGIN_DIR, 'src', 'client'), '@anolisa/dsh-tokenless')
    let loaded
    const sandbox = {
      window: {
        __ModuleLoader__: {
          load(def) { loaded = def },
        },
      },
      console,
      setTimeout,
      clearTimeout,
    }
    vm.runInNewContext(code, sandbox, { filename: 'dist/client.js' })
    assert.ok(loaded, 'Expected window.__ModuleLoader__.load to be called')
    assert.equal(loaded.id, '@anolisa/dsh-tokenless')

    const css = loaded.meta().stylesheets['style.css'].text()
    assert.ok(css.includes('.tl-root'))
    assert.ok(css.includes('--dsw-alias-'))
    assert.equal(css.includes('data-ds-dark-theme'), false)
    assert.equal(css.includes('data-ds-theme-source'), false)
    assert.ok(css.includes('.tl-modal-wide[role=\'dialog\']'))
    assert.ok(css.includes('.tl-modal-content'))
    assert.ok(css.includes('.tl-diag-summary'))
    assert.equal(css.includes('.tl-diag-grid'), false)
    assert.ok(css.includes('.tl-storage-done--warn'))

    const requiredModules = []
    const forwardRefButton = { $$typeof: Symbol.for('react.forward_ref'), render: () => null }
    const mockReact = {
      Fragment: Symbol.for('react.fragment'),
      createElement: (type, props, ...children) => ({ type, props, children }),
      useState: (init) => [typeof init === 'function' ? init() : init, () => {}],
      useEffect: () => {},
      useRef: (init) => ({ current: init }),
      useCallback: (fn) => fn,
      useMemo: (fn) => fn(),
    }
    const plugin = loaded.factory((spec) => {
      requiredModules.push(spec)
      assert.ok(DSH_PLATFORM_MODULES.has(spec), `Non-baseline module required without dsh.client.external: ${spec}`)
      if (spec === 'react') return mockReact
      if (spec === 'react-dom') return { createPortal: (node) => node }
      if (spec === '@deepseek-ai/dsh-client-ui-primitives') return { Button: forwardRefButton }
      return {}
    })

    assert.deepEqual([...plugin.inject], ['slots', 'locale', 'connection'])
    assert.deepEqual(requiredModules.sort(), [
      '@deepseek-ai/dsh-client-ui-primitives',
      'react',
      'react-dom',
    ])

    const localesRegistered = []
    const slotsRegistered = []
    let disposed = false
    plugin.apply({
      locale: {
        register(ns, dicts) {
          localesRegistered.push({ ns, langs: Object.keys(dicts).sort() })
          return () => { disposed = true }
        },
        bind: () => (key) => key,
      },
      slots: {
        inject(_name, fn) { fn() },
        register(meta, component) { slotsRegistered.push({ meta, component }) },
      },
      connection: { rpc: { call: async () => ({ ok: true, value: {} }) } },
      on: () => () => {},
      get: () => undefined,
      effect(fn) { this._cleanup = fn() },
      _cleanup: undefined,
    })

    assert.deepEqual(localesRegistered, [{ ns: 'tokenless', langs: ['en', 'zh'] }])
    const mainSlot = slotsRegistered.find((s) => s.meta.name === 'main' && s.meta.key === 'tokenless')
    const navSlot = slotsRegistered.find((s) => s.meta.name === 'sidebar.panellist' && s.meta.id === 'tokenless')
    assert.ok(mainSlot, 'Expected main/tokenless slot')
    assert.ok(navSlot, 'Expected sidebar.panellist/tokenless slot')
    const iconEl = navSlot.component({ size: 16 })
    assert.equal(iconEl.type, 'svg', 'sidebar.panellist icon must return <svg> directly')
    const tree = mainSlot.component({ t: (key) => key, ...mainSlot.meta.inject() })
    let forwardRefButtonCount = 0
    const walk = (node) => {
      if (!node || typeof node !== 'object') return
      if (Array.isArray(node)) { node.forEach(walk); return }
      if (node.type === forwardRefButton) forwardRefButtonCount += 1
      if (node.children) walk(node.children)
    }
    walk(tree)
    assert.ok(forwardRefButtonCount >= 2, 'Expected forwardRef host Button to be used for toolbar buttons')
    assert.equal(disposed, false)
  })

  it('renders diagnostics summary as two unclipped lines and keeps locale keys symmetric', () => {
    assert.deepEqual(Object.keys(locales.zh).sort(), Object.keys(locales.en).sort())
    const mockReact = {
      Fragment: Symbol.for('react.fragment'),
      createElement: (type, props, ...children) => ({ type, props, children }),
    }
    const Modal = (props) => props
    const Button = { $$typeof: Symbol.for('react.forward_ref'), render: () => null }
    const DiagnosticsModal = createDiagnosticsModal(mockReact, { Modal, Button })
    const t = (key) => locales.zh[key] ?? key
    const el = DiagnosticsModal({
      open: true,
      loading: false,
      error: null,
      t,
      onClose: () => {},
      onRecheck: () => {},
      onRetryInit: () => {},
      data: {
        overallStatus: 'ok',
        pluginVersion: '0.9.9',
        platform: 'linux',
        arch: 'x64',
        binary: { status: 'ready', reused: false, source: 'bundled', cliVersion: '0.9.9', rtkVersion: '0.49.0', binaryPath: '/tmp/tokenless' },
        lifecycle: { hooksRegistered: true, rpcTransport: 'connection.fetch' },
        configState: { responseCompressionEnabled: true, dryRun: false, rtkEnabled: false, statsEnabled: true },
        recovery: { available: true, activeMethod: { kind: 'tool' }, toolName: 'tokenless_retrieve' },
        storage: { totalBytes: 1024, agentRecords: 2, otherAgentRecords: 0, databases: [] },
        checks: [],
      },
    })
    assert.equal(el.type, Modal)
    assert.equal(el.props.className, 'tl-modal-wide')
    assert.equal(el.props.contentClassName, 'tl-modal-content')
    const classes = []
    const texts = []
    const walk = (node) => {
      if (typeof node === 'string' || typeof node === 'number') { texts.push(String(node)); return }
      if (!node || typeof node !== 'object') return
      if (Array.isArray(node)) { node.forEach(walk); return }
      if (node.props?.className) classes.push(node.props.className)
      if (node.children) walk(node.children)
    }
    walk(el)
    assert.equal(classes.filter((c) => c === 'tl-diag-summary-line').length, 2)
    assert.equal(classes.filter((c) => c === 'tl-diag-row').length, 10)
    assert.equal(classes.includes('tl-diag-grid'), false)
    const joined = texts.join(' ')
    assert.ok(joined.includes('运行中'))
    assert.ok(joined.includes('插件 v0.9.9 · CLI v0.9.9'))
    assert.equal(joined.includes('RTK'), false)
  })

  it('surfaces scopeTruncated in the dashboard footer when scope.truncated is true', () => {
    const mockData = {
      syncedAt: Date.now(),
      overview: {
        savedTokens: 100,
        beforeTokens: 200,
        afterTokens: 100,
        savingsRate: 0.5,
        callCount: 1,
        dedupToolCalls: 1,
        recordCount: 1,
        savedBytes: 400,
        equivalent128k: 0,
        dryRunExcludedCount: 0,
      },
      trend: { granularity: 'hour', buckets: [] },
      sessions: { items: [], total: 0, offset: 0, limit: 20, hasMore: false },
      hasHistoricalRecords: true,
      scope: { agentId: 'dsh', discoveredCount: 1, existingCount: 1, truncated: true, databases: [], errors: [] },
      configState: { responseCompressionEnabled: true, dryRun: false, statsEnabled: true },
      binaryStatus: { status: 'ready' },
    }
    let injectedData = false
    const mockReact = {
      Fragment: Symbol.for('react.fragment'),
      createElement: (type, props, ...children) => ({ type, props, children }),
      useState: (init) => {
        if (init === null && !injectedData) {
          injectedData = true
          return [mockData, () => {}]
        }
        return [typeof init === 'function' ? init() : init, () => {}]
      },
      useEffect: () => {},
      useRef: (init) => ({ current: init }),
      useCallback: (fn) => fn,
      useMemo: (fn) => fn(),
    }
    const icons = new Proxy({}, { get: () => () => null })
    const Dashboard = createDashboard(mockReact, { createPortal: (n) => n }, icons, {})
    const tree = Dashboard({ t: (key) => locales.en[key] ?? key, api: {} })
    const texts = []
    const walk = (node) => {
      if (typeof node === 'string' || typeof node === 'number') { texts.push(String(node)); return }
      if (!node || typeof node !== 'object') return
      if (Array.isArray(node)) { node.forEach(walk); return }
      if (node.children) walk(node.children)
    }
    walk(tree)
    assert.ok(texts.join('').includes(locales.en.scopeTruncated))
  })

  it('formats storage cleanup results for clean, partial, and all-skipped responses', () => {
    const tEn = (key) => locales.en[key] ?? key
    const tZh = (key) => locales.zh[key] ?? key

    const clean = formatCleanupResult({
      updatedRows: 2,
      deletedRows: 1,
      processedDbs: [{ reclaimedBytes: 2048 }],
      skippedDbs: [],
    }, tEn)
    assert.deepEqual(clean, {
      tone: 'ok',
      text: 'Done: updated 2, deleted 1 records, reclaimed 2 KB.',
    })

    const partial = formatCleanupResult({
      updatedRows: 1,
      deletedRows: 0,
      processedDbs: [{ reclaimedBytes: 1024 }],
      skippedDbs: [
        { dbId: 'a', reason: 'Database file is not writable' },
        { dbId: 'b', reason: 'Database file is not writable' },
      ],
    }, tEn)
    assert.equal(partial.tone, 'warn')
    assert.equal(partial.text, 'Updated 1, deleted 0 records, reclaimed 1 KB; skipped 2 database(s) (Database file is not writable).')

    const resetReason = 'Database was reset after preview; refresh cleanup preview before retrying'
    const allSkippedEn = formatCleanupResult({
      updatedRows: 0,
      deletedRows: 0,
      processedDbs: [],
      skippedDbs: [{ dbId: 'a', reason: resetReason }],
    }, tEn)
    assert.equal(allSkippedEn.tone, 'warn')
    assert.equal(allSkippedEn.text.includes('Done:'), false)
    assert.equal(allSkippedEn.text, `No databases were cleaned: skipped 1 (${resetReason}).`)

    const allSkippedZh = formatCleanupResult({
      updatedRows: 0,
      deletedRows: 0,
      processedDbs: [],
      skippedDbs: [{ dbId: 'a', reason: resetReason }],
    }, tZh)
    assert.equal(allSkippedZh.tone, 'warn')
    assert.equal(allSkippedZh.text, `未清理任何数据库：已跳过 1 个（${resetReason}）。`)
  })
})
