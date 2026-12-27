/**
 * Owner-only RPC transport binding between the DSH Web UI panel and the host
 * Tokenless plugin.
 *
 * Registers an exact Fetch route `/api/tokenless/rpc` via
 * `ctx.connection.fetch.register`, matching DSH's `createWebConnectionRpc`
 * envelope so requests work across Web, Desktop, subpath mounts, and
 * WebWorkers while DSH enforces `peer.principal.kind === 'owner'` with HTTP 403
 * before invoking the route callback (`ConnectionFetchRoute.fetch` only receives
 * `request`, with no `peer` argument, in `@deepseek-ai/dsh-client-connection`).
 * These endpoints are never registered as model-callable tools.
 */

export const RPC_CHANNEL = '/api'
export const RPC_ENDPOINT = 'tokenless/rpc'
export const RPC_PATH = `${RPC_CHANNEL}/${RPC_ENDPOINT}`

function isPlainObject(value) {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function jsonResponse(rpcId, result, status = 200) {
  return new Response(JSON.stringify({
    type: 'server-response',
    rpcId,
    result,
  }), {
    status,
    headers: { 'content-type': 'application/json; charset=utf-8' },
  })
}

function errorResponse(rpcId, code, message, details = {}, status = 200) {
  return jsonResponse(rpcId, {
    ok: false,
    error: { code, message, details },
  }, status)
}

/** Handle one parsed Fetch Request against the supplied action handlers map. */
export async function handleRpcFetchRequest(request, handlers) {
  let body
  try {
    body = await request.json()
  } catch {
    return errorResponse('invalid', 'tokenless/bad-request', 'Request body must be valid JSON')
  }
  const rpcId = typeof body?.rpcId === 'string' && body.rpcId.length > 0 ? body.rpcId : 'invalid'
  if (!isPlainObject(body) || body.type !== 'client-request' || typeof body.rpcId !== 'string') {
    return errorResponse(rpcId, 'tokenless/bad-request', 'Invalid client-request envelope')
  }
  if (body.method !== RPC_ENDPOINT) {
    return errorResponse(rpcId, 'tokenless/bad-request', `Unexpected RPC method: ${String(body.method)}`)
  }
  const payload = body.payload
  if (!isPlainObject(payload) || typeof payload.action !== 'string') {
    return errorResponse(rpcId, 'tokenless/bad-request', 'RPC payload must include a string action')
  }
  const handler = Object.prototype.hasOwnProperty.call(handlers, payload.action)
    ? handlers[payload.action]
    : undefined
  if (typeof handler !== 'function') {
    return errorResponse(rpcId, 'tokenless/unknown-action', `Unknown action: ${payload.action}`)
  }
  const params = payload.params === undefined ? {} : payload.params
  if (!isPlainObject(params)) {
    return errorResponse(rpcId, 'tokenless/bad-request', 'RPC params must be a JSON object')
  }
  try {
    const value = await handler(params, request.signal)
    return jsonResponse(rpcId, { ok: true, value })
  } catch (error) {
    const code = typeof error?.code === 'string' && error.code.startsWith('tokenless/')
      ? error.code
      : 'tokenless/internal-error'
    const message = error instanceof Error ? error.message : String(error)
    return errorResponse(rpcId, code, message, {})
  }
}

/** Attach the owner-only RPC endpoint when the optional `connection` service is active. */
export function registerRpcRoute(ctx, handlers) {
  const status = { registered: false, transport: 'none', path: RPC_PATH, error: undefined }

  function mount(connectionCtx) {
    const connection = connectionCtx?.connection ?? connectionCtx?.get?.('connection')
    if (typeof connection?.fetch?.register === 'function') {
      try {
        connection.fetch.register({
          path: RPC_PATH,
          methods: ['POST'],
          requestBody: 'buffered',
          fetch: (request) => handleRpcFetchRequest(request, handlers),
        })
        status.registered = true
        status.transport = 'connection.fetch'
        status.error = undefined
        connectionCtx.effect?.(() => () => {
          status.registered = false
          status.transport = 'none'
        })
        return
      } catch (error) {
        status.error = error instanceof Error ? error.message : String(error)
      }
    }
    if (typeof connection?.rpc?.handle === 'function') {
      try {
        connection.rpc.handle('/tokenless', async (endpoint, payload, signal, peer) => {
          if (peer && peer.principal?.kind !== 'owner') {
            return { ok: false, error: { code: 'tokenless/forbidden', message: 'Owner principal required', details: {} } }
          }
          if (endpoint !== 'rpc' || !isPlainObject(payload) || typeof payload.action !== 'string') {
            return { ok: false, error: { code: 'tokenless/bad-request', message: 'Invalid RPC payload', details: {} } }
          }
          const handler = Object.prototype.hasOwnProperty.call(handlers, payload.action)
            ? handlers[payload.action]
            : undefined
          if (typeof handler !== 'function') {
            return { ok: false, error: { code: 'tokenless/unknown-action', message: `Unknown action: ${payload.action}`, details: {} } }
          }
          const params = payload.params === undefined ? {} : payload.params
          if (!isPlainObject(params)) {
            return { ok: false, error: { code: 'tokenless/bad-request', message: 'RPC params must be a JSON object', details: {} } }
          }
          try {
            return { ok: true, value: await handler(params, signal) }
          } catch (error) {
            return {
              ok: false,
              error: {
                code: typeof error?.code === 'string' && error.code.startsWith('tokenless/')
                  ? error.code
                  : 'tokenless/internal-error',
                message: error instanceof Error ? error.message : String(error),
                details: {},
              },
            }
          }
        })
        status.registered = true
        status.transport = 'connection.rpc'
        status.path = '/tokenless/rpc'
        status.error = undefined
        connectionCtx.effect?.(() => () => {
          status.registered = false
          status.transport = 'none'
        })
      } catch (error) {
        status.error = error instanceof Error ? error.message : String(error)
      }
    }
  }

  if (typeof ctx?.inject === 'function') {
    ctx.inject(['connection'], mount)
  } else if (ctx?.connection) {
    mount(ctx)
  }

  return {
    getStatus: () => ({ ...status }),
  }
}
