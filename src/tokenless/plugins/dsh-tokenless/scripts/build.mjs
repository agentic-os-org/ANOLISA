#!/usr/bin/env node
/**
 * Single-command automated builder and packager for `@anolisa/dsh-tokenless`.
 *
 * Uses only Node 22+ standard libraries plus standard system archiving tools
 * (`tar`, `python3`/`unzip`, optional `cargo`), so no external npm install is
 * required to build, verify, test, or pack the distributable DSH bundle.
 *
 * Usage:
 *   node scripts/build.mjs [options]
 *
 * Options:
 *   --version <latest|x.y.z>  Tokenless release version (default: local Cargo.toml or latest)
 *   --anolisa-dir <path>      Local ANOLISA source checkout (default: auto-detected parent repo)
 *   --fetch-source            Download ANOLISA tag source tarball instead of using local checkout
 *   --source-sha256 <hex>     Required 64-char SHA-256 digest when using --fetch-source
 *   --output-dir <path>       Directory for final .tgz and .sha256 (default: ./out)
 *   --cache-dir <path>        Cache directory for downloaded releases (default: ./.cache)
 *   --prebuilt-dir <path>     Local directory containing pre-downloaded release archives
 *   --targets <all|csv>       Target list (default: all 5 upstream platforms)
 *   --repo <owner/name>       GitHub repo hosting tokenless/v* releases (default: agentic-os-org/ANOLISA)
 *   --build-local             Build the host platform binary from --anolisa-dir with cargo
 *   --offline                 Disable network fetches; require cache, --prebuilt-dir, or --build-local
 *   --skip-tests              Skip automated unit and package smoke tests
 *   --help                    Show this help message
 */
import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import {
  chmodSync,
  copyFileSync,
  createReadStream,
  createWriteStream,
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  renameSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs'
import { basename, dirname, join, resolve } from 'node:path'
import { pipeline } from 'node:stream/promises'
import { fileURLToPath } from 'node:url'
import vm from 'node:vm'
import { createGzip } from 'node:zlib'
import { PACKAGE_NAME, resolveTargetKey, SUPPORTED_TARGETS } from '../src/host/paths.js'
import { parseVersionOutput } from '../src/host/binary-manager.js'

const SCRIPT_DIR = dirname(fileURLToPath(import.meta.url))
const PLUGIN_DIR = resolve(SCRIPT_DIR, '..')
const DEFAULT_ANOLISA_DIR = resolve(PLUGIN_DIR, '..', '..', '..', '..')
const DEFAULT_REPO = 'agentic-os-org/ANOLISA'
const HOST_FILES = ['index.js', 'paths.js', 'binary-manager.js', 'recovery.js', 'rpc.js', 'stats-store.js']
const CLIENT_MODULES = [
  'locales.js',
  'format.js',
  'api.js',
  'icons.js',
  'Chart.js',
  'SessionList.js',
  'DiffDrawer.js',
  'DiagnosticsModal.js',
  'StorageModal.js',
  'Dashboard.js',
  'index.js',
]

function parseArgs(argv) {
  const opts = {
    version: undefined,
    anolisaDir: undefined,
    anolisaDirExplicit: false,
    fetchSource: false,
    sourceSha256: undefined,
    outputDir: join(PLUGIN_DIR, 'out'),
    cacheDir: join(PLUGIN_DIR, '.cache'),
    prebuiltDir: undefined,
    targets: 'all',
    repo: DEFAULT_REPO,
    buildLocal: false,
    offline: false,
    skipTests: false,
    help: false,
  }
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i]
    const next = () => {
      if (i + 1 >= argv.length) throw new Error(`Missing value for ${arg}`)
      i += 1
      return argv[i]
    }
    switch (arg) {
      case '--version': opts.version = next(); break
      case '--anolisa-dir': opts.anolisaDir = resolve(next()); opts.anolisaDirExplicit = true; break
      case '--fetch-source': opts.fetchSource = true; break
      case '--source-sha256': opts.sourceSha256 = next().trim().toLowerCase(); break
      case '--output-dir': opts.outputDir = resolve(next()); break
      case '--cache-dir': opts.cacheDir = resolve(next()); break
      case '--prebuilt-dir': opts.prebuiltDir = resolve(next()); break
      case '--targets': opts.targets = next(); break
      case '--repo': opts.repo = next(); break
      case '--build-local': opts.buildLocal = true; break
      case '--offline': opts.offline = true; break
      case '--skip-tests': opts.skipTests = true; break
      case '--help':
      case '-h': opts.help = true; break
      default:
        throw new Error(`Unknown argument: ${arg}`)
    }
  }
  if (opts.sourceSha256 !== undefined && !/^[0-9a-f]{64}$/.test(opts.sourceSha256)) {
    throw new Error('--source-sha256 must be a 64-character hex SHA-256 digest')
  }
  if (!opts.anolisaDir && existsSync(join(DEFAULT_ANOLISA_DIR, 'src', 'tokenless', 'Cargo.toml'))) {
    opts.anolisaDir = DEFAULT_ANOLISA_DIR
  }
  return opts
}

