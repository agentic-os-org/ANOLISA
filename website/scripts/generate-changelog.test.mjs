import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {copyFile, mkdir, mkdtemp, readFile, realpath, rm, writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {fileURLToPath} from 'node:url';

const scriptsDir = path.dirname(fileURLToPath(import.meta.url));

// Records every directory the generator lists, including reads made by lib.mjs.
const readdirTracer = `
import fs from 'node:fs/promises';
import {appendFileSync} from 'node:fs';
import {syncBuiltinESMExports} from 'node:module';
const readdir = fs.readdir.bind(fs);
fs.readdir = (directory, ...rest) => {
  appendFileSync(process.env.READDIR_LOG, String(directory) + '\\n');
  return readdir(directory, ...rest);
};
syncBuiltinESMExports();
`;

test('reads changelogs only from component roots', async (t) => {
  // The generator resolves its own path, so compare against the real temp path.
  const root = await realpath(await mkdtemp(path.join(tmpdir(), 'generate-changelog-test-')));
  t.after(() => rm(root, {recursive: true, force: true}));
  const files = {
    'CHANGELOG.md': '# Root\n',
    'CHANGELOG_zh.md': '# 根目录\n',
    'src/CHANGELOG.md': 'Source root changelog must be excluded.\n',
    'src/beta/CHANGELOG.md': '# Beta\n',
    'src/beta/CHANGELOG_zh.md': '# Beta 中文\n',
    'src/alpha/CHANGELOG.md': '# Alpha\n',
    'src/alpha/target/debug/build/dep/CHANGELOG.md': 'Build output must be excluded.\n',
    'src/alpha/node_modules/pkg/CHANGELOG.md': 'Dependency changelog must be excluded.\n',
    'src/delta/CHANGELOG.md/README.md': 'A directory named CHANGELOG.md is not a changelog.\n',
    'distribution/gamma/CHANGELOG.md': '# Gamma\n',
    'distribution/gamma/CHANGELOG_zh.md': '# Gamma 中文\n',
  };
  for (const [relativePath, content] of Object.entries(files)) {
    const target = path.join(root, relativePath);
    await mkdir(path.dirname(target), {recursive: true});
    await writeFile(target, content);
  }
  await mkdir(path.join(root, 'website/scripts'), {recursive: true});
  for (const name of ['generate-changelog.mjs', 'lib.mjs']) {
    await copyFile(path.join(scriptsDir, name), path.join(root, 'website/scripts', name));
  }

  const log = path.join(root, 'readdir.log');
  await writeFile(log, '');
  const result = spawnSync(process.execPath, [
    '--import', `data:text/javascript,${encodeURIComponent(readdirTracer)}`,
    path.join(root, 'website/scripts/generate-changelog.mjs'),
  ], {cwd: root, encoding: 'utf8', timeout: 30_000, env: {...process.env, READDIR_LOG: log}});
  assert.ifError(result.error);
  assert.equal(result.status, 0, result.stderr);

  const directories = (await readFile(log, 'utf8')).split('\n').filter(Boolean)
    .map((directory) => path.relative(root, directory).split(path.sep).join('/'));
  assert.deepEqual(directories.sort(), [
    'distribution', 'distribution/gamma', 'src', 'src/alpha', 'src/beta', 'src/delta',
  ]);

  const generated = path.join(root, 'website/.generated/data');
  const english = JSON.parse(await readFile(path.join(generated, 'changelog-en.json'), 'utf8'));
  const chinese = JSON.parse(await readFile(path.join(generated, 'changelog-zh.json'), 'utf8'));
  assert.deepEqual(english.map(({name, source, language, markdown}) => [name, source, language, markdown]), [
    ['ANOLISA', 'CHANGELOG.md', 'en', '# Root\n'],
    ['gamma', 'distribution/gamma/CHANGELOG.md', 'en', '# Gamma\n'],
    ['alpha', 'src/alpha/CHANGELOG.md', 'en', '# Alpha\n'],
    ['beta', 'src/beta/CHANGELOG.md', 'en', '# Beta\n'],
  ]);
  assert.deepEqual(chinese.map(({name, source, language, markdown}) => [name, source, language, markdown]), [
    ['ANOLISA', 'CHANGELOG_zh.md', 'zh', '# 根目录\n'],
    ['gamma', 'distribution/gamma/CHANGELOG_zh.md', 'zh', '# Gamma 中文\n'],
    ['alpha', 'src/alpha/CHANGELOG.md', 'en', '# Alpha\n'],
    ['beta', 'src/beta/CHANGELOG_zh.md', 'zh', '# Beta 中文\n'],
  ]);
});
