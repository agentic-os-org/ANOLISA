import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  statSync,
  utimesSync,
  writeFileSync,
} from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, describe, it } from 'node:test'
import { gzipSync } from 'node:zlib'
import { createBinaryManager } from '../src/host/binary-manager.js'

const tempDirs = []
function makeTemp(prefix = 'tl-bin-') {
  const dir = mkdtempSync(join(tmpdir(), prefix))
  tempDirs.push(dir)
  return dir
}

afterEach(() => {
  while (tempDirs.length > 0) {
    rmSync(tempDirs.pop(), { recursive: true, force: true })
  }
})

function sha256(buf) {
  return createHash('sha256').update(buf).digest('hex')
}

function createFakePackage(root, { version = '0.9.9', reportedVersion = version, rtkVersion = '0.49.0', corruptBinarySha = false, corruptGzSha = false, omitField, target = `${process.platform}-${process.arch}` } = {}) {
  const script = `#!/bin/sh
if [ "$1" = "--version" ]; then
  echo "tokenless ${reportedVersion}"
  exit 0
fi
if [ "$1" = "rtk" ] && [ "$2" = "--version" ]; then
  echo "rtk ${rtkVersion}"
  exit 0
fi
exit 1
`
  const rawBuf = Buffer.from(script, 'utf8')
  const gzBuf = gzipSync(rawBuf)
  const relFile = `assets/bin/tokenless-${target}.gz`
  mkdirSync(join(root, 'assets', 'bin'), { recursive: true })
  writeFileSync(join(root, relFile), gzBuf)
  const manifest = {
    schemaVersion: 1,
    version,
    rtkVersion,
    targets: {
      [target]: {
        platform: target.split('-')[0],
        arch: target.split('-')[1],
        executable: 'tokenless',
        file: relFile,
        compression: 'gzip',
        binarySize: rawBuf.length,
        binarySha256: corruptBinarySha ? '0'.repeat(64) : sha256(rawBuf),
        compressedSize: gzBuf.length,
        compressedSha256: corruptGzSha ? 'f'.repeat(64) : sha256(gzBuf),
      },
    },
  }
  if (omitField) delete manifest.targets[target][omitField]
  writeFileSync(join(root, 'assets', 'manifest.json'), JSON.stringify(manifest, null, 2))
  return { rawBuf, gzBuf, relFile }
}

