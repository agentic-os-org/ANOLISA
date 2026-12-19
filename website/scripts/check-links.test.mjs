import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {mkdir, mkdtemp, rm, writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {fileURLToPath} from 'node:url';

const checker = fileURLToPath(new URL('./check-links.mjs', import.meta.url));

function runCheck(buildDir) {
  try {
    const stdout = execFileSync(process.execPath, [checker], {
      env: {
        ...process.env,
        CHECK_LINKS_BUILD_DIR: buildDir,
        SITE_URL: 'https://example.test',
        BASE_URL: '/',
      },
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    return {status: 0, stdout, stderr: ''};
  } catch (error) {
    return {status: error.status ?? 1, stdout: error.stdout ?? '', stderr: error.stderr ?? ''};
  }
}

async function fixture(t, files) {
  const buildDir = await mkdtemp(path.join(tmpdir(), 'check-links-'));
  t.after(() => rm(buildDir, {recursive: true, force: true}));
  for (const [relative, content] of Object.entries(files)) {
    const target = path.join(buildDir, relative);
    await mkdir(path.dirname(target), {recursive: true});
    await writeFile(target, `<!doctype html><html><body>${content}</body></html>\n`);
  }
  return buildDir;
}

test('a fragment must match a real DOM id, not an attribute suffix', async (t) => {
  const buildDir = await fixture(t, {
    'index.html': '<a href="/docs/other.html#intro">Intro</a>',
    'docs/other.html': '<div data-id="intro">not an anchor</div>',
  });
  const result = runCheck(buildDir);
  assert.equal(result.status, 1, result.stdout);
  assert.match(result.stderr, /missing fragment \/docs\/other\.html#intro/);
  assert.doesNotMatch(result.stderr, /broken link/);
});

test('fragments that name real ids pass', async (t) => {
  const buildDir = await fixture(t, {
    'index.html': '<h2 id="usage">Usage</h2><a href="#usage">Usage</a>'
      + '<a href="/docs/other.html#intro">Intro</a>',
    'docs/other.html': '<h2 id="intro">Intro</h2>',
  });
  const result = runCheck(buildDir);
  assert.equal(result.status, 0, result.stderr);
});

test('protocol-relative URLs leave the site instead of resolving to a local asset', async (t) => {
  const buildDir = await fixture(t, {
    'index.html': '<a href="//cdn.example.test/lib.js">CDN</a>'
      + '<a href="https://cdn.example.test/lib.js">CDN</a>',
  });
  const result = runCheck(buildDir);
  assert.equal(result.status, 0, result.stderr);
});
