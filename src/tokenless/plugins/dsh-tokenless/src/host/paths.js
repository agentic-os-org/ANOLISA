/**
 * Path resolution, platform identity, and persistent workspace-directory registry
 * for the self-contained DSH Tokenless plugin.
 */
import { createHash, randomBytes } from 'node:crypto'
import {
  existsSync,
  lstatSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  realpathSync,
  renameSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs'
import { homedir } from 'node:os'
import { basename, dirname, isAbsolute, join, resolve } from 'node:path'

export const PLUGIN_ID = 'anolisa-tokenless'
export const PACKAGE_NAME = '@anolisa/dsh-tokenless'
export const SUPPORTED_TARGETS = Object.freeze({
  'darwin-arm64': { platform: 'darwin', arch: 'arm64', executable: 'tokenless', upstream: 'macos-aarch64', archive: 'tar.gz' },
  'darwin-x64': { platform: 'darwin', arch: 'x64', executable: 'tokenless', upstream: 'macos-x86_64', archive: 'tar.gz' },
  'linux-arm64': { platform: 'linux', arch: 'arm64', executable: 'tokenless', upstream: 'linux-aarch64', archive: 'tar.gz' },
  'linux-x64': { platform: 'linux', arch: 'x64', executable: 'tokenless', upstream: 'linux-x86_64', archive: 'tar.gz' },
  'win32-x64': { platform: 'win32', arch: 'x64', executable: 'tokenless.exe', upstream: 'windows-x86_64', archive: 'zip' },
})

const MAX_REGISTRY_ENTRIES = 256
const WORKSPACE_REGISTRY_VERSION = 1

/** Return the normalized target key for the given Node platform/arch pair. */
export function resolveTargetKey(platform = process.platform, arch = process.arch) {
  return `${platform}-${arch}`
}

/** Return the active DSH profile home directory without modifying host state. */
export function resolveDshHome(ctx, config = {}, env = process.env) {
  if (typeof config.dshHome === 'string' && config.dshHome.length > 0) {
    return resolve(config.dshHome)
  }
  const profileHome = ctx?.get?.('profileContext')?.home
  if (typeof profileHome === 'string' && profileHome.length > 0) {
    return resolve(profileHome)
  }
  if (typeof env.DSH_HOME === 'string' && env.DSH_HOME.length > 0) {
    return resolve(env.DSH_HOME)
  }
  return join(homedir(), '.dsh')
}

/** Return plugin-owned directories for cached binaries and state metadata. */
export function resolvePluginDirs(ctx, config = {}, env = process.env) {
  const dshHome = resolveDshHome(ctx, config, env)
  const cacheDir = typeof config.binaryCacheDir === 'string' && config.binaryCacheDir.length > 0
    ? resolve(config.binaryCacheDir)
    : join(dshHome, 'cache', PLUGIN_ID)
  const stateDir = typeof config.stateDir === 'string' && config.stateDir.length > 0
    ? resolve(config.stateDir)
    : join(dshHome, 'plugins', PLUGIN_ID)
  return {
    dshHome,
    cacheDir,
    binRoot: join(cacheDir, 'bin'),
    stateDir,
    registryDir: join(stateDir, 'workspaces'),
  }
}

/** Resolve explicit data-dir / DB overrides from config and environment. */
export function resolveExplicitOverrides(config = {}, env = process.env) {
  const dataDir = nonEmptyString(config.dataDir) ?? nonEmptyString(env.TOKENLESS_DATA_DIR)
  const statsDb = nonEmptyString(config.statsDb) ?? nonEmptyString(env.TOKENLESS_STATS_DB)
  const stashDb = nonEmptyString(config.stashDb) ?? nonEmptyString(env.TOKENLESS_STASH_DB)
  const tokenlessBin = nonEmptyString(config.tokenlessBin) ?? nonEmptyString(env.TOKENLESS_BIN)
  return {
    dataDir: dataDir ? resolve(dataDir) : undefined,
    statsDb: statsDb ? resolve(statsDb) : undefined,
    stashDb: stashDb ? resolve(stashDb) : undefined,
    tokenlessBin,
  }
}

/** Return the trimmed string when non-empty, otherwise undefined. */
export function nonEmptyString(value) {
  return typeof value === 'string' && value.trim().length > 0 ? value.trim() : undefined
}

/**
 * Canonicalize a filesystem path without throwing when the target does not exist.
 * Returns both the canonical path and an OS-level identity key when stat succeeds.
 */
export function fileIdentity(targetPath) {
  const resolved = resolve(targetPath)
  try {
    const real = realpathSync(resolved)
    const st = statSync(real)
    const normalized = process.platform === 'win32' ? real.toLowerCase() : real
    const key = process.platform === 'win32' || (st.dev === 0 && st.ino === 0)
      ? `path:${normalized}`
      : `ino:${st.dev}:${st.ino}`
    return { exists: true, path: resolved, realPath: real, key, stat: st }
  } catch {
    const normalized = process.platform === 'win32' ? resolved.toLowerCase() : resolved
    return { exists: false, path: resolved, realPath: resolved, key: `path:${normalized}`, stat: undefined }
  }
}

/** Atomically write UTF-8 text via a sibling temporary file and rename. */
export function writeFileAtomicSync(destPath, content, mode = 0o600) {
  const dir = dirname(destPath)
  mkdirSync(dir, { recursive: true, mode: 0o700 })
  const tmpPath = join(dir, `.${basename(destPath)}.tmp.${process.pid}.${randomBytes(6).toString('hex')}`)
  try {
    writeFileSync(tmpPath, content, { encoding: 'utf8', mode })
    replaceFileSync(tmpPath, destPath)
  } catch (error) {
    try { rmSync(tmpPath, { force: true }) } catch {}
    throw error
  }
}

/** Replace destPath with srcPath, handling Windows rename-over-existing rules. */
export function replaceFileSync(srcPath, destPath) {
  try {
    renameSync(srcPath, destPath)
  } catch (error) {
    if (process.platform === 'win32' && (error?.code === 'EEXIST' || error?.code === 'EPERM')) {
      rmSync(destPath, { force: true })
      renameSync(srcPath, destPath)
      return
    }
    throw error
  }
}

/** Read a Tokenless global config.json file (read-only), returning defaults when absent. */
export function readTokenlessCoreConfig(env = process.env) {
  const home = nonEmptyString(env.HOME) ?? nonEmptyString(env.USERPROFILE) ?? homedir()
  const configPath = join(home, '.tokenless', 'config.json')
  const defaults = {
    path: configPath,
    exists: false,
    parseError: undefined,
    statsEnabled: true,
    compressionEnabled: true,
    statsRetentionDays: 30,
    statsTextRetentionDays: 7,
  }
  if (!existsSync(configPath)) {
    return applyCoreConfigEnv(defaults, env)
  }
  try {
    const raw = JSON.parse(readFileSync(configPath, 'utf8'))
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
      return applyCoreConfigEnv({ ...defaults, exists: true, parseError: 'config.json is not a JSON object' }, env)
    }
    return applyCoreConfigEnv({
      ...defaults,
      exists: true,
      statsEnabled: typeof raw.stats_enabled === 'boolean' ? raw.stats_enabled : true,
      compressionEnabled: typeof raw.compression_enabled === 'boolean' ? raw.compression_enabled : true,
      statsRetentionDays: Number.isInteger(raw.stats_retention_days) ? raw.stats_retention_days : 30,
      statsTextRetentionDays: Number.isInteger(raw.stats_text_retention_days) ? raw.stats_text_retention_days : 7,
    }, env)
  } catch (error) {
    return applyCoreConfigEnv({
      ...defaults,
      exists: true,
      parseError: error instanceof Error ? error.message : String(error),
    }, env)
  }
}

