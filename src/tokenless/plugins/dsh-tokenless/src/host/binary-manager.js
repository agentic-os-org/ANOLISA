/**
 * Bundled Tokenless CLI lifecycle manager.
 *
 * Extracts the platform-matching gzip-compressed binary once during plugin
 * initialization using atomic writes, verifies SHA-256 digests and reported CLI
 * version, reuses validated cached binaries across restarts, and keeps newer
 * upgrades isolated in versioned subdirectories. Tool calls only read the
 * synchronous in-memory ready path and never block on extraction or hashing.
 */
import { execFile } from 'node:child_process'
import { createHash, randomBytes } from 'node:crypto'
import { createReadStream, createWriteStream, existsSync } from 'node:fs'
import { access, chmod, mkdir, readFile, rm, stat } from 'node:fs/promises'
import { constants } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { pipeline } from 'node:stream/promises'
import { Transform } from 'node:stream'
import { fileURLToPath } from 'node:url'
import { createGunzip } from 'node:zlib'
import { replaceFileSync, resolveTargetKey, SUPPORTED_TARGETS, writeFileAtomicSync } from './paths.js'

const VERSION_PROBE_TIMEOUT_MS = 5000
const SHA256_RE = /^[0-9a-f]{64}$/i
const MODULE_DIR = dirname(fileURLToPath(import.meta.url))
export const DEFAULT_PACKAGE_ROOT = resolve(MODULE_DIR, '..', '..')

function isSha256Hex(value) {
  return typeof value === 'string' && SHA256_RE.test(value)
}

function hasRequiredIntegrityFields(entry) {
  return Boolean(
    entry
    && isSha256Hex(entry.compressedSha256)
    && isSha256Hex(entry.binarySha256)
    && Number.isSafeInteger(entry.binarySize)
    && entry.binarySize > 0,
  )
}

/** Read and parse a SHA-256 digest of a file as lowercase hex. */
export async function sha256File(filePath) {
  const hash = createHash('sha256')
  await pipeline(createReadStream(filePath), hash)
  return hash.digest('hex')
}

/** Extract the first semantic version string (e.g. 0.9.9) from CLI output. */
export function parseVersionOutput(output) {
  if (typeof output !== 'string') return undefined
  const match = /\b(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)\b/.exec(output)
  return match ? match[1] : undefined
}

/** Run `<binary> ...args` with bounded output and timeout, returning stdout+stderr. */
export function probeCommand(binaryPath, args, timeoutMs = VERSION_PROBE_TIMEOUT_MS) {
  return new Promise((resolvePromise, reject) => {
    execFile(binaryPath, args, {
      encoding: 'utf8',
      timeout: timeoutMs,
      maxBuffer: 256 * 1024,
      windowsHide: true,
    }, (error, stdout, stderr) => {
      if (error) {
        const detail = (stderr || stdout || '').trim()
        reject(new Error(detail ? `${error.message}: ${detail}` : error.message))
        return
      }
      resolvePromise({ stdout: stdout.trim(), stderr: stderr.trim() })
    })
  })
}

/** Probe Tokenless CLI and embedded RTK versions without mutating user state. */
async function probeCliVersions(binaryPath, timeoutMs) {
  const cli = await probeCommand(binaryPath, ['--version'], timeoutMs)
  const cliVersionRaw = cli.stdout || cli.stderr
  const cliVersion = parseVersionOutput(cliVersionRaw)
  let rtkVersion
  let rtkVersionRaw
  try {
    const rtk = await probeCommand(binaryPath, ['rtk', '--version'], timeoutMs)
    rtkVersionRaw = rtk.stdout || rtk.stderr
    rtkVersion = parseVersionOutput(rtkVersionRaw)
  } catch {
    // Embedded RTK version probe is informational when CLI itself succeeds.
  }
  return { cliVersion, cliVersionRaw, rtkVersion, rtkVersionRaw }
}

