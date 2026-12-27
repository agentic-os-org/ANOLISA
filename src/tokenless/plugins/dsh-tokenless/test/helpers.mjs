import assert from 'node:assert/strict'
import { existsSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import { RPC_ENDPOINT, RPC_PATH } from '../src/host/rpc.js'

export function findFileRecursive(dir, filename) {
  if (!existsSync(dir)) return undefined
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name)
    if (entry.isFile() && entry.name === filename) return full
    if (entry.isDirectory()) {
      const found = findFileRecursive(full, filename)
      if (found) return found
    }
  }
  return undefined
}

export function createMockCordis({ withConnection = false, workspaces = [], sessions = [], dshHome } = {}) {
  const events = new Map()
  const tools = new Map()
  const shellEnvs = []
  const fetchRoutes = new Map()
  const rpcHandlers = new Map()
  const disposers = []

  const services = new Map()
  if (dshHome) services.set('profileContext', { home: dshHome })
  services.set('workspaceRegistry', { list: () => workspaces })
  services.set('sessionPersistence', { list: async () => sessions })
  if (withConnection) {
    services.set('connection', {
      fetch: {
        register(route) {
          fetchRoutes.set(route.path, route)
          const off = () => fetchRoutes.delete(route.path)
          disposers.push(off)
          return off
        },
      },
      rpc: {
        handle(channel, handler) {
          rpcHandlers.set(channel, handler)
        },
      },
    })
  }

  const ctx = {
    get: (name) => services.get(name),
    tools: {
      register(def) {
        tools.set(def.name, def)
        const off = () => tools.delete(def.name)
        disposers.push(off)
        return off
      },
    },
    shellEnv: {
      register(def) {
        shellEnvs.push(def)
        return () => {}
      },
    },
    on(event, listener) {
      if (!events.has(event)) events.set(event, [])
      events.get(event).push(listener)
      return () => {
        const list = events.get(event)
        if (!list) return
        const idx = list.indexOf(listener)
        if (idx >= 0) list.splice(idx, 1)
      }
    },
    inject(names, callback) {
      if (names.every((n) => services.has(n))) {
        callback({ ...ctx, connection: services.get('connection') })
      }
    },
    effect(fn) {
      const cleanup = fn()
      if (typeof cleanup === 'function') disposers.push(cleanup)
      return () => cleanup?.()
    },
  }

  async function emitPreExecute(exec, initial = { kind: 'allow' }) {
    const list = events.get('tools/pre-execute') || []
    let idx = 0
    const next = async () => (idx >= list.length ? initial : list[idx++](exec, next))
    return next()
  }

  async function emitPostExecute(exec, result, initial = { kind: 'accept' }) {
    const list = events.get('tools/post-execute') || []
    let idx = 0
    const next = async () => (idx >= list.length ? initial : list[idx++](exec, result, next))
    return next()
  }

  async function emitPreStep(payload, initial = { kind: 'continue', messages: payload.messages || [] }) {
    const list = events.get('agent/pre-step') || []
    let idx = 0
    const next = async () => (idx >= list.length ? initial : list[idx++].call(payload.agent, payload, next))
    return next()
  }

  async function callRpc(action, params = {}) {
    const route = fetchRoutes.get(RPC_PATH)
    assert.ok(route, `Expected fetch route ${RPC_PATH} to be registered`)
    const req = new Request(`http://localhost${RPC_PATH}`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        type: 'client-request',
        rpcId: 'test-rpc-1',
        method: RPC_ENDPOINT,
        payload: { action, params },
      }),
    })
    const res = await route.fetch(req)
    assert.equal(res.status, 200)
    const body = await res.json()
    assert.equal(body.type, 'server-response')
    assert.equal(body.rpcId, 'test-rpc-1')
    assert.equal(body.result.ok, true, `RPC ${action} failed: ${JSON.stringify(body.result)}`)
    return body.result.value
  }

  function dispose() {
    while (disposers.length > 0) {
      try { disposers.pop()() } catch {}
    }
    events.clear()
  }

  return { ctx, events, tools, shellEnvs, fetchRoutes, rpcHandlers, emitPreExecute, emitPostExecute, emitPreStep, callRpc, dispose }
}

export function makeLargeDiff() {
  const lines = [
    'diff --git a/src/example.rs b/src/example.rs',
    'index 1111111..2222222 100644',
    '--- a/src/example.rs',
    '+++ b/src/example.rs',
    '@@ -1,221 +1,221 @@',
  ]
  for (let i = 1; i <= 220; i += 1) {
    lines.push(` fn unchanged_helper_${i}(value: usize) -> usize { value + ${i} }`)
    if (i === 110) {
      lines.push('-let old_flag = false;')
      lines.push('+let new_flag = true;')
    }
  }
  return `${lines.join('\n')}\n`
}

export async function waitForReady(callRpc, timeoutMs = 15_000) {
  const start = Date.now()
  while (Date.now() - start < timeoutMs) {
    const diag = await callRpc('diagnostics')
    if (diag.binary.status === 'ready') return diag
    if (diag.binary.status === 'failed' || diag.binary.status === 'unsupported') {
      throw new Error(`Binary failed to prepare: ${diag.binary.error}`)
    }
    await new Promise((r) => setTimeout(r, 50))
  }
  throw new Error('Timed out waiting for bundled CLI')
}
