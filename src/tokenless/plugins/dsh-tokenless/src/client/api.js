/** Client-side RPC wrapper using DSH's owner-only connection RPC transport. */

export function createTokenlessApi(connection) {
  async function call(action, params = {}, signal) {
    if (!connection?.rpc || typeof connection.rpc.call !== 'function') {
      throw new Error('DSH connection RPC service is unavailable')
    }
    let result
    try {
      result = await connection.rpc.call('/api', 'tokenless/rpc', { action, params }, signal)
    } catch (error) {
      // Fallback for older hosts that mounted the dedicated /tokenless channel.
      if (error instanceof Error && /HTTP 404/.test(error.message)) {
        result = await connection.rpc.call('/tokenless', 'rpc', { action, params }, signal)
      } else {
        throw error
      }
    }
    if (!result || typeof result !== 'object') {
      throw new Error('Malformed RPC response from Tokenless host plugin')
    }
    if (result.ok === true) return result.value
    const message = result.error?.message || `RPC error (${action})`
    const err = new Error(message)
    err.code = result.error?.code
    throw err
  }

  return {
    dashboard: (params, signal) => call('dashboard', params, signal),
    sessionDetails: (params, signal) => call('sessionDetails', params, signal),
    recordDiff: (params, signal) => call('recordDiff', params, signal),
    diagnostics: (signal) => call('diagnostics', {}, signal),
    retryInit: (signal) => call('retryInit', {}, signal),
    storagePreview: (action, signal) => call('storagePreview', { action }, signal),
    storageClean: (action, scope = {}, signal) => call('storageClean', { ...scope, action, confirm: true }, signal),
  }
}
