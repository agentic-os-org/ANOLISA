// Copyright 2026 Alibaba Cloud
// Licensed under the Apache License, Version 2.0.

import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import { findTarball, verifyPackedFiles } from './verify-packed-files.js';

function fixture(t) {
  const root = mkdtempSync(join(tmpdir(), 'tokenless-packed-files-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  return root;
}

function pack(root, files) {
  const packageDir = join(root, 'package');
  mkdirSync(packageDir, { recursive: true });
  writeFileSync(join(packageDir, 'package.json'), '{}\n');
  for (const file of files) {
    const destination = join(packageDir, file);
    mkdirSync(join(destination, '..'), { recursive: true });
    writeFileSync(destination, file);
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

test('requires exactly one tarball in each package directory', (t) => {
  const root = fixture(t);
  assert.throws(() => findTarball(root), /exactly one npm tarball/);
  writeFileSync(join(root, 'one.tgz'), '');
  writeFileSync(join(root, 'two.tgz'), '');
  assert.throws(() => findTarball(root), /exactly one npm tarball/);
});
