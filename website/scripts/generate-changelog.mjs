import {readdir, readFile} from 'node:fs/promises';
import path from 'node:path';
import {exists, repoRoot, stripCopilotShellNavigation, toPosix, writeGenerated} from './lib.mjs';

const componentChangelogs = [];
for (const sourceRoot of ['src', 'distribution']) {
  const root = path.join(repoRoot, sourceRoot);
  if (!(await exists(root))) continue;
  for (const component of await readdir(root, {withFileTypes: true})) {
    if (!component.isDirectory()) continue;
    const directory = path.join(root, component.name);
    const entries = await readdir(directory, {withFileTypes: true});
    if (entries.some((entry) => entry.name === 'CHANGELOG.md' && !entry.isDirectory())) {
      componentChangelogs.push(path.join(directory, 'CHANGELOG.md'));
    }
  }
}
componentChangelogs.sort();
const sourceLocaleLink = /^\[(?:中文版|English)\]\(CHANGELOG(?:_zh)?\.md\)\r?\n(?:\r?\n)?/m;

function displayName(source) {
  if (source === 'CHANGELOG.md' || source === 'CHANGELOG_zh.md') return 'ANOLISA';
  return path.posix.basename(path.posix.dirname(source));
}

function stripSourceLocaleLink(markdown) {
  return markdown.replace(sourceLocaleLink, '');
}

async function document(source, language) {
  const markdown = stripCopilotShellNavigation(stripSourceLocaleLink(await readFile(path.join(repoRoot, source), 'utf8')));
  if (sourceLocaleLink.test(markdown)) {
    throw new Error(`${source}: source locale link leaked into generated changelog`);
  }
  return {
    name: displayName(source),
    source,
    language,
    markdown: markdown.replace(/(!?)\[([^\]]*)\]\((?!https?:|#|mailto:)([^)]+)\)/g, (_match, image, label, target) => {
      const resolved = path.posix.normalize(path.posix.join(path.posix.dirname(source), target));
      return `${image}[${label}](https://github.com/agentic-os-org/ANOLISA/blob/main/${resolved})`;
    }),
  };
}

const english = [await document('CHANGELOG.md', 'en')];
const chinese = [await document('CHANGELOG_zh.md', 'zh')];

for (const file of componentChangelogs) {
  const source = toPosix(path.relative(repoRoot, file));
  const chineseSource = source.replace(/CHANGELOG\.md$/, 'CHANGELOG_zh.md');
  english.push(await document(source, 'en'));
  chinese.push(
    await document((await exists(path.join(repoRoot, chineseSource))) ? chineseSource : source, (await exists(path.join(repoRoot, chineseSource))) ? 'zh' : 'en'),
  );
}

await writeGenerated('data/changelog-en.json', `${JSON.stringify(english)}\n`);
await writeGenerated('data/changelog-zh.json', `${JSON.stringify(chinese)}\n`);

console.log(`Generated changelog data from ${english.length} English and ${chinese.length} Chinese/fallback sources.`);