/** Decompress a .gz payload to a non-executable sibling temp file while hashing bytes. */
async function extractGzipWithHashes(archivePath, destPath) {
  const dir = dirname(destPath)
  await mkdir(dir, { recursive: true, mode: 0o700 })
  const tmpPath = join(dir, `.tokenless.tmp.${process.pid}.${randomBytes(6).toString('hex')}`)
  const compressedHash = createHash('sha256')
  const rawHash = createHash('sha256')
  let compressedBytes = 0
  let rawBytes = 0

  const tapCompressed = new Transform({
    transform(chunk, _encoding, callback) {
      compressedHash.update(chunk)
      compressedBytes += chunk.length
      callback(null, chunk)
    },
  })
  const tapRaw = new Transform({
    transform(chunk, _encoding, callback) {
      rawHash.update(chunk)
      rawBytes += chunk.length
      callback(null, chunk)
    },
  })

  try {
    await pipeline(
      createReadStream(archivePath),
      tapCompressed,
      createGunzip(),
      tapRaw,
      createWriteStream(tmpPath, { mode: 0o644 }),
    )
    return {
      tmpPath,
      compressedSha256: compressedHash.digest('hex'),
      binarySha256: rawHash.digest('hex'),
      compressedBytes,
      rawBytes,
    }
  } catch (error) {
    await rm(tmpPath, { force: true }).catch(() => {})
    throw error
  }
}

