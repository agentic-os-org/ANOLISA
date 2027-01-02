/**
 * @license
 * Copyright 2026 Alibaba Cloud
 * SPDX-License-Identifier: Apache-2.0
 */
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

export function verifyPackedFiles(tarball, requiredFiles, label = tarball, executableFiles = []) {
  let listing;
  try {
    listing = execFileSync('tar', ['-tzvf', tarball], { encoding: 'utf8' });
  } catch (error) {
    if (error.code === 'ENOENT') {
      throw new Error(`cannot inspect ${label}: tar is not installed`);
    }
    throw new Error(`cannot inspect ${label}: ${error.message}`);
  }
  const entries = new Map();
  for (const line of listing.split('\n')) {
    const fields = line.trim().split(/\s+/);
    if (fields.length >= 2) entries.set(fields.at(-1), fields[0]);
  }
  const missing = requiredFiles.filter((file) => !entries.has(`package/${file}`));
  if (missing.length > 0) {
    throw new Error(`${label} is missing required packed files: ${missing.join(', ')}`);
  }
  const notExecutable = executableFiles.filter((file) => {
    const mode = entries.get(`package/${file}`);
    return mode?.[0] !== '-' || mode[3] !== 'x';
  });
  if (notExecutable.length > 0) {
    throw new Error(`${label} has non-executable packed files: ${notExecutable.join(', ')}`);
  }
}