function log(step, message) {
  console.log(`[${step}] ${message}`)
}

async function sha256File(filePath) {
  const hash = createHash('sha256')
  await pipeline(createReadStream(filePath), hash)
  return hash.digest('hex')
}

function readLocalCargoVersion(anolisaDir) {
  if (!anolisaDir) return undefined
  const cargoPath = join(anolisaDir, 'src', 'tokenless', 'Cargo.toml')
  if (!existsSync(cargoPath)) return undefined
  const text = readFileSync(cargoPath, 'utf8')
  const pkgSection = text.match(/\[(?:workspace\.)?package\][\s\S]*?(?=\n\[|$)/)
  if (!pkgSection) return undefined
  const match = /^\s*version\s*=\s*"([^"]+)"/m.exec(pkgSection[0])
  return match ? match[1] : undefined
}

function readPinnedRtkVersion(anolisaDir) {
  if (!anolisaDir) return undefined
  const setupPath = join(anolisaDir, 'src', 'tokenless', 'packaging', 'build', 'setup-rtk.sh')
  if (!existsSync(setupPath)) return undefined
  const text = readFileSync(setupPath, 'utf8')
  const match = /RTK_(?:RELEASE|TAG|VERSION)[^"\n]*["']v?(\d+\.\d+\.\d+(?:-[^"']+)?)["']/.exec(text)
  return match ? match[1] : undefined
}

function compareSemver(a, b) {
  const pa = a.split(/[.-]/).map((s) => (/^\d+$/.test(s) ? Number(s) : s))
  const pb = b.split(/[.-]/).map((s) => (/^\d+$/.test(s) ? Number(s) : s))
  for (let i = 0; i < Math.max(pa.length, pb.length); i += 1) {
    const va = pa[i] ?? 0
    const vb = pb[i] ?? 0
    if (va === vb) continue
    if (typeof va === 'number' && typeof vb === 'number') return va - vb
    return String(va).localeCompare(String(vb))
  }
  return 0
}

async function fetchJson(url) {
  const headers = {
    accept: 'application/vnd.github+json',
    'user-agent': 'anolisa-dsh-tokenless-builder',
  }
  const token = process.env.GITHUB_TOKEN || process.env.GH_TOKEN
  if (token) headers.authorization = `Bearer ${token}`
  const res = await fetch(url, { headers })
  if (!res.ok) throw new Error(`HTTP ${res.status} fetching ${url}`)
  return res.json()
}

async function downloadFile(url, destPath) {
  mkdirSync(dirname(destPath), { recursive: true })
  const tmpPath = `${destPath}.part.${process.pid}`
  try {
    const res = await fetch(url, {
      redirect: 'follow',
      headers: { 'user-agent': 'anolisa-dsh-tokenless-builder' },
    })
    if (!res.ok || !res.body) throw new Error(`HTTP ${res.status} downloading ${url}`)
    await pipeline(res.body, createWriteStream(tmpPath))
    renameSync(tmpPath, destPath)
  } finally {
    rmSync(tmpPath, { force: true })
  }
}

async function resolveVersion(opts) {
  const localVersion = readLocalCargoVersion(opts.anolisaDir)
  if (opts.version && opts.version !== 'latest') {
    return opts.version.replace(/^v/, '')
  }
  if (opts.version === 'latest' || (!opts.version && !localVersion)) {
    if (opts.offline) {
      if (localVersion) return localVersion
      throw new Error('Cannot resolve latest Tokenless version in --offline mode without --version or local Cargo.toml')
    }
    const releases = await fetchJson(`https://api.github.com/repos/${opts.repo}/releases?per_page=40`)
    const stable = releases
      .filter((r) => !r.draft && !r.prerelease && typeof r.tag_name === 'string' && /^tokenless\/v\d+\.\d+\.\d+$/.test(r.tag_name))
      .map((r) => r.tag_name.slice('tokenless/v'.length))
      .sort((a, b) => compareSemver(b, a))
    if (stable.length === 0) {
      throw new Error(`No stable tokenless/v* releases found in ${opts.repo}`)
    }
    return stable[0]
  }
  return localVersion
}

