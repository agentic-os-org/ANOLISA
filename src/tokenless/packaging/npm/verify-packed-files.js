// Copyright 2026 Alibaba Cloud
// Licensed under the Apache License, Version 2.0.
/** Verify the final npm tarball, not only the staging directory. */

import { execFileSync } from 'node:child_process';
import { readdirSync } from 'node:fs';
import { join } from 'node:path';

export function findTarball(packageDir) {
  const tarballs = readdirSync(packageDir).filter((name) => name.endsWith('.tgz'));
  if (tarballs.length !== 1) {
    throw new Error(`${packageDir} must contain exactly one npm tarball`);
  }
  return join(packageDir, tarballs[0]);
}

export function verifyPackedFiles(tarball, requiredFiles, label = tarball) {
  const entries = new Set(
    execFileSync('tar', ['-tzf', tarball], { encoding: 'utf8' })
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean),
  );
  const missing = requiredFiles.filter((file) => !entries.has(`package/${file}`));
  if (missing.length > 0) {
    throw new Error(`${label} is missing required packed files: ${missing.join(', ')}`);
  }
}
