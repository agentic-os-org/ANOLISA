import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {copyFile, mkdir, mkdtemp, rm, writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import test from 'node:test';

async function checkFixture(t, pages) {
  const root = await mkdtemp(path.join(tmpdir(), 'anolisa-link-check-'));
  t.after(() => rm(root, {recursive: true, force: true}));
  const scripts = path.join(root, 'scripts');
  const build = path.join(root, 'build');
  await mkdir(scripts);
  await mkdir(build);
  for (const name of ['check-links.mjs', 'lib.mjs']) {
    await copyFile(new URL(name, import.meta.url), path.join(scripts, name));
  }
  for (const [name, html] of Object.entries(pages)) {
    await writeFile(path.join(build, name), html, 'utf8');
  }
  return spawnSync(process.execPath, [path.join(scripts, 'check-links.mjs')], {
    encoding: 'utf8',
    env: {...process.env, BASE_URL: '/', SITE_URL: 'https://agentic-os.sh'},
  });
}

test('static fragment checks reject data-id on the current and linked page', async (t) => {
  const result = await checkFixture(t, {
    'index.html': '<a href="#local">Local</a><div data-id="local"></div>'
      + '<a href="other.html#remote">Other</a>',
    'other.html': '<div data-id="remote"></div>',
  });
  assert.equal(result.status, 1, result.stderr || result.stdout);
  assert.match(result.stderr, /missing fragment #local/);
  assert.match(result.stderr, /missing fragment other\.html#remote/);
});

test('static fragment checks accept actual IDs on the current and linked page', async (t) => {
  const result = await checkFixture(t, {
    'index.html': '<a href="#local">Local</a><div id="local"></div>'
      + '<a href="other.html#remote">Other</a>',
    'other.html': '<div id="remote"></div>',
  });
  assert.equal(result.status, 0, result.stderr || result.stdout);
});
