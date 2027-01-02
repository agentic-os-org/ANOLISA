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
  readFileSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { platform, tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const npmRoot = fileURLToPath(new URL('..', import.meta.url));
const root = mkdtempSync(join(tmpdir(), 'anolisa-npm-args-'));
try {
  // The packager locates dist relative to its own file, regardless of cwd.
  const npm = join(root, 'npm');
  const scripts = join(npm, 'scripts');
  mkdirSync(scripts, { recursive: true });
  copyFileSync(join(dirname(npmRoot), 'Cargo.toml'), join(root, 'Cargo.toml'));
  copyFileSync(join(npmRoot, 'package.json'), join(npm, 'package.json'));
  for (const file of ['package-npm.js', 'platforms.js', 'contracts.js']) {
    copyFileSync(join(npmRoot, 'scripts', file), join(scripts, file));
  }

  const artifact = join(npm, 'dist', 'previous.tgz');
  mkdirSync(dirname(artifact));
  writeFileSync(artifact, 'previous build');
  const other = platform() === 'linux' ? 'darwin-x64' : 'linux-x64';
  for (const [args, error] of [
    [['--target', 'unknown'], /Unknown target/],
    [['--target', 'x64'], /ambiguous/],
    [['--target', other], /Cannot build/],
    [['--target'], /Usage/],
    [['--target', ''], /Usage/],
    [['--all', '--target', 'linux-x64'], /Usage/],
    [['--target', 'linux-x64', '--target', 'linux-arm64'], /Usage/],
    [['--validate', '--all'], /Usage/],
    [['--al'], /Usage/],
  ]) {
    const result = spawnSync(
      process.execPath,
      [join(scripts, 'package-npm.js'), ...args],
      {
        cwd: root,
        env: { ...process.env, PATH: scripts },
        encoding: 'utf8',
        timeout: 5000,
      },
    );
    assert.ifError(result.error);
    assert.equal(result.status, 1, result.stderr);
    assert.match(result.stderr, error);
    assert.ok(existsSync(artifact), `dist removed for ${args.join(' ')}`);
    assert.equal(readFileSync(artifact, 'utf8'), 'previous build');
  }
  console.log('ok - invalid packaging arguments preserve existing artifacts');
} finally {
  rmSync(root, { recursive: true, force: true });
}