async function ensureAnolisaSource(opts, version) {
  // Always prefer the local checkout unless --fetch-source is explicitly requested,
  // so --version latest cannot silently swap out the current branch's adapter.
  if (opts.anolisaDir && !opts.fetchSource) {
    const adapterPath = join(opts.anolisaDir, 'src', 'tokenless', 'adapters', 'tokenless', 'dsh', 'dist', 'index.js')
    if (!existsSync(adapterPath)) {
      throw new Error(`Upstream DSH adapter not found at ${adapterPath}`)
    }
    return { dir: opts.anolisaDir, source: 'local' }
  }
  if (!opts.fetchSource) {
    throw new Error(
      `Local ANOLISA checkout not found. Pass --anolisa-dir <path>, or pass --fetch-source --source-sha256 <sha256> to download tag tokenless/v${version}`,
    )
  }
  if (!opts.sourceSha256) {
    throw new Error(
      `--fetch-source requires --source-sha256 <sha256> to verify the downloaded tokenless/v${version} source tarball`,
    )
  }

  const tarball = join(opts.cacheDir, 'sources', `tokenless-v${version}.tar.gz`)
  let verifiedTarball = false
  if (existsSync(tarball)) {
    const actual = await sha256File(tarball)
    if (actual === opts.sourceSha256) {
      verifiedTarball = true
    } else if (opts.offline) {
      throw new Error(`SHA-256 mismatch for cached source tarball ${tarball}: expected ${opts.sourceSha256}, got ${actual}`)
    }
  }
  if (!verifiedTarball) {
    if (opts.offline) {
      throw new Error(`Missing cached source tarball ${tarball} in --offline mode`)
    }
    const url = `https://github.com/${opts.repo}/archive/refs/tags/tokenless/v${version}.tar.gz`
    const staging = `${tarball}.staging.${process.pid}`
    log('2/10', `Downloading source tarball ${url}`)
    try {
      await downloadFile(url, staging)
      const actual = await sha256File(staging)
      if (actual !== opts.sourceSha256) {
        throw new Error(`SHA-256 mismatch for source tarball ${url}: expected ${opts.sourceSha256}, got ${actual}`)
      }
      renameSync(staging, tarball)
    } finally {
      rmSync(staging, { force: true })
    }
  }

  const srcCacheDir = join(opts.cacheDir, 'sources', `tokenless-v${version}-${opts.sourceSha256.slice(0, 12)}`)
  const adapterInCache = join(srcCacheDir, 'src', 'tokenless', 'adapters', 'tokenless', 'dsh', 'dist', 'index.js')
  if (!existsSync(adapterInCache)) {
    rmSync(srcCacheDir, { recursive: true, force: true })
    mkdirSync(srcCacheDir, { recursive: true })
    execFileSync('tar', ['-xzf', tarball, '--strip-components=1', '-C', srcCacheDir], { stdio: 'inherit' })
  }
  return { dir: srcCacheDir, source: 'tag-tarball', sha256: opts.sourceSha256 }
}

function parseSha256File(filePath) {
  const text = readFileSync(filePath, 'utf8').trim()
  const match = /^([0-9a-f]{64})\b/i.exec(text)
  if (!match) throw new Error(`Invalid SHA-256 checksum file: ${filePath}`)
  return match[1].toLowerCase()
}

