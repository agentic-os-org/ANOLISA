#!/usr/bin/env node

/**
 * @license
 * Copyright 2026 Alibaba Cloud
 * SPDX-License-Identifier: Apache-2.0
 */

/**
 * postinstall script for anolisa-tokenless
 *
 * Resolves the platform-specific binary package and creates launcher
 * symlinks at bin/ that delegate to the native binaries, then installs the
 * bundled Agent adapters into the user-level data directory searched by
 * the adapter hook dispatcher (run-hook.sh).
 *
 * Platform packages follow the naming convention:
 *   @anolisa/tokenless-{os}-{arch}
 *
 * Each platform package ships one native binary, bin/tokenless, which also
 * runs RTK commands as `tokenless rtk`.
 *
 * Exit codes: on a supported platform, a missing or mismatched platform package
 * or a missing or non-regular-file binary is a hard failure so `npm install` fails
 * loudly instead of leaving broken bin stubs behind. Unsupported platforms
 * are already rejected by the root package's os/cpu constraints.
 */

import {
  existsSync,
  mkdirSync,
  symlinkSync,
  unlinkSync,
  chmodSync,
  cpSync,
  copyFileSync,
  rmSync,
} from 'node:fs';
import { execSync, execFileSync } from 'node:child_process';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';
import { platform, arch, homedir } from 'node:os';
// Separate statement on purpose: the ownership marker and the verified swap
// below need these, and the import block above is edited by other changes.
import { renameSync, readFileSync, writeFileSync, statSync } from 'node:fs';

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);
const require = createRequire(import.meta.url);
const packageRoot = join(__dirname, '..');
const binDir = join(packageRoot, 'bin');

const BINARIES = ['tokenless'];

// Ownership marker inside the shared adapter directory. Content cannot prove
// ownership — every copy of the same release is byte-identical — so whoever
// places the tree stamps it with who placed it, and a foreign reinstall removes
// the stamp along with the tree it replaces.
const OWNER_MARKER_FILE = '.tokenless-owner';
const NPM_OWNER_PREFIX = 'npm:';
// Written by src/tokenless/scripts/install.sh, which runs this postinstall and
// then claims the tree for its receipt. Same family, so it is replaceable here.
const CURL_OWNER_PREFIX = 'curl-installer:';
// Env escape hatch for a user who really does want this package to take the
// shared directory over.
const FORCE_ADAPTERS_ENV = 'ANOLISA_TOKENLESS_FORCE_ADAPTERS';

// Map Node.js platform/arch to package names
const PLATFORM_MAP = {
  'win32-x64': '@anolisa/tokenless-win32-x64',
  'linux-x64': '@anolisa/tokenless-linux-x64',
  'linux-arm64': '@anolisa/tokenless-linux-arm64',
  'darwin-x64': '@anolisa/tokenless-darwin-x64',
  'darwin-arm64': '@anolisa/tokenless-darwin-arm64',
};

function resolvePackageDir(pkgName) {
  // Resolve platform package using createRequire (compatible with Node 16+)
  try {
    const resolved = require.resolve(`${pkgName}/package.json`);
    return dirname(resolved);
  } catch {
    // Fallback: walk up to find node_modules
    let current = packageRoot;
    while (current !== dirname(current)) {
      const candidate = join(current, 'node_modules', ...pkgName.split('/'));
      if (existsSync(candidate)) {
        return candidate;
      }
      current = dirname(current);
    }
  }
  return null;
}