describe('binary-manager', () => {
  it('extracts atomically, verifies version/sha256, and reuses cached binary on restart', async () => {
    const pkg = makeTemp('tl-pkg-')
    const binRoot = makeTemp('tl-cache-')
    const { relFile } = createFakePackage(pkg, { version: '0.9.9', rtkVersion: '0.49.0' })

    const mgr1 = createBinaryManager({ packageRoot: pkg, binRoot })
    assert.equal(mgr1.getBinaryPath(), undefined)
    const status1 = await mgr1.prepare()
    assert.equal(status1.status, 'ready')
    assert.equal(status1.reused, false)
    assert.equal(status1.cliVersion, '0.9.9')
    assert.equal(status1.rtkVersion, '0.49.0')
    assert.ok(status1.binaryPath && existsSync(status1.binaryPath))
    assert.equal(mgr1.getBinaryPath(), status1.binaryPath)
    if (process.platform !== 'win32') {
      assert.ok((statSync(status1.binaryPath).mode & 0o111) !== 0)
    }

    // Remove the archive to prove the warm start reuses the extracted cache without re-extracting.
    rmSync(join(pkg, relFile))
    const mgr2 = createBinaryManager({ packageRoot: pkg, binRoot })
    const status2 = await mgr2.prepare()
    assert.equal(status2.status, 'ready')
    assert.equal(status2.reused, true)
    assert.equal(status2.binaryPath, status1.binaryPath)
    assert.equal(status2.cliVersion, '0.9.9')
  })

  it('re-extracts when cached binary is tampered with and verifyLive detects tampering read-only', async () => {
    const pkg = makeTemp('tl-pkg-')
    const binRoot = makeTemp('tl-cache-')
    const { rawBuf } = createFakePackage(pkg, { version: '0.9.9' })

    const mgr1 = createBinaryManager({ packageRoot: pkg, binRoot })
    const st1 = await mgr1.prepare()
    assert.equal(st1.status, 'ready')

    writeFileSync(st1.binaryPath, '#!/bin/sh\necho tampered\n', { mode: 0o755 })
    const liveSize = await mgr1.verifyLive()
    assert.equal(liveSize.verified, false)
    assert.match(liveSize.verifyError, /size/)

    const sameSize = Buffer.alloc(rawBuf.length, '#')
    writeFileSync(st1.binaryPath, sameSize, { mode: 0o755 })
    const liveSha = await mgr1.verifyLive()
    assert.equal(liveSha.verified, false)
    assert.match(liveSha.verifyError, /SHA-256/)

    const mgr2 = createBinaryManager({ packageRoot: pkg, binRoot })
    const st2 = await mgr2.prepare()
    assert.equal(st2.status, 'ready')
    assert.equal(st2.reused, false)
    const live2 = await mgr2.verifyLive()
    assert.equal(live2.verified, true)

    // Dropping integrity metadata from manifest.json must also fail verifyLive closed.
    const manifestPath = join(pkg, 'assets', 'manifest.json')
    const manifest = JSON.parse(readFileSync(manifestPath, 'utf8'))
    delete manifest.targets[`${process.platform}-${process.arch}`].binarySha256
    writeFileSync(manifestPath, JSON.stringify(manifest, null, 2))
    const live3 = await mgr2.verifyLive()
    assert.equal(live3.verified, false)
    assert.match(live3.verifyError, /missing required integrity metadata/)
  })

  it('fails open without leaving temp files on checksum, metadata, or version mismatch', async () => {
    for (const opts of [
      { corruptBinarySha: true, pattern: /Extracted binary SHA-256 mismatch/ },
      { corruptGzSha: true, pattern: /Compressed archive SHA-256 mismatch/ },
      { omitField: 'compressedSha256', pattern: /missing required integrity metadata/ },
      { omitField: 'binarySha256', pattern: /missing required integrity metadata/ },
      { omitField: 'binarySize', pattern: /missing required integrity metadata/ },
      { reportedVersion: '0.8.0', pattern: /version mismatch/ },
    ]) {
      const pkg = makeTemp('tl-pkg-')
      const binRoot = makeTemp('tl-cache-')
      createFakePackage(pkg, opts)
      const mgr = createBinaryManager({ packageRoot: pkg, binRoot })
      const st = await mgr.prepare()
      assert.equal(st.status, 'failed')
      assert.equal(mgr.getBinaryPath(), undefined)
      assert.match(st.error, opts.pattern)
      const targetDir = join(binRoot, `0.9.9-${process.platform}-${process.arch}`)
      if (existsSync(targetDir)) {
        assert.deepEqual(readdirSync(targetDir), [])
      }
    }
  })

  it('isolates upgrades in versioned directories without removing older versions', async () => {
    const pkg1 = makeTemp('tl-pkg1-')
    const pkg2 = makeTemp('tl-pkg2-')
    const binRoot = makeTemp('tl-cache-')
    createFakePackage(pkg1, { version: '0.9.8' })
    createFakePackage(pkg2, { version: '0.9.9' })

    const m1 = createBinaryManager({ packageRoot: pkg1, binRoot })
    const s1 = await m1.prepare()
    assert.equal(s1.status, 'ready')

    const oldDir = join(binRoot, `0.9.8-${process.platform}-${process.arch}`)
    const oldTime = new Date(Date.now() - 48 * 3600 * 1000)
    utimesSync(oldDir, oldTime, oldTime)

    const m2 = createBinaryManager({ packageRoot: pkg2, binRoot })
    const s2 = await m2.prepare()
    assert.equal(s2.status, 'ready')
    assert.notEqual(s2.binaryPath, s1.binaryPath)
    assert.equal(existsSync(oldDir), true)
    assert.equal(existsSync(m1.getBinaryPath()), true)
    const live = await m1.verifyLive()
    assert.equal(live.verified, true)
  })

  it('reports unsupported platforms and honors explicit overrideBin without manifest', async () => {
    const pkg = makeTemp('tl-pkg-')
    const binRoot = makeTemp('tl-cache-')
    createFakePackage(pkg, { version: '0.9.9' })
    const unsupported = createBinaryManager({ packageRoot: pkg, binRoot, platform: 'freebsd', arch: 'riscv64' })
    const st = await unsupported.prepare()
    assert.equal(st.status, 'unsupported')
    assert.equal(unsupported.getBinaryPath(), undefined)

    const overrideDir = makeTemp('tl-ovr-')
    const overrideBin = join(overrideDir, 'custom-tokenless')
    writeFileSync(overrideBin, '#!/bin/sh\necho "tokenless 0.9.9"\n', { mode: 0o755 })
    const ovr = createBinaryManager({ packageRoot: overrideDir, binRoot, overrideBin })
    const ost = await ovr.prepare()
    assert.equal(ost.status, 'ready')
    assert.equal(ost.source, 'override')
    assert.equal(ost.binaryPath, overrideBin)
  })
})
