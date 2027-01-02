/**
 * @license
 * Copyright 2026 Alibaba Cloud
 * SPDX-License-Identifier: Apache-2.0
 */

import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { chmodSync, mkdtempSync, mkdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import test from 'node:test';

import { findTarball, verifyPackedFiles } from './verify-packed-files.js';

function fixture(t) {
  const root = mkdtempSync(join(tmpdir(), 'tokenless-packed-files-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  return root;
}

function pack(root, files, executableFiles = []) {
  const packageDir = join(root, 'package');
  mkdirSync(packageDir, { recursive: true });
  writeFileSync(join(packageDir, 'package.json'), '{}\n');
  for (const file of files) {
    const destination = join(packageDir, file);
    mkdirSync(dirname(destination), { recursive: true });
    writeFileSync(destination, file);
    if (executableFiles.includes(file)) chmodSync(destination, 0o755);
  }
  const tarball = join(root, 'package.tgz');
  execFileSync('tar', ['-czf', tarball, '-C', root, 'package']);
  return tarball;
}

test('accepts a tarball containing every required packed file', (t) => {
  const tarball = pack(fixture(t), ['bin/tokenless', 'scripts/postinstall.js']);
  verifyPackedFiles(tarball, ['bin/tokenless', 'scripts/postinstall.js']);
});

test('rejects a platform tarball without its executable', (t) => {
  const tarball = pack(fixture(t), []);
  assert.throws(
    () => verifyPackedFiles(tarball, ['bin/tokenless.exe'], 'platform package'),
    /platform package is missing required packed files: bin\/tokenless\.exe/,
  );
});

test('rejects a root tarball without its install script', (t) => {
  const tarball = pack(fixture(t), ['bin/tokenless']);
  assert.throws(
    () => verifyPackedFiles(tarball, ['bin/tokenless', 'scripts/postinstall.js'], 'root package'),
    /root package is missing required packed files: scripts\/postinstall\.js/,
  );
});

test('rejects a packed executable without its execute bit', (t) => {
  const tarball = pack(fixture(t), ['bin/tokenless']);
  assert.throws(
    () => verifyPackedFiles(tarball, ['bin/tokenless'], 'platform package', ['bin/tokenless']),
    /platform package has non-executable packed files: bin\/tokenless/,
  );
});

test('accepts a packed executable with its execute bit', (t) => {
  const tarball = pack(fixture(t), ['bin/tokenless'], ['bin/tokenless']);
  verifyPackedFiles(tarball, ['bin/tokenless'], 'platform package', ['bin/tokenless']);
});

test('accepts non-executable entries when the host cannot enforce POSIX modes', (t) => {
  const tarball = pack(fixture(t), ['bin/tokenless']);
  verifyPackedFiles(tarball, ['bin/tokenless'], 'Windows-host package', []);
});

test('includes the package label when tar cannot read the archive', (t) => {
  const root = fixture(t);
  const tarball = join(root, 'broken.tgz');
  writeFileSync(tarball, 'not a gzip archive');
  assert.throws(
    () => verifyPackedFiles(tarball, ['bin/tokenless'], 'broken package'),
    /cannot inspect broken package:/,
  );
});

test('finds the only tarball and ignores other package files', (t) => {
  const root = fixture(t);
  writeFileSync(join(root, 'package.json'), '{}');
  mkdirSync(join(root, 'bin'));
  const tarball = pack(root, ['bin/tokenless']);
  assert.equal(findTarball(root), tarball);
});

test('requires exactly one tarball in each package directory', (t) => {
  const root = fixture(t);
  assert.throws(() => findTarball(root), /exactly one npm tarball/);
  writeFileSync(join(root, 'one.tgz'), '');
  writeFileSync(join(root, 'two.tgz'), '');
  assert.throws(() => findTarball(root), /exactly one npm tarball/);
});