function applyCoreConfigEnv(cfg, env) {
  const statsEnv = parseOptionalBool(env.TOKENLESS_STATS_ENABLED)
  const compEnv = parseOptionalBool(env.TOKENLESS_COMPRESSION_ENABLED)
  return {
    ...cfg,
    statsEnabled: statsEnv ?? cfg.statsEnabled,
    compressionEnabled: compEnv ?? cfg.compressionEnabled,
    statsEnabledSource: statsEnv !== undefined ? 'env' : (cfg.exists ? 'config' : 'default'),
    compressionEnabledSource: compEnv !== undefined ? 'env' : (cfg.exists ? 'config' : 'default'),
  }
}

function parseOptionalBool(value) {
  if (typeof value !== 'string') return undefined
  const normalized = value.trim().toLowerCase()
  if (normalized === '1' || normalized === 'true' || normalized === 'yes') return true
  if (normalized === '0' || normalized === 'false' || normalized === 'no') return false
  return undefined
}

/**
 * Resolve the current Git branch (or short detached HEAD SHA) for a directory
 * by reading .git metadata directly without spawning a subprocess.
 */
export function readGitBranch(startDir) {
  if (typeof startDir !== 'string' || !isAbsolute(startDir)) return undefined
  let current = resolve(startDir)
  for (let depth = 0; depth < 32; depth += 1) {
    const dotGit = join(current, '.git')
    try {
      const st = lstatSync(dotGit)
      let gitDir
      if (st.isDirectory()) {
        gitDir = dotGit
      } else if (st.isFile()) {
        const pointer = readFileSync(dotGit, 'utf8').trim()
        const match = /^gitdir:\s*(.+)$/i.exec(pointer)
        if (match) gitDir = resolve(current, match[1].trim())
      }
      if (gitDir) {
        const head = readFileSync(join(gitDir, 'HEAD'), 'utf8').trim()
        if (head.startsWith('ref: refs/heads/')) return head.slice('ref: refs/heads/'.length)
        if (head.startsWith('ref: ')) return head.slice('ref: '.length)
        if (/^[0-9a-f]{7,40}$/i.test(head)) return head.slice(0, 7)
        return undefined
      }
    } catch {
      // Walk up to parent directory.
    }
    const parent = dirname(current)
    if (parent === current) break
    current = parent
  }
  return undefined
}

