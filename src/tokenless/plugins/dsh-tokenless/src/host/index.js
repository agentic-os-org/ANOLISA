/**
 * Main Cordis host entry for the self-contained DSH Tokenless plugin.
 *
 * Reuses the upstream DSH adapter for tool-lifecycle compression and opt-in
 * RTK suggestions, pairs it with a bundled CLI manager, registers the static
 * `tokenless_retrieve` host tool for sandbox-safe original output recovery, and
 * mounts the owner-only statistics/diagnostics RPC route whenever the optional
 * `connection` service is present.
 */
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { createBinaryManager, DEFAULT_PACKAGE_ROOT } from './binary-manager.js'
import {
  createWorkspaceRegistry,
  nonEmptyString,
  PLUGIN_ID,
  resolveExplicitOverrides,
  resolvePluginDirs,
} from './paths.js'
import { createRecoveryController } from './recovery.js'
import { registerRpcRoute } from './rpc.js'
import { createStatsStore } from './stats-store.js'
import { apply as applyUpstreamAdapter, parseRtkEnabled } from './upstream-adapter.js'

const DSH_TOKENLESS_BIN = 'DSH_TOKENLESS_BIN'
const DSH_TOKENLESS_STATS_DB = 'DSH_TOKENLESS_STATS_DB'
const DSH_TOKENLESS_STASH_DB = 'DSH_TOKENLESS_STASH_DB'

function readPluginVersion(packageRoot) {
  try {
    const pkg = JSON.parse(readFileSync(join(packageRoot, 'package.json'), 'utf8'))
    return typeof pkg?.version === 'string' ? pkg.version : '0.0.0'
  } catch {
    return '0.0.0'
  }
}

/** Register the self-contained Tokenless plugin inside a DSH Cordis context. */
export function apply(ctx, config = {}) {
  const packageRoot = nonEmptyString(config.packageRoot) ?? DEFAULT_PACKAGE_ROOT
  const pluginVersion = readPluginVersion(packageRoot)
  const dirs = resolvePluginDirs(ctx, config)
  const overrides = resolveExplicitOverrides(config)
  const workspaceRegistry = createWorkspaceRegistry(dirs.registryDir)
  const binaryManager = createBinaryManager({
    packageRoot,
    binRoot: dirs.binRoot,
    overrideBin: overrides.tokenlessBin,
  })

  const runtimeMetrics = {
    hooksRegistered: false,
    rtkEnabled: parseRtkEnabled(config),
    lastOperationAt: undefined,
    lastCompressionAt: undefined,
    lastError: undefined,
    skippedNotReady: 0,
  }

  function resolveDataDir(_exec, effectiveConfig) {
    return resolveExplicitOverrides(effectiveConfig).dataDir
  }

  function resolveEnv(_exec, effectiveConfig, baseEnv) {
    const current = resolveExplicitOverrides(effectiveConfig)
    const env = { ...baseEnv }
    if (current.statsDb) env.TOKENLESS_STATS_DB = current.statsDb
    if (current.stashDb) env.TOKENLESS_STASH_DB = current.stashDb
    return env
  }

  function recordObserved({ dataDir, sessionId, cwd }) {
    try {
      workspaceRegistry.record({ dataDir, sessionId, cwd })
    } catch {
      // Never propagate persistence errors into tool lifecycle hooks.
    }
  }

  function recordError(operation, error) {
    runtimeMetrics.lastError = {
      at: Date.now(),
      operation,
      message: error instanceof Error ? error.message : String(error),
    }
  }

  const recovery = createRecoveryController({
    ctx,
    config,
    binaryManager,
    resolveDataDir,
    resolveEnv,
    onObserved: recordObserved,
    onError: recordError,
  })
  recovery.install()

  applyUpstreamAdapter(ctx, config, {
    resolveBinary() {
      // Never fall back to PATH; return undefined while preparing/failed so
      // tool calls pass through unchanged without blocking DSH.
      return binaryManager.getBinaryPath()
    },
    resolveDataDir,
    resolveEnv,
    resolveRecovery(effectiveConfig) {
      return recovery.resolveRecovery(effectiveConfig)
    },
    isRetrieveCall(exec) {
      return recovery.isRetrieveCall(exec)
    },
    shellEnvVariables: {
      [DSH_TOKENLESS_BIN]: {
        description: 'Bundled Tokenless CLI executable managed by the DSH Tokenless plugin.',
      },
    },
    shellEnvExtra(_exec, effectiveConfig) {
      const extra = {}
      const binary = binaryManager.getBinaryPath()
      if (binary) extra[DSH_TOKENLESS_BIN] = binary
      const current = resolveExplicitOverrides(effectiveConfig)
      if (current.statsDb) extra[DSH_TOKENLESS_STATS_DB] = current.statsDb
      if (current.stashDb) extra[DSH_TOKENLESS_STASH_DB] = current.stashDb
      return extra
    },
    onOperation(event) {
      try {
        if (event.skipped === 'binary_unavailable') {
          runtimeMetrics.skippedNotReady += 1
          return
        }
        runtimeMetrics.lastOperationAt = Date.now()
        if (event.dataDir) {
          recordObserved({
            dataDir: event.dataDir,
            sessionId: event.exec?.agent?.id ?? event.exec?.agent?.session?.id,
            cwd: event.exec?.agent?.session?.header?.cwd,
          })
        }
        if (event.error) {
          recordError(event.operation, event.error)
          return
        }
        if (event.operation === 'post_tool' && event.response) {
          if (event.response.disposition === 'applied') {
            runtimeMetrics.lastCompressionAt = Date.now()
            runtimeMetrics.lastError = undefined
          }
          if (Array.isArray(event.response.stash_keys) && event.response.stash_keys.length > 0) {
            const sessionId = event.exec?.agent?.id ?? event.exec?.agent?.session?.id
            recovery.addMarkers(sessionId, event.response.stash_keys)
          }
        }
      } catch {
        // Keep the upstream adapter call path immune to telemetry errors.
      }
    },
  })
  runtimeMetrics.hooksRegistered = true

  let statsStore
  function getStatsStore() {
    if (!statsStore) {
      statsStore = createStatsStore({
        ctx,
        config,
        pluginVersion,
        workspaceRegistry,
        binaryManager,
        recovery,
        rpc,
        runtimeMetrics,
        dirs,
      })
    }
    return statsStore
  }

  const rpc = registerRpcRoute(ctx, {
    dashboard: (params) => getStatsStore().queryDashboard(params),
    sessionDetails: (params) => getStatsStore().querySessionDetails(params),
    recordDiff: (params) => getStatsStore().queryRecordDiff(params),
    diagnostics: () => getStatsStore().queryDiagnostics(),
    retryInit: () => binaryManager.retry(),
    storagePreview: (params) => getStatsStore().previewStorageCleanup(params),
    storageClean: (params) => getStatsStore().executeStorageCleanup(params),
  })

  // Start binary extraction/verification asynchronously during plugin activation.
  // Never block `apply()` and never run preparation inside tool calls.
  if (config.autoPrepare !== false) {
    binaryManager.prepare().catch((error) => {
      recordError('prepare_binary', error)
    })
  }

  if (typeof ctx?.effect === 'function') {
    ctx.effect(() => () => {
      binaryManager.dispose()
      recovery.dispose()
      workspaceRegistry.dispose()
    }, `${PLUGIN_ID}: runtime resources`)
  }
}

export const name = PLUGIN_ID
export const inject = ['tools', 'shellEnv']
