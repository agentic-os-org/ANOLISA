/**
 * @license
 * Copyright 2026 Alibaba Cloud
 * SPDX-License-Identifier: Apache-2.0
 */

/** Verify the published native payload contains the executable's sibling registry. */
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import {
  chmodSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { tmpdir, platform, arch } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { COMPONENT_CONTRACTS, copyIntegrationContracts } from '../scripts/contracts.js';
import { packagePlatform } from '../scripts/package-npm.js';
import { targetForSelector } from '../scripts/platforms.js';

const npmRoot = fileURLToPath(new URL('..', import.meta.url));
const root = mkdtempSync(join(tmpdir(), 'anolisa-npm-contracts-'));
try {
  const binaries = join(root, 'binaries');
  mkdirSync(binaries);
  for (const name of ['anolisa', 'anolisa-telemetry']) {
    writeFileSync(join(binaries, name), '#!/bin/sh\nexit 0\n');
    chmodSync(join(binaries, name), 0o755);
  }
  process.env.npm_config_cache = join(root, 'cache');
  process.env.npm_config_offline = 'true';
  const payload = packagePlatform(
    targetForSelector(`${platform()}-${arch()}`),
    join(binaries, 'anolisa'),
    join(root, 'dist'),
  );
  const packed = spawnSync('npm', ['pack', '--json', '--dry-run', '--ignore-scripts'], {
    cwd: payload,
    encoding: 'utf8',
    timeout: 30000,
    env: {
      ...process.env,
      npm_config_cache: join(root, 'cache'),
      npm_config_offline: 'true',
    },
  });
  assert.ifError(packed.error);
  assert.equal(packed.status, 0, packed.stderr);
  const inventory = JSON.parse(packed.stdout)[0].files;
  for (const name of ['anolisa', 'anolisa-telemetry']) {
    assert.equal(inventory.find((file) => file.path === `bin/${name}`).mode & 0o777, 0o755);
  }
  const files = inventory.map((file) => file.path).sort();
  assert.deepEqual(files, [
    'bin/anolisa',
    'bin/anolisa-telemetry',
    'package.json',
    ...COMPONENT_CONTRACTS.map(
      (component) => `share/anolisa/components/${component}/component.toml`,
    ),
  ].sort());
  for (const component of COMPONENT_CONTRACTS) {
    assert.equal(
      readFileSync(join(payload, 'share', 'anolisa', 'components', component, 'component.toml'), 'utf8'),
      readFileSync(join(dirname(npmRoot), 'manifests', 'components', component, 'component.toml'), 'utf8'),
    );
  }
  assert.throws(
    () => copyIntegrationContracts(join(root, 'missing-source'), join(root, 'missing-output')),
    /Distribution integration contract missing/,
  );
  console.log('ok - native npm package includes the complete sibling integration registry');
} finally {
  rmSync(root, { recursive: true, force: true });
}