/**
 * Persist seen DSH Tokenless data directories and session-to-cwd hints as one
 * atomically replaced JSON file per entry under `registryDir`, so concurrent
 * DSH profiles never overwrite each other's registrations or need lockfiles.
 */
export function createWorkspaceRegistry(registryDir) {
  /** @type {Map<string, { dataDir: string, cwd?: string, lastSeenAt: number }>} */
  const dataDirs = new Map()
  /** @type {Map<string, { sessionId: string, cwd?: string, dataDir?: string, lastSeenAt: number }>} */
  const sessions = new Map()
  /** @type {Set<string>} */
  const dirtyDirs = new Set()
  /** @type {Set<string>} */
  const dirtySessions = new Set()
  let flushTimer

  function entryFileName(prefix, key) {
    const digest = createHash('sha256').update(key).digest('hex').slice(0, 32)
    return `${prefix}-${digest}.json`
  }

  function parseEntryFile(filePath, expectedKind) {
    try {
      const parsed = JSON.parse(readFileSync(filePath, 'utf8'))
      if (!parsed || typeof parsed !== 'object' || parsed.version !== WORKSPACE_REGISTRY_VERSION) {
        return undefined
      }
      if (parsed.kind !== expectedKind) return undefined
      if (expectedKind === 'dataDir') {
        if (typeof parsed.dataDir !== 'string' || !isAbsolute(parsed.dataDir)) return undefined
        return {
          dataDir: resolve(parsed.dataDir),
          cwd: typeof parsed.cwd === 'string' && isAbsolute(parsed.cwd) ? resolve(parsed.cwd) : undefined,
          lastSeenAt: Number.isFinite(parsed.lastSeenAt) ? parsed.lastSeenAt : 0,
        }
      }
      if (typeof parsed.sessionId !== 'string' || parsed.sessionId.length === 0) return undefined
      return {
        sessionId: parsed.sessionId,
        cwd: typeof parsed.cwd === 'string' && isAbsolute(parsed.cwd) ? resolve(parsed.cwd) : undefined,
        dataDir: typeof parsed.dataDir === 'string' && isAbsolute(parsed.dataDir) ? resolve(parsed.dataDir) : undefined,
        lastSeenAt: Number.isFinite(parsed.lastSeenAt) ? parsed.lastSeenAt : 0,
      }
    } catch {
      return undefined
    }
  }

  function combineDataDir(prev, incoming, preferIncoming = false) {
    if (!prev) return incoming
    const takeIncoming = preferIncoming
      ? incoming.lastSeenAt >= prev.lastSeenAt
      : incoming.lastSeenAt > prev.lastSeenAt
    return takeIncoming
      ? { ...incoming, cwd: incoming.cwd ?? prev.cwd }
      : { ...prev, cwd: prev.cwd ?? incoming.cwd }
  }

  function combineSession(prev, incoming, preferIncoming = false) {
    if (!prev) return incoming
    const takeIncoming = preferIncoming
      ? incoming.lastSeenAt >= prev.lastSeenAt
      : incoming.lastSeenAt > prev.lastSeenAt
    return takeIncoming
      ? { ...incoming, cwd: incoming.cwd ?? prev.cwd, dataDir: incoming.dataDir ?? prev.dataDir }
      : { ...prev, cwd: prev.cwd ?? incoming.cwd, dataDir: prev.dataDir ?? incoming.dataDir }
  }

  function readAllFromDisk() {
    const diskDirs = new Map()
    const diskSessions = new Map()
    if (!existsSync(registryDir)) return { diskDirs, diskSessions }
    let names
    try {
      names = readdirSync(registryDir)
    } catch {
      return { diskDirs, diskSessions }
    }
    for (const name of names) {
      if (name.startsWith('.') || !name.endsWith('.json')) continue
      if (name.startsWith('d-')) {
        const entry = parseEntryFile(join(registryDir, name), 'dataDir')
        if (entry) {
          const key = normalizeDirKey(entry.dataDir)
          diskDirs.set(key, combineDataDir(diskDirs.get(key), entry))
        }
      } else if (name.startsWith('s-')) {
        const entry = parseEntryFile(join(registryDir, name), 'session')
        if (entry) {
          diskSessions.set(entry.sessionId, combineSession(diskSessions.get(entry.sessionId), entry))
        }
      }
    }
    return { diskDirs, diskSessions }
  }

  function pruneKind(names, expectedKind, limit, justWritten, cache, dirtySet, keyOf) {
    if (names.length <= limit) return
    const ranked = names.map((name) => {
      const fullPath = join(registryDir, name)
      const entry = parseEntryFile(fullPath, expectedKind)
      if (entry) return { name, lastSeenAt: entry.lastSeenAt, key: keyOf(entry) }
      try {
        return { name, lastSeenAt: statSync(fullPath).mtimeMs, key: undefined }
      } catch {
        return { name, lastSeenAt: 0, key: undefined }
      }
    })
    ranked.sort((a, b) => b.lastSeenAt - a.lastSeenAt)
    for (const item of ranked.slice(limit)) {
      if (justWritten.has(item.name)) continue
      try { rmSync(join(registryDir, item.name), { force: true }) } catch {}
      if (item.key !== undefined && !dirtySet.has(item.key)) cache.delete(item.key)
    }
  }

  function pruneRegistryDir(justWritten) {
    let names
    try {
      names = readdirSync(registryDir)
    } catch {
      return
    }
    const dirFiles = []
    const sessionFiles = []
    for (const name of names) {
      if (name.startsWith('.') || !name.endsWith('.json')) continue
      if (name.startsWith('d-')) dirFiles.push(name)
      else if (name.startsWith('s-')) sessionFiles.push(name)
    }
    pruneKind(dirFiles, 'dataDir', MAX_REGISTRY_ENTRIES, justWritten, dataDirs, dirtyDirs, (e) => normalizeDirKey(e.dataDir))
    pruneKind(sessionFiles, 'session', MAX_REGISTRY_ENTRIES * 4, justWritten, sessions, dirtySessions, (e) => e.sessionId)
  }

  function scheduleFlush() {
    if (flushTimer) return
    flushTimer = setTimeout(() => {
      flushTimer = undefined
      flush()
    }, 1000)
    flushTimer.unref?.()
  }

  function flush() {
    if (flushTimer) {
      clearTimeout(flushTimer)
      flushTimer = undefined
    }
    if (dirtyDirs.size === 0 && dirtySessions.size === 0) return
    const justWritten = new Set()
    let wroteAny = false
    for (const key of [...dirtyDirs]) {
      const entry = dataDirs.get(key)
      if (!entry) {
        dirtyDirs.delete(key)
        continue
      }
      const fileName = entryFileName('d', key)
      const destPath = join(registryDir, fileName)
      const merged = combineDataDir(parseEntryFile(destPath, 'dataDir'), entry, true)
      try {
        writeFileAtomicSync(destPath, JSON.stringify({
          version: WORKSPACE_REGISTRY_VERSION,
          kind: 'dataDir',
          ...merged,
        }) + '\n')
        dataDirs.set(key, merged)
        dirtyDirs.delete(key)
        justWritten.add(fileName)
        wroteAny = true
      } catch {
        // Persistence failure never affects active tool calls.
      }
    }
    for (const sessionId of [...dirtySessions]) {
      const entry = sessions.get(sessionId)
      if (!entry) {
        dirtySessions.delete(sessionId)
        continue
      }
      const fileName = entryFileName('s', sessionId)
      const destPath = join(registryDir, fileName)
      const merged = combineSession(parseEntryFile(destPath, 'session'), entry, true)
      try {
        writeFileAtomicSync(destPath, JSON.stringify({
          version: WORKSPACE_REGISTRY_VERSION,
          kind: 'session',
          ...merged,
        }) + '\n')
        sessions.set(sessionId, merged)
        dirtySessions.delete(sessionId)
        justWritten.add(fileName)
        wroteAny = true
      } catch {
        // Persistence failure never affects active tool calls.
      }
    }
    if (wroteAny) pruneRegistryDir(justWritten)
  }

  function record({ dataDir, sessionId, cwd }) {
    const now = Date.now()
    let changed = false
    if (typeof dataDir === 'string' && isAbsolute(dataDir)) {
      const resolvedDir = resolve(dataDir)
      const resolvedCwd = typeof cwd === 'string' && isAbsolute(cwd) ? resolve(cwd) : undefined
      const key = normalizeDirKey(resolvedDir)
      let prev = dataDirs.get(key)
      if (!prev) {
        prev = parseEntryFile(join(registryDir, entryFileName('d', key)), 'dataDir')
        if (prev) dataDirs.set(key, prev)
      }
      const nextCwd = resolvedCwd ?? prev?.cwd
      if (!prev || prev.cwd !== nextCwd || now - prev.lastSeenAt > 60_000) {
        dataDirs.set(key, { dataDir: resolvedDir, cwd: nextCwd, lastSeenAt: now })
        dirtyDirs.add(key)
        changed = true
      }
    }
    if (typeof sessionId === 'string' && sessionId.length > 0) {
      const resolvedCwd = typeof cwd === 'string' && isAbsolute(cwd) ? resolve(cwd) : undefined
      const resolvedDir = typeof dataDir === 'string' && isAbsolute(dataDir) ? resolve(dataDir) : undefined
      let prev = sessions.get(sessionId)
      if (!prev) {
        prev = parseEntryFile(join(registryDir, entryFileName('s', sessionId)), 'session')
        if (prev) sessions.set(sessionId, prev)
      }
      const nextCwd = resolvedCwd ?? prev?.cwd
      const nextDir = resolvedDir ?? prev?.dataDir
      if (!prev || prev.cwd !== nextCwd || prev.dataDir !== nextDir || now - prev.lastSeenAt > 60_000) {
        sessions.set(sessionId, { sessionId, cwd: nextCwd, dataDir: nextDir, lastSeenAt: now })
        dirtySessions.add(sessionId)
        changed = true
      }
    }
    if (changed) scheduleFlush()
  }

  function listDataDirs() {
    const { diskDirs } = readAllFromDisk()
    for (const key of dirtyDirs) {
      const entry = dataDirs.get(key)
      if (entry) diskDirs.set(key, combineDataDir(diskDirs.get(key), entry, true))
    }
    return [...diskDirs.values()]
  }

  function listSessions() {
    const { diskSessions } = readAllFromDisk()
    for (const sessionId of dirtySessions) {
      const entry = sessions.get(sessionId)
      if (entry) diskSessions.set(sessionId, combineSession(diskSessions.get(sessionId), entry, true))
    }
    return diskSessions
  }

  function dispose() {
    flush()
  }

  return { record, listDataDirs, listSessions, flush, dispose }
}

function normalizeDirKey(dirPath) {
  const resolved = resolve(dirPath)
  return process.platform === 'win32' ? resolved.toLowerCase() : resolved
}

/** Return the directory size in bytes, returning 0 if missing. */
export function safeFileSize(filePath) {
  try {
    return statSync(filePath).size
  } catch {
    return 0
  }
}

/** Return the total byte size of a SQLite file plus its -wal and -shm companions. */
export function sqliteFileBytes(dbPath) {
  return safeFileSize(dbPath) + safeFileSize(`${dbPath}-wal`) + safeFileSize(`${dbPath}-shm`)
}