function isMusl() {
  // The platform packages declare libc=glibc, but npm CLI versions prior to
  // ~8.3 (e.g. 8.19.4) do not check the libc field in checkPlatform. On a
  // musl-based distribution such as Alpine, the linux-x64 package will still
  // be installed and its glibc-linked ELF will not run. Detect this at
  // postinstall time and fail with a clear message instead of leaving broken
  // bin stubs.
  if (platform() !== 'linux') return false;
  try {
    const out = execSync('ldd --version 2>&1 || true', {
      encoding: 'utf-8',
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    return /\bmusl\b/i.test(out);
  } catch {
    return false;
  }
}

/**
 * The contract anolisa writes next to the adapter resources when it installs or
 * adopts a component: {datadir}/components/<component>/component.toml, where in
 * user mode {datadir} is the parent of the adapters directory (~/.local/share/
 * anolisa). Its presence means the tree in `dest` belongs to a managed component
 * installation, not to this package.
 */
function anolisaComponentContract(destParent) {
  const dataDir = dirname(destParent);
  const contract = join(dataDir, 'components', 'tokenless', 'component.toml');
  return existsSync(contract) ? contract : null;
}

function readOwnerMarker(dest) {
  try {
    return readFileSync(join(dest, OWNER_MARKER_FILE), 'utf8').split('\n')[0].trim();
  } catch {
    return '';
  }
}

function writeOwnerMarker(dest, pkgVersion) {
  try {
    writeFileSync(join(dest, OWNER_MARKER_FILE), `${NPM_OWNER_PREFIX}anolisa-tokenless@${pkgVersion}\n`);
  } catch {
    // The tree is usable without the marker; the next run then treats it as
    // unowned rather than failing the install over a bookkeeping file.
  }
}

/**
 * Returns a human-readable description of the installation that owns `dest`, or
 * null when this package may replace it.
 *
 * Ownership has to be *proven*, not assumed: only a marker this package or the
 * standalone curl installer wrote says the tree is ours to refresh. An unmarked
 * directory is a copy left by an older release, a manual copy, or another tool —
 * nothing about its content identifies who put it there, and replacing it would
 * delete resources that a component record and every framework registration
 * (hook entries, plugin directories, symlinks) still point at. Treating "no
 * marker" as replaceable is what let a plain `npm install -g` destroy them.
 */
function foreignAdapterOwner(dest, destParent) {
  if (!existsSync(dest)) return null;
  const contract = anolisaComponentContract(destParent);
  if (contract) return `an anolisa component installation (${contract})`;
  const marker = readOwnerMarker(dest);
  if (!marker) return 'an installation that left no ownership marker';
  if (!marker.startsWith(NPM_OWNER_PREFIX) && !marker.startsWith(CURL_OWNER_PREFIX)) {
    return `another installation (owner marker '${marker}')`;
  }
  return null;
}

/**
 * Returns why `path` cannot be linked as a native launcher target, or null when
 * it is a regular file. statSync follows symlinks, so a payload shipped as a
 * symlink to a regular file is accepted and a dangling one is "not found".
 * Missing paths, unreadable parent directories and symlink loops all land in
 * the catch.
 */
function nativePayloadProblem(path) {
  try {
    return statSync(path).isFile() ? null : 'is not a regular file';
  } catch {
    return 'not found';
  }
}

function removeLauncher(linkPath) {
  // Unlink the entry itself: existsSync follows dangling symlinks.
  try {
    unlinkSync(linkPath);
  } catch (err) {
    if (err.code !== 'ENOENT') throw err;
  }
}

function main() {
  const key = `${platform()}-${arch()}`;
  const pkgName = PLATFORM_MAP[key];

  if (!pkgName) {
    console.warn(
      `anolisa-tokenless: No prebuilt binary available for ${platform()}-${arch()}.`,
    );
    console.warn('You can build from source: https://github.com/alibaba/anolisa/tree/main/src/tokenless');
    process.exit(0);
  }

  if (isMusl()) {
    console.error(
      'anolisa-tokenless: musl-based Linux distributions (e.g. Alpine) are not supported by the prebuilt binaries.',
    );
    console.error(
      'Build from source for your libc: https://github.com/alibaba/anolisa/tree/main/src/tokenless',
    );
    process.exit(1);
  }

  const pkgDir = resolvePackageDir(pkgName);

  if (!pkgDir || !existsSync(pkgDir)) {
    console.error(
      `anolisa-tokenless: Platform package ${pkgName} not found.`,
    );
    console.error(
      'This usually means optionalDependencies were skipped during install.',
    );
    console.error(
      'Try: npm install --include=optional  or  check npm install logs for details.',
    );
    console.error(
      'You can also build from source: https://github.com/alibaba/anolisa/tree/main/src/tokenless',
    );
    // The platform is supported, so the platform package is effectively a
    // required dependency — fail the install instead of leaving bin stubs.
    process.exit(1);
  }

  // If npm omitted the optional dependency, resolution can still find an
  // unrelated release in an ancestor's node_modules. The packager pins each
  // platform package to an exact version, including for hoisted installs.
  const expectedVersion = require('../package.json').optionalDependencies?.[pkgName];
  if (expectedVersion) {
    const actualVersion = readPackageVersion(pkgDir);
    if (actualVersion !== expectedVersion) {
      console.error(
        `anolisa-tokenless: Found ${pkgName}@${actualVersion}, expected ${expectedVersion}.`,
      );
      console.error('Try: npm install --include=optional');
      process.exit(1);
    }
  }

  // Ensure bin/ directory exists
  if (!existsSync(binDir)) {
    mkdirSync(binDir, { recursive: true });
  }
  if (platform() === 'win32') {
    // Node 16.7 cannot load extensionless ESM entries; preserve the existing npm bin paths.
    writeFileSync(join(binDir, 'package.json'), '{"type":"commonjs"}\n');
  }

  const missing = [];
  for (const binary of BINARIES) {
    const nativeBinary = join(pkgDir, 'bin', binary + (platform() === 'win32' ? '.exe' : ''));
    const linkPath = join(binDir, binary);
    const problem = nativePayloadProblem(nativeBinary);
    if (problem) {
      // "not found" is kept for a missing payload: install logs are grepped for it.
      console.error(`anolisa-tokenless: Binary ${binary} ${problem} in ${pkgName}: ${nativeBinary}`);
      missing.push(binary);
      // Cleanup must not hide the payload error or skip the final summary.
      const stalePaths = [linkPath];
      if (platform() === 'win32') stalePaths.push(join(binDir, `${binary}.exe`));
      for (const stalePath of stalePaths) {
        try {
          removeLauncher(stalePath);
        } catch (err) {
          console.warn(`anolisa-tokenless: Could not remove stale launcher ${stalePath}: ${err.message}`);
        }
      }
      continue;
    }

    removeLauncher(linkPath);

    if (platform() === 'win32') {
      copyFileSync(nativeBinary, join(binDir, `${binary}.exe`));
      writeFileSync(linkPath, `#!/usr/bin/env node
const { spawnSync } = require('node:child_process');
const { join } = require('node:path');
const result = spawnSync(join(__dirname, '${binary}.exe'), process.argv.slice(2), { stdio: 'inherit' });
if (result.error) { console.error(result.error.message); process.exit(1); }
process.exit(result.status ?? 1);
`);
    } else {
      symlinkSync(nativeBinary, linkPath);
      chmodSync(linkPath, 0o755);
    }
  }

  if (missing.length > 0) {
    console.error(
      `anolisa-tokenless: Incomplete platform package ${pkgName} — missing or unusable: ${missing.join(', ')}. Failing install.`,
    );
    process.exit(1);
  }

  console.log(`anolisa-tokenless: Linked ${BINARIES.join(', ')} for ${platform()}-${arch()}`);

  installAdapters();
}

/**
 * Enable the Claude Code adapter by running its install helper against the
 * user-level adapter tree. The helper is idempotent and exits cleanly when
 * the `claude` CLI is not present, so this is safe to run on every install.
 *
 * Fail-open: if enabling fails (e.g. the claude CLI is present but plugin
 * validation fails), warn the user and leave the adapter files in place so
 * they can retry manually.
 */
function enableClaudeAdapter(adapterDir) {
  const installScript = join(adapterDir, 'claude-code', 'scripts', 'install.sh');
  if (!existsSync(installScript)) {
    return;
  }

  const claudeBin = process.env.CLAUDE_BIN || 'claude';
  try {
    const out = execFileSync('bash', [installScript], {
      env: { ...process.env, CLAUDE_BIN: claudeBin },
      stdio: 'pipe',
    }).toString();
    // install.sh exits 0 but prints a "skipping" line when claude CLI is absent.
    if (out.includes('skipping plugin installation')) {
      console.log(
        `anolisa-tokenless: claude-code adapter skipped (${claudeBin} not found)`,
      );
      console.log(
        `anolisa-tokenless: Install Claude Code, then run: bash ${installScript}`,
      );
    } else {
      console.log(`anolisa-tokenless: Enabled claude-code adapter (CLAUDE_BIN=${claudeBin})`);
    }
  } catch (err) {
    console.warn(
      `anolisa-tokenless: Could not enable claude-code adapter: ${err.message}`,
    );
    console.warn(
      `anolisa-tokenless: Prerequisite: the claude CLI must be installed and reachable` +
      ` (CLAUDE_BIN=${claudeBin}).`,
    );
    console.warn('anolisa-tokenless: Once the prerequisite is met, re-enable with:');
    console.warn(`  bash ${installScript}`);
  }
}

/**
 * Reconcile the OpenCode plugin registration after the shared adapter tree has
 * been replaced in place.
 *
 * The registration is a symlink into that tree, so an upgrade swaps the module
 * an already-registered host loads without touching the link. OpenCode
 * 1.0.0-1.3.3 call every module export as a plugin function and cannot
 * initialize the object default export OpenCode 2 requires, so the installer
 * clears a registration made while those releases were still supported.
 *
 * It runs in reconcile-only mode (ANOLISA_ADAPTER_RECONCILE=1): it must never
 * register a host the user did not enable, which is why this is not a call to
 * the plain installer. Fail-open like enableClaudeAdapter — this is
 * supplementary to installing the package, so a failure warns and leaves the
 * adapter files in place for a manual retry.
 */
function reconcileOpenCodeAdapter(adapterDir) {
  const installScript = join(adapterDir, 'opencode', 'scripts', 'install.sh');
  if (!existsSync(installScript)) {
    return;
  }

  try {
    const out = execFileSync('bash', [installScript], {
      env: { ...process.env, ANOLISA_ADAPTER_RECONCILE: '1' },
      stdio: 'pipe',
    }).toString();
    // Only a removal is worth reporting: every other outcome is a no-op for a
    // host that either is supported or never had Tokenless registered.
    if (out.includes('removed the now-unsupported registration')) {
      console.log(
        'anolisa-tokenless: removed the OpenCode plugin registration left for an ' +
        'unsupported host (OpenCode 1.3.4 or newer is required)',
      );
    }
    // The installer exits 0 after a removal it could not finish receipt-wise and
    // reports that on stdout, because this call site consumes stdout only. An
    // npm install has no other channel to tell the user a claim is left behind.
    if (out.includes('partial cleanup')) {
      console.warn(
        'anolisa-tokenless: the OpenCode plugin link was removed for an unsupported host,',
      );
      console.warn(
        'anolisa-tokenless: but an ANOLISA receipt may still claim it. Reconcile with:',
      );
      console.warn('anolisa-tokenless:   anolisa adapter disable tokenless opencode');
    }
  } catch (err) {
    console.warn(
      `anolisa-tokenless: Could not reconcile the opencode adapter registration: ${err.message}`,
    );
    console.warn(`anolisa-tokenless: Re-run it manually with: bash ${installScript}`);
  }
}

/**
 * Install the bundled Agent adapters (hook scripts and install helpers —
 * plain bash/python, OS independent) into the user-level data directory that
 * the hook dispatcher (common/hooks/run-hook.sh) already searches:
 *   ~/.local/share/anolisa/adapters/tokenless
 *
 * That directory is shared. Replacing a tree another installation put there
 * would leave its component record and every framework registration (hook
 * entries, plugin directories, symlinks) pointing at resources it no longer has,
 * and nothing about the new copy identifies the owner that was overwritten. So
 * identify the current owner first and preserve a foreign one.
 *
 * Fail-open: adapter installation is supplementary — a failure here warns
 * but never fails the npm install, and the files remain available inside
 * the package under adapters/.
 */
function installAdapters() {
  const adaptersSrc = join(packageRoot, 'adapters', 'tokenless');
  if (!existsSync(adaptersSrc)) return;

  const destParent = join(homedir(), '.local', 'share', 'anolisa', 'adapters');
  const dest = join(destParent, 'tokenless');

  const foreignOwner = foreignAdapterOwner(dest, destParent);
  if (foreignOwner && process.env[FORCE_ADAPTERS_ENV] !== '1') {
    console.warn(`anolisa-tokenless: ${dest} belongs to ${foreignOwner}.`);
    console.warn('anolisa-tokenless: Keeping it unchanged. Replacing it would leave that');
    console.warn("anolisa-tokenless: installation's component record and its framework");
    console.warn('anolisa-tokenless: registrations pointing at resources it no longer has.');
    console.log(`anolisa-tokenless: The adapter resources this package ships are at ${adaptersSrc}`);
    console.log(`anolisa-tokenless: Set ${FORCE_ADAPTERS_ENV}=1 to replace them anyway.`);
    return;
  }
  if (foreignOwner) {
    console.warn(`anolisa-tokenless: ${FORCE_ADAPTERS_ENV}=1 — replacing ${dest},`);
    console.warn(`anolisa-tokenless: which belonged to ${foreignOwner}.`);
  }

  // Swap, do not overwrite. Deleting the existing tree first means a cpSync that
  // fails half way — ENOSPC on an upgrade is the realistic case — leaves the
  // shared directory empty or partial while every framework registration still
  // points into it, and the install itself reports success. Copy into a unique
  // sibling first and only move the old tree out of the way once the new one is
  // complete.
  //
  // The sibling names carry a per-run stamp: a fixed name would collide with
  // whatever a previous failed run left behind, and copying into an existing
  // directory nests the payload one level down instead of failing.
  const stamp = `${process.pid}-${Date.now()}`;
  const staged = `${dest}.tokenless-new-${stamp}`;
  const previous = `${dest}.tokenless-old-${stamp}`;
  let movedAside = false;
  try {
    mkdirSync(destParent, { recursive: true });
    rmSync(staged, { recursive: true, force: true });
    cpSync(adaptersSrc, staged, { recursive: true });
    writeOwnerMarker(staged, readPackageVersion());
    if (existsSync(dest)) {
      rmSync(previous, { recursive: true, force: true });
      renameSync(dest, previous);
      movedAside = true;
    }
    try {
      renameSync(staged, dest);
    } catch (err) {
      // Put the old tree back before reporting anything: a rename between
      // siblings cannot fail for lack of space, but it can for permissions, and
      // an empty shared directory is worse than a stale one.
      if (movedAside) renameSync(previous, dest);
      movedAside = false;
      throw err;
    }
    if (movedAside) rmSync(previous, { recursive: true, force: true });
    console.log(`anolisa-tokenless: Installed Agent adapters to ${dest}`);
    if (platform() !== 'win32') enableClaudeAdapter(dest);
    else console.log('anolisa-tokenless: Windows supports the QwenWork adapter; Claude auto-enable is skipped.');
    reconcileOpenCodeAdapter(dest);
  } catch (err) {
    try {
      rmSync(staged, { recursive: true, force: true });
    } catch (cleanupError) {
      console.warn(`anolisa-tokenless: Could not remove staged adapters at ${staged}: ${cleanupError.message}`);
    }
    console.warn(`anolisa-tokenless: Could not install adapters to ${dest}: ${err.message}`);
    if (existsSync(dest)) {
      console.warn(`anolisa-tokenless: The adapter resources already in ${dest} were left in place.`);
    } else if (existsSync(previous)) {
      console.warn(`anolisa-tokenless: The previous adapter resources are kept at ${previous};`);
      console.warn(`anolisa-tokenless: move them back with: mv ${previous} ${dest}`);
    }
    console.warn(`anolisa-tokenless: Adapter files remain available at ${adaptersSrc}`);
  }
}

function readPackageVersion(dir = packageRoot) {
  try {
    return JSON.parse(readFileSync(join(dir, 'package.json'), 'utf8')).version || 'unknown';
  } catch {
    return 'unknown';
  }
}

main();