/** Create a binary manager bound to one plugin root, cache root, and platform. */
export function createBinaryManager({
  packageRoot = DEFAULT_PACKAGE_ROOT,
  binRoot,
  platform = process.platform,
  arch = process.arch,
  overrideBin,
  probeTimeoutMs = VERSION_PROBE_TIMEOUT_MS,
} = {}) {
  const target = resolveTargetKey(platform, arch)
  const manifestPath = join(packageRoot, 'assets', 'manifest.json')
  const state = {
    status: 'idle', // 'idle' | 'preparing' | 'ready' | 'failed' | 'unsupported'
    source: overrideBin ? 'override' : 'bundled',
    platform,
    arch,
    target,
    supported: Object.prototype.hasOwnProperty.call(SUPPORTED_TARGETS, target),
    manifestVersion: undefined,
    binaryPath: undefined,
    cliVersion: undefined,
    cliVersionRaw: undefined,
    rtkVersion: undefined,
    rtkVersionRaw: undefined,
    reused: false,
    error: undefined,
    startedAt: undefined,
    readyAt: undefined,
    attempts: 0,
    manifestPath,
  }

  let activePromise = null
  let disposed = false

  async function loadManifestAsync() {
    let text
    try {
      text = await readFile(manifestPath, 'utf8')
    } catch (error) {
      throw new Error(`Bundled asset manifest not found at ${manifestPath}: ${error.message}`)
    }
    const raw = JSON.parse(text)
    if (!raw || typeof raw !== 'object' || typeof raw.version !== 'string' || !raw.targets || typeof raw.targets !== 'object') {
      throw new Error(`Invalid bundled asset manifest at ${manifestPath}`)
    }
    return raw
  }

  async function prepareOverride(binPath) {
    const resolved = resolve(binPath)
    if (platform !== 'win32') {
      await access(resolved, constants.X_OK)
    } else {
      await access(resolved, constants.F_OK)
    }
    const probed = await probeCliVersions(resolved, probeTimeoutMs)
    if (!probed.cliVersion) {
      throw new Error(`Configured tokenlessBin did not report a semantic version: ${probed.cliVersionRaw || '(empty)'}`)
    }
    state.status = 'ready'
    state.source = 'override'
    state.binaryPath = resolved
    state.cliVersion = probed.cliVersion
    state.cliVersionRaw = probed.cliVersionRaw
    state.rtkVersion = probed.rtkVersion
    state.rtkVersionRaw = probed.rtkVersionRaw
    state.reused = true
    state.error = undefined
    state.readyAt = Date.now()
    return getStatus()
  }

  async function tryReuseCached(destPath, stampPath, manifest, entry) {
    if (!hasRequiredIntegrityFields(entry)) return false
    const expectedSha = entry.binarySha256.toLowerCase()
    try {
      const [binStat, stampText] = await Promise.all([
        stat(destPath),
        readFile(stampPath, 'utf8'),
      ])
      if (!binStat.isFile()) return false
      if (binStat.size !== entry.binarySize) return false
      if (platform !== 'win32') {
        await access(destPath, constants.X_OK)
      }
      const stamp = JSON.parse(stampText)
      if (!stamp || stamp.version !== manifest.version || stamp.target !== target
        || stamp.binarySha256 !== expectedSha || stamp.cliVersion !== manifest.version) {
        return false
      }
      const actualSha = await sha256File(destPath)
      if (actualSha !== expectedSha) return false
      state.status = 'ready'
      state.binaryPath = destPath
      state.cliVersion = stamp.cliVersion
      state.cliVersionRaw = stamp.cliVersionRaw
      state.rtkVersion = stamp.rtkVersion ?? manifest.rtkVersion
      state.rtkVersionRaw = stamp.rtkVersionRaw
      state.reused = true
      state.error = undefined
      state.readyAt = Date.now()
      return true
    } catch {
      return false
    }
  }

  async function runPrepare() {
    state.status = 'preparing'
    state.error = undefined
    state.reused = false
    state.startedAt = Date.now()
    state.attempts += 1

    try {
      if (overrideBin) {
        return await prepareOverride(overrideBin)
      }
      const manifest = await loadManifestAsync()
      state.manifestVersion = manifest.version
      const entry = manifest.targets[target]
      if (!entry) {
        state.status = 'unsupported'
        state.error = `Platform ${target} is not included in bundled Tokenless ${manifest.version}`
        return getStatus()
      }
      if (!hasRequiredIntegrityFields(entry)) {
        throw new Error(`Manifest target ${target} is missing required integrity metadata (compressedSha256, binarySha256, binarySize)`)
      }
      if (!binRoot) {
        throw new Error('Binary cache root directory was not configured')
      }
      const executableName = entry.executable || (platform === 'win32' ? 'tokenless.exe' : 'tokenless')
      const versionDirName = `${manifest.version}-${target}`
      const targetDir = join(binRoot, versionDirName)
      const destPath = join(targetDir, executableName)
      const stampPath = join(targetDir, 'ready.json')

      if (await tryReuseCached(destPath, stampPath, manifest, entry)) {
        return getStatus()
      }

      const archivePath = resolve(packageRoot, entry.file)
      const assetsRoot = resolve(packageRoot, 'assets')
      if (!archivePath.startsWith(`${assetsRoot}${process.platform === 'win32' ? '\\' : '/'}`)) {
        throw new Error(`Manifest asset path escapes assets directory: ${entry.file}`)
      }
      if (!existsSync(archivePath)) {
        throw new Error(`Bundled binary archive missing: ${entry.file}`)
      }

      const expectedCompressedSha = entry.compressedSha256.toLowerCase()
      const expectedBinarySha = entry.binarySha256.toLowerCase()
      const extracted = await extractGzipWithHashes(archivePath, destPath)
      try {
        if (extracted.compressedSha256 !== expectedCompressedSha) {
          throw new Error(
            `Compressed archive SHA-256 mismatch for ${target}: expected ${expectedCompressedSha}, got ${extracted.compressedSha256}`,
          )
        }
        if (extracted.binarySha256 !== expectedBinarySha) {
          throw new Error(
            `Extracted binary SHA-256 mismatch for ${target}: expected ${expectedBinarySha}, got ${extracted.binarySha256}`,
          )
        }
        if (extracted.rawBytes !== entry.binarySize) {
          throw new Error(
            `Extracted binary size mismatch for ${target}: expected ${entry.binarySize}, got ${extracted.rawBytes}`,
          )
        }
        if (process.platform !== 'win32') {
          await chmod(extracted.tmpPath, 0o755)
        }
        const probed = await probeCliVersions(extracted.tmpPath, probeTimeoutMs)
        if (probed.cliVersion !== manifest.version) {
          throw new Error(
            `Extracted CLI version mismatch: expected ${manifest.version}, got ${probed.cliVersion ?? probed.cliVersionRaw ?? '(empty)'}`,
          )
        }
        replaceFileSync(extracted.tmpPath, destPath)
        writeFileAtomicSync(stampPath, JSON.stringify({
          version: manifest.version,
          target,
          binarySha256: extracted.binarySha256,
          binarySize: extracted.rawBytes,
          cliVersion: probed.cliVersion,
          cliVersionRaw: probed.cliVersionRaw,
          rtkVersion: probed.rtkVersion ?? entry.rtkVersion ?? manifest.rtkVersion,
          rtkVersionRaw: probed.rtkVersionRaw,
          preparedAt: Date.now(),
        }, null, 2) + '\n', 0o600)

        if (!disposed) {
          state.status = 'ready'
          state.binaryPath = destPath
          state.cliVersion = probed.cliVersion
          state.cliVersionRaw = probed.cliVersionRaw
          state.rtkVersion = probed.rtkVersion ?? entry.rtkVersion ?? manifest.rtkVersion
          state.rtkVersionRaw = probed.rtkVersionRaw
          state.reused = false
          state.error = undefined
          state.readyAt = Date.now()
        }
      } catch (error) {
        await rm(extracted.tmpPath, { force: true }).catch(() => {})
        throw error
      }

      // Retain sibling <version>-<target> directories under binRoot so upgrading
      // one profile never deletes a CLI still used by another running profile
      // sharing DSH_HOME.
      return getStatus()
    } catch (error) {
      if (!disposed) {
        state.status = 'failed'
        state.binaryPath = undefined
        state.error = error instanceof Error ? error.message : String(error)
      }
      return getStatus()
    } finally {
      activePromise = null
    }
  }

  function prepare() {
    if (state.status === 'ready' && state.binaryPath) return Promise.resolve(getStatus())
    if (activePromise) return activePromise
    activePromise = runPrepare()
    return activePromise
  }

  function retry() {
    if (activePromise) return activePromise
    state.status = 'idle'
    state.binaryPath = undefined
    state.error = undefined
    return prepare()
  }

  /** Perform a read-only integrity and version check for diagnostics. */
  async function verifyLive() {
    const snapshot = getStatus()
    if (snapshot.status !== 'ready' || !snapshot.binaryPath) {
      return { ...snapshot, verified: false }
    }
    try {
      if (platform !== 'win32') {
        await access(snapshot.binaryPath, constants.X_OK)
      } else {
        await access(snapshot.binaryPath, constants.F_OK)
      }
      if (snapshot.source === 'bundled') {
        const manifest = await loadManifestAsync()
        const entry = manifest.targets[target]
        if (!hasRequiredIntegrityFields(entry)) {
          return { ...snapshot, verified: false, verifyError: 'Manifest target is missing required integrity metadata' }
        }
        const binStat = await stat(snapshot.binaryPath)
        if (!binStat.isFile() || binStat.size !== entry.binarySize) {
          return { ...snapshot, verified: false, verifyError: 'Cached binary size no longer matches manifest' }
        }
        const actualSha = await sha256File(snapshot.binaryPath)
        if (actualSha !== entry.binarySha256.toLowerCase()) {
          return { ...snapshot, verified: false, verifyError: 'Cached binary SHA-256 no longer matches manifest' }
        }
      }
      const probed = await probeCliVersions(snapshot.binaryPath, probeTimeoutMs)
      return {
        ...snapshot,
        cliVersion: probed.cliVersion ?? snapshot.cliVersion,
        cliVersionRaw: probed.cliVersionRaw ?? snapshot.cliVersionRaw,
        rtkVersion: probed.rtkVersion ?? snapshot.rtkVersion,
        rtkVersionRaw: probed.rtkVersionRaw ?? snapshot.rtkVersionRaw,
        verified: Boolean(probed.cliVersion),
      }
    } catch (error) {
      return {
        ...snapshot,
        verified: false,
        verifyError: error instanceof Error ? error.message : String(error),
      }
    }
  }

  function getBinaryPath() {
    return state.status === 'ready' ? state.binaryPath : undefined
  }

  function getStatus() {
    return { ...state }
  }

  function dispose() {
    disposed = true
  }

  return { prepare, retry, verifyLive, getBinaryPath, getStatus, dispose }
}