function findFileRecursive(dir, filename) {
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

function extractArchive(archivePath, archiveType, destDir) {
  rmSync(destDir, { recursive: true, force: true })
  mkdirSync(destDir, { recursive: true })
  if (archiveType === 'tar.gz') {
    execFileSync('tar', ['-xzf', archivePath, '-C', destDir], { stdio: 'pipe' })
    return
  }
  if (archiveType === 'zip') {
    try {
      execFileSync('unzip', ['-q', '-o', archivePath, '-d', destDir], { stdio: 'pipe' })
      return
    } catch {
      execFileSync('python3', ['-m', 'zipfile', '-e', archivePath, destDir], { stdio: 'pipe' })
      return
    }
  }
  throw new Error(`Unsupported archive type: ${archiveType}`)
}

function verifyBinaryHeader(binaryPath, targetKey) {
  const fd = readFileSync(binaryPath).subarray(0, 64)
  if (fd.length < 32) throw new Error(`Binary too small for ${targetKey}: ${binaryPath}`)
  if (targetKey.startsWith('linux-')) {
    if (fd[0] !== 0x7f || fd[1] !== 0x45 || fd[2] !== 0x4c || fd[3] !== 0x46) {
      throw new Error(`Expected ELF header for ${targetKey}: ${binaryPath}`)
    }
    const machine = fd.readUInt16LE(18)
    if (targetKey === 'linux-x64' && machine !== 0x3e) {
      throw new Error(`Expected ELF x86_64 (0x3e) for ${targetKey}, got 0x${machine.toString(16)}`)
    }
    if (targetKey === 'linux-arm64' && machine !== 0xb7) {
      throw new Error(`Expected ELF aarch64 (0xb7) for ${targetKey}, got 0x${machine.toString(16)}`)
    }
    return
  }
  if (targetKey.startsWith('darwin-')) {
    const magic = fd.readUInt32BE(0)
    const isMachO64LE = magic === 0xcffaedfe
    const isFat = magic === 0xcafebabe || magic === 0xbebafeca
    if (!isMachO64LE && !isFat) {
      throw new Error(`Expected Mach-O header for ${targetKey}, got 0x${magic.toString(16)}`)
    }
    if (isMachO64LE) {
      const cpuType = fd.readUInt32LE(4)
      if (targetKey === 'darwin-x64' && cpuType !== 0x01000007) {
        throw new Error(`Expected Mach-O x86_64 for ${targetKey}, got 0x${cpuType.toString(16)}`)
      }
      if (targetKey === 'darwin-arm64' && cpuType !== 0x0100000c) {
        throw new Error(`Expected Mach-O arm64 for ${targetKey}, got 0x${cpuType.toString(16)}`)
      }
    }
    return
  }
  if (targetKey === 'win32-x64') {
    if (fd[0] !== 0x4d || fd[1] !== 0x5a) {
      throw new Error(`Expected PE (MZ) header for ${targetKey}: ${binaryPath}`)
    }
  }
}

async function gzipBinary(srcPath, destPath) {
  mkdirSync(dirname(destPath), { recursive: true })
  const rawSha = createHash('sha256')
  const gzSha = createHash('sha256')
  const data = readFileSync(srcPath)
  rawSha.update(data)
  await pipeline(createReadStream(srcPath), createGzip({ level: 9 }), createWriteStream(destPath))
  const gzData = readFileSync(destPath)
  gzSha.update(gzData)
  return {
    binarySize: data.length,
    binarySha256: rawSha.digest('hex'),
    compressedSize: gzData.length,
    compressedSha256: gzSha.digest('hex'),
  }
}

/**
 * Transform one top-level ES module from `src/client/` into a synchronous CJS
 * wrapper function body. Keeps source files directly importable by Node ESM
 * tests without introducing an external bundler dependency.
 */
function transformClientModule(source, filename) {
  const exported = []
  let code = source

  // Rewrite `import { a, b as c } from './mod.js'` (single or multi-line).
  code = code.replace(
    /^import\s*\{([\s\S]*?)\}\s*from\s*['"](\.\/[^'"]+)['"][ \t]*;?(?=\r?\n|$)/gm,
    (_match, names, spec) => {
      const normalized = names.replace(/\s+as\s+/g, ': ')
      return `const {${normalized}} = __req(${JSON.stringify(spec)});`
    },
  )

  // Rewrite `export function name(` and `export const name =`.
  code = code.replace(/^export\s+(async\s+)?function\s+([A-Za-z_$][\w$]*)/gm, (_m, asyncKw, name) => {
    exported.push(name)
    return `${asyncKw || ''}function ${name}`
  })
  code = code.replace(/^export\s+const\s+([A-Za-z_$][\w$]*)/gm, (_m, name) => {
    exported.push(name)
    return `const ${name}`
  })

  if (/^\s*(?:import|export)\s/m.test(code)) {
    throw new Error(`Unsupported import/export syntax remaining in ${filename}`)
  }

  const trailer = exported.map((name) => `exports.${name} = ${name};`).join('\n')
  return `${code}\n${trailer}\n`
}

/** Build the single DSH `window.__ModuleLoader__.load(...)` client bundle. */
export function bundleClient(clientDir, packageName = PACKAGE_NAME) {
  const cssPath = join(clientDir, 'styles.css')
  const cssText = readFileSync(cssPath, 'utf8')
  const entries = []
  for (const modName of CLIENT_MODULES) {
    const filePath = join(clientDir, modName)
    const raw = readFileSync(filePath, 'utf8')
    const transformed = transformClientModule(raw, modName)
    entries.push(`  ${JSON.stringify(`./${modName}`)}: function (exports, __req) {\n${transformed}\n  }`)
  }
  const bundle = [
    `/* Generated by scripts/build.mjs for ${packageName}. Do not edit directly. */`,
    'window.__ModuleLoader__.load({',
    `  id: ${JSON.stringify(packageName)},`,
    '  meta() {',
    '    return {',
    '      stylesheets: {',
    '        "style.css": {',
    `          text: () => ${JSON.stringify(cssText)},`,
    '        },',
    '      },',
    '    };',
    '  },',
    '  factory(require) {',
    '    const __modules = {',
    entries.join(',\n'),
    '    };',
    '    const __cache = Object.create(null);',
    '    function __req(id) {',
    '      if (__cache[id]) return __cache[id].exports;',
    '      const fn = __modules[id];',
    '      if (!fn) throw new Error("Unknown client module: " + id);',
    '      const mod = { exports: {} };',
    '      __cache[id] = mod;',
    '      fn(mod.exports, __req);',
    '      return mod.exports;',
    '    }',
    '    return __req("./index.js").createClientPlugin(require);',
    '  },',
    '});',
    '',
  ].join('\n')

  // Syntax-check generated client bundle immediately.
  new vm.Script(bundle, { filename: 'dist/client.js' })
  return bundle
}

function buildThirdPartyNotices({ version, rtkVersion, anolisaDir, sbomPath }) {
  const lines = [
    '# Third-Party Notices',
    '',
    `This package (\`${PACKAGE_NAME}\` v${version}) is licensed under the Apache License, Version 2.0 (see \`LICENSE\`).`,
    '',
    '## Bundled Components',
    '',
    '### 1. Tokenless CLI (ANOLISA)',
    `- Version: ${version}`,
    '- Source: https://github.com/agentic-os-org/ANOLISA',
    '- License: Apache-2.0',
    '',
    '### 2. RTK (embedded inside Tokenless CLI)',
    `- Version: ${rtkVersion || 'embedded in Tokenless release'}`,
    '- Source: https://github.com/rtk-ai/rtk',
    '- License: MIT (see upstream NOTICE and SBOM below)',
    '',
  ]
  const noticePath = join(anolisaDir, 'NOTICE')
  if (existsSync(noticePath)) {
    lines.push('## Upstream ANOLISA NOTICE', '', '```text', readFileSync(noticePath, 'utf8').trim(), '```', '')
  }
  if (sbomPath && existsSync(sbomPath)) {
    try {
      const sbom = JSON.parse(readFileSync(sbomPath, 'utf8'))
      const components = Array.isArray(sbom?.components) ? sbom.components : []
      if (components.length > 0) {
        lines.push(`## Rust Dependency Inventory (from ${basename(sbomPath)})`, '')
        lines.push('| Component | Version | License |', '| --- | --- | --- |')
        const sorted = [...components].sort((a, b) => String(a.name).localeCompare(String(b.name)))
        for (const c of sorted) {
          const lic = (Array.isArray(c.licenses) ? c.licenses : [])
            .map((l) => l.license?.id || l.license?.name || l.expression)
            .filter(Boolean)
            .join(', ') || 'See upstream crate'
          lines.push(`| ${c.name} | ${c.version || ''} | ${lic.replaceAll('|', '\\|')} |`)
        }
        lines.push('')
      }
    } catch {
      // Ignore malformed optional SBOM.
    }
  }
  return lines.join('\n')
}

function packTarball(stageDir, outTgzPath) {
  mkdirSync(dirname(outTgzPath), { recursive: true })
  const packParent = dirname(stageDir)
  const pkgLink = join(packParent, 'package')
  rmSync(pkgLink, { recursive: true, force: true })
  // Copy stageDir -> package and clear group/other write bits regardless of host umask.
  execFileSync('cp', ['-a', stageDir, pkgLink], { stdio: 'pipe' })
  execFileSync('chmod', ['-R', 'go-w', pkgLink], { stdio: 'pipe' })
  try {
    try {
      execFileSync('tar', [
        '--sort=name',
        '--mtime=UTC 2025-01-01',
        '--owner=0',
        '--group=0',
        '--numeric-owner',
        '-czf',
        outTgzPath,
        '-C',
        packParent,
        'package',
      ], { stdio: 'pipe' })
    } catch {
      // Fallback for BSD tar without GNU normalization flags.
      execFileSync('tar', ['-czf', outTgzPath, '-C', packParent, 'package'], { stdio: 'pipe' })
    }
  } finally {
    rmSync(pkgLink, { recursive: true, force: true })
  }
}

async function main() {
  const opts = parseArgs(process.argv.slice(2))
  if (opts.help) {
    console.log(readFileSync(fileURLToPath(import.meta.url), 'utf8').match(/\/\*\*[\s\S]*?\*\//)[0])
    return
  }

  const targetKeys = opts.targets === 'all'
    ? Object.keys(SUPPORTED_TARGETS)
    : opts.targets.split(',').map((s) => s.trim()).filter(Boolean)
  for (const key of targetKeys) {
    if (!Object.prototype.hasOwnProperty.call(SUPPORTED_TARGETS, key)) {
      throw new Error(`Unsupported target "${key}". Supported: ${Object.keys(SUPPORTED_TARGETS).join(', ')}`)
    }
  }

  // 1. Select Tokenless version.
  const version = await resolveVersion(opts)
  log('1/10', `Selected Tokenless version: ${version}`)

  // 2. Resolve ANOLISA source tree.
  const anolisaSource = await ensureAnolisaSource(opts, version)
  const anolisaDir = anolisaSource.dir
  log('2/10', `Using ANOLISA source (${anolisaSource.source}): ${anolisaDir}`)

  // 3. Fetch or locate binaries for requested targets.
  const releaseCacheDir = join(opts.cacheDir, 'releases', `v${version}`)
  const extractCacheDir = join(opts.cacheDir, 'extracted', `v${version}`)
  mkdirSync(releaseCacheDir, { recursive: true })
  mkdirSync(extractCacheDir, { recursive: true })

  const hostTarget = resolveTargetKey()
  const rawBinaries = new Map()
  let firstSbomPath

  for (const targetKey of targetKeys) {
    const spec = SUPPORTED_TARGETS[targetKey]
    const assetName = `tokenless-${version}-${spec.upstream}.${spec.archive}`
    const shaName = `${assetName}.sha256`
    const sbomName = `${assetName}.cdx.json`

    if (opts.buildLocal && targetKey === hostTarget) {
      const tokenlessDir = join(anolisaDir, 'src', 'tokenless')
      const rtkDir = join(tokenlessDir, 'third_party', 'rtk')
      const setupRtk = join(tokenlessDir, 'packaging', 'build', 'setup-rtk.sh')
      if (!existsSync(join(rtkDir, 'Cargo.toml'))) {
        if (opts.offline) {
          throw new Error(`Missing pinned RTK source at ${rtkDir} in --offline mode; run "bash ${setupRtk}" first`)
        }
        if (!existsSync(setupRtk)) {
          throw new Error(`Missing pinned RTK source at ${rtkDir} and setup script ${setupRtk}`)
        }
        log('3/10', `Preparing pinned RTK source with ${setupRtk}`)
        execFileSync('bash', [setupRtk], { stdio: 'inherit', cwd: tokenlessDir })
      } else if (existsSync(setupRtk)) {
        // Verify pinned RTK commit and patch markers offline when already populated.
        execFileSync('bash', [setupRtk], { stdio: 'inherit', cwd: tokenlessDir })
      }
      log('3/10', `Building local host binary (${targetKey}) with cargo`)
      execFileSync('cargo', [
        'build',
        '--release',
        ...(opts.offline ? ['--offline'] : []),
        '--manifest-path',
        join(tokenlessDir, 'Cargo.toml'),
        '--bin',
        'tokenless',
      ], { stdio: 'inherit' })
      const built = join(tokenlessDir, 'target', 'release', spec.executable)
      if (!existsSync(built)) throw new Error(`Expected built binary at ${built}`)
      rawBinaries.set(targetKey, { binaryPath: built, upstreamAsset: 'local-cargo-build' })
      continue
    }

    let archivePath
    let shaPath
    let sbomPath
    let upstreamSha256

    if (opts.prebuiltDir) {
      const candidate = join(opts.prebuiltDir, assetName)
      if (existsSync(candidate)) {
        archivePath = candidate
        if (existsSync(join(opts.prebuiltDir, shaName))) shaPath = join(opts.prebuiltDir, shaName)
        if (existsSync(join(opts.prebuiltDir, sbomName))) sbomPath = join(opts.prebuiltDir, sbomName)
      }
    }

    const cachedArchive = join(releaseCacheDir, assetName)
    const cachedSha = join(releaseCacheDir, shaName)
    if (!archivePath && existsSync(cachedArchive)) {
      if (existsSync(cachedSha)) {
        archivePath = cachedArchive
        shaPath = cachedSha
        if (existsSync(join(releaseCacheDir, sbomName))) sbomPath = join(releaseCacheDir, sbomName)
      } else if (opts.offline) {
        throw new Error(`Missing required SHA-256 checksum file ${shaName} for cached ${assetName}`)
      } else {
        log('3/10', `Cached ${assetName} is missing ${shaName}; re-downloading verified pair`)
      }
    }

    if (!archivePath) {
      if (opts.offline) {
        throw new Error(`Missing prebuilt asset ${assetName} for ${targetKey} in --offline mode`)
      }
      const baseUrl = `https://github.com/${opts.repo}/releases/download/tokenless/v${version}`
      const finalArchive = join(releaseCacheDir, assetName)
      const finalSha = join(releaseCacheDir, shaName)
      const stagingArchive = `${finalArchive}.staging.${process.pid}`
      const stagingSha = `${finalSha}.staging.${process.pid}`
      log('3/10', `Downloading ${assetName} and ${shaName}`)
      try {
        await downloadFile(`${baseUrl}/${shaName}`, stagingSha)
        await downloadFile(`${baseUrl}/${assetName}`, stagingArchive)
        const expected = parseSha256File(stagingSha)
        const actual = await sha256File(stagingArchive)
        if (actual !== expected) {
          throw new Error(`SHA-256 mismatch for ${assetName}: expected ${expected}, got ${actual}`)
        }
        // Promote checksum before archive so a crash cannot leave an unverified archive cached.
        renameSync(stagingSha, finalSha)
        renameSync(stagingArchive, finalArchive)
        upstreamSha256 = actual
      } finally {
        rmSync(stagingArchive, { force: true })
        rmSync(stagingSha, { force: true })
      }
      archivePath = finalArchive
      shaPath = finalSha
      if (!firstSbomPath) {
        try {
          sbomPath = join(releaseCacheDir, sbomName)
          await downloadFile(`${baseUrl}/${sbomName}`, sbomPath)
        } catch {
          sbomPath = undefined
        }
      }
    }

    if (!firstSbomPath && sbomPath && existsSync(sbomPath)) firstSbomPath = sbomPath

    if (!upstreamSha256) {
      if (!shaPath || !existsSync(shaPath)) {
        throw new Error(`Missing required SHA-256 checksum file ${shaName} for ${assetName}`)
      }
      const expected = parseSha256File(shaPath)
      const actual = await sha256File(archivePath)
      if (actual !== expected) {
        throw new Error(`SHA-256 mismatch for ${assetName}: expected ${expected}, got ${actual}`)
      }
      upstreamSha256 = actual
    }

    const targetExtractDir = join(extractCacheDir, targetKey)
    extractArchive(archivePath, spec.archive, targetExtractDir)
    const binaryPath = findFileRecursive(targetExtractDir, spec.executable)
    if (!binaryPath) {
      throw new Error(`Could not locate ${spec.executable} inside ${assetName}`)
    }
    if (!targetKey.startsWith('win32-')) {
      chmodSync(binaryPath, 0o755)
    }
    rawBinaries.set(targetKey, { binaryPath, upstreamAsset: assetName, upstreamSha256 })
  }
  log('3/10', `Prepared ${rawBinaries.size} platform binary(ies)`)

  // 4. Verify binary headers & host CLI/RTK version.
  let detectedRtkVersion = readPinnedRtkVersion(anolisaDir)
  for (const [targetKey, info] of rawBinaries) {
    verifyBinaryHeader(info.binaryPath, targetKey)
    if (targetKey === hostTarget) {
      const cliOut = execFileSync(info.binaryPath, ['--version'], { encoding: 'utf8', timeout: 5000 }).trim()
      const parsedCli = parseVersionOutput(cliOut)
      if (parsedCli !== version) {
        throw new Error(`Host binary --version mismatch: expected ${version}, got "${cliOut}"`)
      }
      info.versionVerifiedByExecution = true
      try {
        const rtkOut = execFileSync(info.binaryPath, ['rtk', '--version'], { encoding: 'utf8', timeout: 5000 }).trim()
        detectedRtkVersion = parseVersionOutput(rtkOut) ?? detectedRtkVersion
      } catch {
        // Keep pinned version from setup-rtk.sh if subcommand returns non-zero.
      }
    } else {
      info.versionVerifiedByExecution = false
    }
  }
  log('4/10', `Verified binary headers (host executed: ${rawBinaries.has(hostTarget)}; RTK: ${detectedRtkVersion || 'unknown'})`)

  // Prepare staging directory.
  const stageRoot = join(opts.cacheDir, 'stage')
  const stageDir = join(stageRoot, 'content')
  rmSync(stageRoot, { recursive: true, force: true })
  mkdirSync(join(stageDir, 'assets', 'bin'), { recursive: true })
  mkdirSync(join(stageDir, 'dist', 'host'), { recursive: true })

  // 5. Compress binaries and write manifest.json.
  const manifest = {
    schemaVersion: 1,
    package: PACKAGE_NAME,
    version,
    rtkVersion: detectedRtkVersion,
    builtAt: new Date().toISOString(),
    sourceRepo: opts.repo,
    adapterSource: anolisaSource.source,
    ...(anolisaSource.sha256 ? { adapterSourceSha256: anolisaSource.sha256 } : {}),
    targets: {},
  }
  for (const [targetKey, info] of rawBinaries) {
    const spec = SUPPORTED_TARGETS[targetKey]
    const relFile = `assets/bin/tokenless-${targetKey}.gz`
    const destGz = join(stageDir, relFile)
    const stats = await gzipBinary(info.binaryPath, destGz)
    manifest.targets[targetKey] = {
      platform: spec.platform,
      arch: spec.arch,
      executable: spec.executable,
      file: relFile,
      compression: 'gzip',
      binarySize: stats.binarySize,
      binarySha256: stats.binarySha256,
      compressedSize: stats.compressedSize,
      compressedSha256: stats.compressedSha256,
      upstreamAsset: info.upstreamAsset,
      upstreamSha256: info.upstreamSha256,
      upstreamVerified: Boolean(info.upstreamSha256),
      versionVerifiedByExecution: info.versionVerifiedByExecution,
    }
  }
  writeFileSync(join(stageDir, 'assets', 'manifest.json'), JSON.stringify(manifest, null, 2) + '\n')
  log('5/10', `Compressed binaries and generated assets/manifest.json`)

  // 6. Build client Web UI bundle.
  const clientBundle = bundleClient(join(PLUGIN_DIR, 'src', 'client'), PACKAGE_NAME)
  writeFileSync(join(stageDir, 'dist', 'client.js'), clientBundle, 'utf8')
  log('6/10', `Built dist/client.js (${Buffer.byteLength(clientBundle)} bytes)`)

  // 7. Assemble host files + upstream DSH adapter + package metadata.
  for (const file of HOST_FILES) {
    copyFileSync(join(PLUGIN_DIR, 'src', 'host', file), join(stageDir, 'dist', 'host', file))
  }
  const upstreamAdapterSrc = join(anolisaDir, 'src', 'tokenless', 'adapters', 'tokenless', 'dsh', 'dist', 'index.js')
  const upstreamAdapterCode = readFileSync(upstreamAdapterSrc, 'utf8')
  if (!upstreamAdapterCode.includes('resolveBinary') || !upstreamAdapterCode.includes('export function apply(ctx, config = {}, hooks = {})')) {
    throw new Error(`Upstream DSH adapter at ${upstreamAdapterSrc} does not expose the optional hooks parameter required by ${PACKAGE_NAME}`)
  }
  copyFileSync(upstreamAdapterSrc, join(stageDir, 'dist', 'host', 'upstream-adapter.js'))
  copyFileSync(join(PLUGIN_DIR, 'cordis.patch.yml'), join(stageDir, 'cordis.patch.yml'))
  for (const doc of ['README.md', 'README_zh.md']) {
    const srcDoc = join(PLUGIN_DIR, doc)
    if (existsSync(srcDoc)) copyFileSync(srcDoc, join(stageDir, doc))
  }
  const pkg = JSON.parse(readFileSync(join(PLUGIN_DIR, 'package.json'), 'utf8'))
  pkg.version = version
  delete pkg.scripts
  writeFileSync(join(stageDir, 'package.json'), JSON.stringify(pkg, null, 2) + '\n')
  log('7/10', `Assembled DSH plugin host and metadata`)

  // 8. Collect licenses and third-party notices.
  const licenseSrc = existsSync(join(anolisaDir, 'src', 'tokenless', 'LICENSE'))
    ? join(anolisaDir, 'src', 'tokenless', 'LICENSE')
    : join(anolisaDir, 'LICENSE')
  if (existsSync(licenseSrc)) copyFileSync(licenseSrc, join(stageDir, 'LICENSE'))
  const noticeSrc = join(anolisaDir, 'NOTICE')
  if (existsSync(noticeSrc)) copyFileSync(noticeSrc, join(stageDir, 'NOTICE'))
  const noticesMd = buildThirdPartyNotices({ version, rtkVersion: detectedRtkVersion, anolisaDir, sbomPath: firstSbomPath })
  writeFileSync(join(stageDir, 'THIRD_PARTY_NOTICES.md'), noticesMd, 'utf8')
  log('8/10', `Collected LICENSE, NOTICE, and THIRD_PARTY_NOTICES.md`)

  // Mirror dist/ and assets/ into PLUGIN_DIR for direct local runs/tests.
  rmSync(join(PLUGIN_DIR, 'dist'), { recursive: true, force: true })
  rmSync(join(PLUGIN_DIR, 'assets'), { recursive: true, force: true })
  execFileSync('cp', ['-a', join(stageDir, 'dist'), join(PLUGIN_DIR, 'dist')], { stdio: 'pipe' })
  execFileSync('cp', ['-a', join(stageDir, 'assets'), join(PLUGIN_DIR, 'assets')], { stdio: 'pipe' })

  // Pack distributable tarball before running full suite (so package smoke test inspects the artifact).
  const tgzName = `anolisa-dsh-tokenless-${version}.tgz`
  const outTgz = join(opts.outputDir, tgzName)
  packTarball(stageDir, outTgz)
  const tgzSha = await sha256File(outTgz)
  const tgzSize = statSync(outTgz).size
  writeFileSync(`${outTgz}.sha256`, `${tgzSha}  ${tgzName}\n`, 'utf8')

  // 9. Run automated tests.
  if (!opts.skipTests) {
    const testDir = join(PLUGIN_DIR, 'test')
    const testFiles = existsSync(testDir)
      ? readdirSync(testDir).filter((f) => f.endsWith('.test.mjs')).sort().map((f) => join(testDir, f))
      : []
    if (testFiles.length > 0) {
      log('9/10', `Running ${testFiles.length} test file(s)`)
      execFileSync(process.execPath, ['--test', ...testFiles], {
        cwd: PLUGIN_DIR,
        stdio: 'inherit',
        env: {
          ...process.env,
          TOKENLESS_BUILT_PACKAGE: outTgz,
          TOKENLESS_EXPECTED_VERSION: version,
          TOKENLESS_EXPECTED_TARGETS: targetKeys.join(','),
          ...(rawBinaries.get(hostTarget)?.binaryPath
            ? { TOKENLESS_BIN: rawBinaries.get(hostTarget).binaryPath }
            : {}),
        },
      })
    } else {
      log('9/10', 'No test files found; skipping test execution')
    }
  } else {
    log('9/10', 'Skipped tests (--skip-tests)')
  }

  // 10. Report output artifact.
  log('10/10', `Built ${outTgz} (${(tgzSize / (1024 * 1024)).toFixed(2)} MB, sha256: ${tgzSha})`)
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch((error) => {
    console.error(`Build failed: ${error instanceof Error ? error.message : String(error)}`)
    process.exit(1)
  })
}
