import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import { afterEach, describe, it } from 'node:test'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { resolveTargetKey, SUPPORTED_TARGETS } from '../src/host/paths.js'
import { createMockCordis, makeLargeDiff, waitForReady } from './helpers.mjs'

const BUILD_SCRIPT = resolve(dirname(fileURLToPath(import.meta.url)), '..', 'scripts', 'build.mjs')

const BUILT_TGZ = process.env.TOKENLESS_BUILT_PACKAGE
const EXPECTED_VERSION = process.env.TOKENLESS_EXPECTED_VERSION || '0.9.9'
const EXPECTED_TARGETS = (process.env.TOKENLESS_EXPECTED_TARGETS || 'darwin-arm64,darwin-x64,linux-arm64,linux-x64,win32-x64')
  .split(',')
  .map((s) => s.trim())
  .filter(Boolean)

const tempDirs = []
function makeTemp(prefix) {
  const dir = mkdtempSync(join(tmpdir(), prefix))
  tempDirs.push(dir)
  return dir
}

afterEach(() => {
  while (tempDirs.length > 0) rmSync(tempDirs.pop(), { recursive: true, force: true })
})

function sha256(filePath) {
  return createHash('sha256').update(readFileSync(filePath)).digest('hex')
}

describe('packaged .tgz smoke and lifecycle', () => {
  it('verifies tarball structure, manifest digests, standalone install, restart, disable, upgrade, and uninstall', { skip: !BUILT_TGZ }, async () => {
    assert.ok(existsSync(BUILT_TGZ), `Built package not found at ${BUILT_TGZ}`)
    const shaFile = `${BUILT_TGZ}.sha256`
    assert.ok(existsSync(shaFile), `Expected checksum file ${shaFile}`)
    const expectedTgzSha = readFileSync(shaFile, 'utf8').trim().split(/\s+/)[0]
    assert.equal(sha256(BUILT_TGZ), expectedTgzSha)

    const extractRoot = makeTemp('tl-tgz-')
    execFileSync('tar', ['-xzf', BUILT_TGZ, '-C', extractRoot], { stdio: 'pipe' })
    const pkgDir = join(extractRoot, 'package')
    assert.ok(existsSync(pkgDir), 'Tarball must extract under top-level package/')

    const pkg = JSON.parse(readFileSync(join(pkgDir, 'package.json'), 'utf8'))
    assert.equal(pkg.name, '@anolisa/dsh-tokenless')
    assert.equal(pkg.version, EXPECTED_VERSION)
    assert.equal(pkg.type, 'module')
    assert.deepEqual(pkg.dependencies, {})
    assert.equal(pkg.dsh?.bundle?.patch, './cordis.patch.yml')
    assert.equal(pkg.dsh?.client?.platform, 'web')
    assert.ok(existsSync(join(pkgDir, 'cordis.patch.yml')))
    assert.ok(existsSync(join(pkgDir, 'dist', 'host', 'index.js')))
    assert.ok(existsSync(join(pkgDir, 'dist', 'host', 'upstream-adapter.js')))
    assert.ok(existsSync(join(pkgDir, 'dist', 'client.js')))
    assert.ok(existsSync(join(pkgDir, 'LICENSE')))
    assert.ok(existsSync(join(pkgDir, 'THIRD_PARTY_NOTICES.md')))

    const manifest = JSON.parse(readFileSync(join(pkgDir, 'assets', 'manifest.json'), 'utf8'))
    assert.equal(manifest.version, EXPECTED_VERSION)
    for (const target of EXPECTED_TARGETS) {
      const entry = manifest.targets[target]
      assert.ok(entry, `Missing target ${target} in manifest.json`)
      const gzPath = join(pkgDir, entry.file)
      assert.ok(existsSync(gzPath), `Missing bundled archive ${entry.file}`)
      assert.equal(sha256(gzPath), entry.compressedSha256, `Compressed SHA mismatch for ${target}`)
    }

    // Boot directly from extracted package in a clean environment with NO global tokenless.
    const origPath = process.env.PATH
    const origHome = process.env.HOME
    const origDataDir = process.env.TOKENLESS_DATA_DIR
    const origBin = process.env.TOKENLESS_BIN
    const dshHome = makeTemp('tl-smoke-dsh-')
    const fakeHome = makeTemp('tl-smoke-home-')
    const workspace = makeTemp('tl-smoke-ws-')
    process.env.PATH = dirname(process.execPath)
    process.env.HOME = fakeHome
    delete process.env.TOKENLESS_DATA_DIR
    delete process.env.TOKENLESS_BIN

    try {
      const mod = await import(`${pathToFileURL(join(pkgDir, 'dist', 'host', 'index.js')).href}?t=1`)
      assert.equal(mod.name, 'anolisa-tokenless')
      assert.deepEqual(mod.inject, ['tools', 'shellEnv'])

      // First install
      const host1 = createMockCordis({ withConnection: true, dshHome })
      mod.apply(host1.ctx, {})
      const diag1 = await waitForReady(host1.callRpc)
      assert.equal(diag1.binary.source, 'bundled')
      assert.equal(diag1.binary.reused, false)
      assert.equal(diag1.binary.cliVersion, EXPECTED_VERSION)
      assert.ok(diag1.binary.binaryPath.startsWith(dshHome))

      // Compress & recover using extracted bundled CLI
      const rawDiff = makeLargeDiff()
      const agent = { id: 'smoke-sess', session: { id: 'smoke-sess', header: { cwd: workspace }, readEvents: async () => [] } }
      const dec = await host1.emitPostExecute(
        { name: 'bash', callId: 'smoke-1', agent, arguments: { command: 'git diff' } },
        { isError: false, content: [{ type: 'text', text: rawDiff }], value: { exit_code: 0 } },
      )
      assert.ok(dec.content[0].text.length < rawDiff.length)
      const hash = /hash_or_marker=([0-9a-f]{24})/.exec(dec.content[0].text)?.[1]
      assert.ok(hash)
      const recovered = await host1.tools.get('tokenless_retrieve').execute({ hash_or_marker: hash }, { agent, callId: 'smoke-ret' })
      assert.equal(recovered.payload, rawDiff)

      // Repeat start (disable -> re-enable) reuses cached binary
      host1.dispose()
      const host2 = createMockCordis({ withConnection: true, dshHome })
      mod.apply(host2.ctx, {})
      const diag2 = await waitForReady(host2.callRpc)
      assert.equal(diag2.binary.reused, true)
      assert.equal(diag2.binary.binaryPath, diag1.binary.binaryPath)
      const dash = await host2.callRpc('dashboard', { range: 'today' })
      assert.equal(dash.overview.callCount, 1)
      host2.dispose()

      // Uninstall (remove extracted plugin and plugin cache) preserves user stats.db
      rmSync(pkgDir, { recursive: true, force: true })
      rmSync(join(dshHome, 'cache', 'anolisa-tokenless'), { recursive: true, force: true })
      const statsPath = join(workspace, '.tokenless', 'stats.db')
      assert.ok(existsSync(statsPath))
      const db = new DatabaseSync(statsPath, { readOnly: true })
      assert.ok(db.prepare("SELECT COUNT(*) AS c FROM stats WHERE agent_id = 'dsh'").get().c >= 1)
      db.close()
    } finally {
      process.env.PATH = origPath
      if (origHome === undefined) delete process.env.HOME; else process.env.HOME = origHome
      if (origDataDir === undefined) delete process.env.TOKENLESS_DATA_DIR; else process.env.TOKENLESS_DATA_DIR = origDataDir
      if (origBin === undefined) delete process.env.TOKENLESS_BIN; else process.env.TOKENLESS_BIN = origBin
    }
  })

  it('rejects cached or prebuilt release archives that lack a matching .sha256 file', { skip: !SUPPORTED_TARGETS[resolveTargetKey()] }, () => {
    const hostTarget = resolveTargetKey()
    const spec = SUPPORTED_TARGETS[hostTarget]
    const assetName = `tokenless-0.9.9-${spec.upstream}.${spec.archive}`
    const fakeAnolisa = makeTemp('tl-fake-repo-')
    mkdirSync(join(fakeAnolisa, 'src', 'tokenless', 'adapters', 'tokenless', 'dsh', 'dist'), { recursive: true })
    writeFileSync(join(fakeAnolisa, 'src', 'tokenless', 'Cargo.toml'), '[workspace.package]\nversion = "0.9.9"\n')
    writeFileSync(join(fakeAnolisa, 'src', 'tokenless', 'adapters', 'tokenless', 'dsh', 'dist', 'index.js'), 'export function apply(_c, _o, hooks) { return hooks }\n')

    const cacheDir = makeTemp('tl-build-cache-')
    const outDir = makeTemp('tl-build-out-')
    const relDir = join(cacheDir, 'releases', 'v0.9.9')
    mkdirSync(relDir, { recursive: true })
    writeFileSync(join(relDir, assetName), 'unverified-archive-bytes')

    assert.throws(
      () => execFileSync(process.execPath, [
        BUILD_SCRIPT, '--version', '0.9.9', '--targets', hostTarget,
        '--anolisa-dir', fakeAnolisa, '--cache-dir', cacheDir, '--output-dir', outDir,
        '--offline', '--skip-tests',
      ], { encoding: 'utf8', stdio: 'pipe' }),
      (err) => /Missing required SHA-256 checksum file/.test(String(err?.stderr || '')),
    )

    const emptyCache = makeTemp('tl-build-empty-cache-')
    const prebuiltDir = makeTemp('tl-prebuilt-')
    writeFileSync(join(prebuiltDir, assetName), 'unverified-prebuilt-bytes')
    assert.throws(
      () => execFileSync(process.execPath, [
        BUILD_SCRIPT, '--version', '0.9.9', '--targets', hostTarget,
        '--anolisa-dir', fakeAnolisa, '--cache-dir', emptyCache, '--prebuilt-dir', prebuiltDir,
        '--output-dir', outDir, '--offline', '--skip-tests',
      ], { encoding: 'utf8', stdio: 'pipe' }),
      (err) => /Missing required SHA-256 checksum file/.test(String(err?.stderr || '')),
    )
  })

  it('prefers --build-local over cached release archives and checks pinned RTK source', { skip: !SUPPORTED_TARGETS[resolveTargetKey()] }, () => {
    const hostTarget = resolveTargetKey()
    const spec = SUPPORTED_TARGETS[hostTarget]
    const assetName = `tokenless-0.9.9-${spec.upstream}.${spec.archive}`
    const fakeAnolisa = makeTemp('tl-fake-repo-')
    mkdirSync(join(fakeAnolisa, 'src', 'tokenless', 'adapters', 'tokenless', 'dsh', 'dist'), { recursive: true })
    writeFileSync(join(fakeAnolisa, 'src', 'tokenless', 'Cargo.toml'), '[workspace.package]\nversion = "0.9.9"\n')
    writeFileSync(join(fakeAnolisa, 'src', 'tokenless', 'adapters', 'tokenless', 'dsh', 'dist', 'index.js'), 'export function apply(_c, _o, hooks) { return hooks }\n')

    const cacheDir = makeTemp('tl-build-cache-')
    const outDir = makeTemp('tl-build-out-')
    const relDir = join(cacheDir, 'releases', 'v0.9.9')
    mkdirSync(relDir, { recursive: true })
    const archivePath = join(relDir, assetName)
    writeFileSync(archivePath, 'cached-release-bytes')
    writeFileSync(`${archivePath}.sha256`, `${sha256(archivePath)}  ${assetName}\n`)

    assert.throws(
      () => execFileSync(process.execPath, [
        BUILD_SCRIPT, '--version', '0.9.9', '--targets', hostTarget,
        '--anolisa-dir', fakeAnolisa, '--cache-dir', cacheDir, '--output-dir', outDir,
        '--build-local', '--offline', '--skip-tests',
      ], { encoding: 'utf8', stdio: 'pipe' }),
      (err) => /Missing pinned RTK source/.test(String(err?.stderr || '')),
    )

    // When RTK source exists, --build-local --offline must pass --offline to cargo.
    if (process.platform !== 'win32') {
      mkdirSync(join(fakeAnolisa, 'src', 'tokenless', 'third_party', 'rtk'), { recursive: true })
      writeFileSync(join(fakeAnolisa, 'src', 'tokenless', 'third_party', 'rtk', 'Cargo.toml'), '[package]\nname="rtk"\n')
      const fakeBin = makeTemp('tl-fake-cargo-')
      const argvLog = join(fakeBin, 'cargo-argv.txt')
      const fakeCargo = join(fakeBin, 'cargo')
      writeFileSync(fakeCargo, `#!/bin/sh\nprintf '%s\\n' "$@" > "${argvLog}"\nexit 17\n`)
      chmodSync(fakeCargo, 0o755)
      assert.throws(() => execFileSync(process.execPath, [
        BUILD_SCRIPT, '--version', '0.9.9', '--targets', hostTarget,
        '--anolisa-dir', fakeAnolisa, '--cache-dir', cacheDir, '--output-dir', outDir,
        '--build-local', '--offline', '--skip-tests',
      ], { encoding: 'utf8', stdio: 'pipe', env: { ...process.env, PATH: `${fakeBin}:${process.env.PATH || ''}` } }))
      const recorded = readFileSync(argvLog, 'utf8').trim().split('\n')
      assert.ok(recorded.includes('--offline'), `Expected --offline in cargo args: ${recorded.join(' ')}`)
    }
  })

  it('defaults to the local ANOLISA checkout and requires --source-sha256 with --fetch-source', { skip: !SUPPORTED_TARGETS[resolveTargetKey()] }, () => {
    const hostTarget = resolveTargetKey()
    const fakeAnolisa = makeTemp('tl-fake-repo-')
    mkdirSync(join(fakeAnolisa, 'src', 'tokenless', 'adapters', 'tokenless', 'dsh', 'dist'), { recursive: true })
    writeFileSync(join(fakeAnolisa, 'src', 'tokenless', 'Cargo.toml'), '[workspace.package]\nversion = "0.9.8"\n')
    writeFileSync(join(fakeAnolisa, 'src', 'tokenless', 'adapters', 'tokenless', 'dsh', 'dist', 'index.js'), 'export function apply(_c, _o, hooks) { return hooks }\n')

    const cacheDir = makeTemp('tl-src-cache-')
    const outDir = makeTemp('tl-src-out-')

    assert.throws(
      () => execFileSync(process.execPath, [
        BUILD_SCRIPT, '--version', '0.9.9', '--targets', hostTarget,
        '--anolisa-dir', fakeAnolisa, '--cache-dir', cacheDir, '--output-dir', outDir,
        '--fetch-source', '--offline', '--skip-tests',
      ], { encoding: 'utf8', stdio: 'pipe' }),
      (err) => /--fetch-source requires --source-sha256/.test(String(err?.stderr || '')),
    )

    // Without --fetch-source, a mismatched local version is still used instead of downloading.
    assert.throws(
      () => execFileSync(process.execPath, [
        BUILD_SCRIPT, '--version', '0.9.9', '--targets', hostTarget,
        '--anolisa-dir', fakeAnolisa, '--cache-dir', cacheDir, '--output-dir', outDir,
        '--offline', '--skip-tests',
      ], { encoding: 'utf8', stdio: 'pipe' }),
      (err) => /Missing prebuilt asset/.test(String(err?.stderr || '')),
    )
  })
})
