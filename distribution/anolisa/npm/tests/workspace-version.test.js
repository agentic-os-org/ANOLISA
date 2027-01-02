/**
 * @license
 * Copyright 2026 Alibaba Cloud
 * SPDX-License-Identifier: Apache-2.0
 */

import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import {
  copyFileSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { TARGETS } from '../scripts/platforms.js';

const root = mkdtempSync(join(tmpdir(), 'anolisa-npm-version-'));

function validate(manifest) {
  writeFileSync(join(root, 'Cargo.toml'), manifest);
  const result = spawnSync(
    process.execPath,
    ['npm/scripts/package-npm.js', '--validate'],
    { cwd: root, encoding: 'utf8', timeout: 5000 },
  );
  assert.ifError(result.error);
  assert.equal(existsSync(join(root, 'npm', 'dist')), false);
  return result;
}

try {
  for (const file of [
    'package.json',
    'scripts/package-npm.js',
    'scripts/platforms.js',
    'scripts/contracts.js',
    ...TARGETS.map((target) => `platforms/${target.pkg_suffix}/package.json`),
  ]) {
    const destination = join(root, 'npm', file);
    mkdirSync(dirname(destination), { recursive: true });
    copyFileSync(new URL(`../${file}`, import.meta.url), destination);
  }

  const dependency = `[workspace.dependencies.rpmrepo_metadata]
version = "0.7.0"
default-features = false
`;
  for (const manifest of [
    `${dependency}
# CLI release
  [workspace.package] # shared by all crates
  rust-version = "1.93"
  # version = "9.9.9"

  version = "1.2.3" # release
`,
    "[workspace.package]\r\nversion = '1.2.3'\r\n",
  ]) {
    const result = validate(manifest);
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stdout, /\(v1\.2\.3\)/);
  }

  const missing = validate(`[workspace.package]
rust-version = "1.93"
# version = "9.9.9"
${dependency}`);
  assert.equal(missing.status, 1, missing.stdout);
  assert.match(missing.stderr, /workspace\.package\.version/);
  console.log('ok - npm validation reads only workspace.package.version');
} finally {
  rmSync(root, { recursive: true, force: true });
}
