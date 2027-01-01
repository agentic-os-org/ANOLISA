import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {copyFile, mkdir, mkdtemp, readFile, rm, symlink, writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {fileURLToPath} from 'node:url';
import {evaluate} from '@mdx-js/mdx';
import * as jsxRuntime from 'react/jsx-runtime';
import {renderToStaticMarkup} from 'react-dom/server';
import remarkGfm from 'remark-gfm';
import remarkParse from 'remark-parse';
import {unified} from 'unified';
import {checkMarkdownSourceLink, githubSourceAnchors, markdownSourceLinks} from './source-links.mjs';
import {exists, repoRoot, walkFiles} from './lib.mjs';
import {loadDocumentRedirects, redirectDestination, writeDocumentRedirects} from './document-routes.mjs';

const scriptsDir = path.dirname(fileURLToPath(import.meta.url));

test('preserves rendered inline code pipes in both locales', async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), 'inline-code-pipes-'));
  t.after(() => rm(root, {recursive: true, force: true}));
  await mkdir(path.join(root, 'website/scripts'), {recursive: true});
  for (const name of ['prepare-docs.mjs', 'lib.mjs', 'navigation.mjs', 'document-routes.mjs']) {
    await copyFile(path.join(scriptsDir, name), path.join(root, 'website/scripts', name));
  }
  await symlink(path.join(scriptsDir, '../node_modules'), path.join(root, 'website/node_modules'),
    process.platform === 'win32' ? 'junction' : 'dir');
  const source = '# Pipe examples\n\n'
    + 'Use `CODE_SCANNER_MODE=observe|ask|block` and `--ffi-api typed|v2`.\n\n'
    + '## Regex `yes|no`\n\n'
    + '- Literal backslash: `a\\|b`\n\n'
    + '> Quoted command: `left | right`\n\n'
    + '| Option | Value |\n| --- | --- |\n| Mode | `human\\|jsonl` |\n'
    + '| Existing repair | `human|jsonl` |\n\n'
    + '```sh\nleft | right\n```\n';
  for (const locale of ['en', 'zh']) {
    const directory = path.join(root, 'docs/user-guide', locale);
    await mkdir(directory, {recursive: true});
    await writeFile(path.join(directory, 'pipes.md'), source);
  }
  await writeFile(path.join(root, 'docs/navigation.yaml'), 'version: 1\ngroups: []\n');
  const result = spawnSync(process.execPath, [path.join(root, 'website/scripts/prepare-docs.mjs')], {
    cwd: root, encoding: 'utf8', timeout: 30_000,
  });
  assert.ifError(result.error);
  assert.equal(result.status, 0, result.stderr);
  async function render(markdown) {
    const {default: Document} = await evaluate(markdown, {...jsxRuntime, remarkPlugins: [remarkGfm]});
    return renderToStaticMarkup(jsxRuntime.jsx(Document, {}));
  }
  // Retain the generator's existing repair for unescaped pipes in table cells.
  const expected = await render(source.replace('`human|jsonl`', '`human\\|jsonl`'));
  assert.ok(expected.includes('<code>CODE_SCANNER_MODE=observe|ask|block</code>'));
  assert.ok(expected.includes('<td><code>human|jsonl</code></td>'));
  for (const output of ['docs', 'i18n/zh/docusaurus-plugin-content-docs/current']) {
    const generated = await readFile(path.join(root, 'website/.generated', output, 'user-guide/pipes.md'), 'utf8');
    assert.equal(await render(generated.replace(/^---\n[\s\S]*?\n---\n/, '')), expected);
  }
});

const gridExampleFences = ['```', '~~~', '````', '~~~~'];
const gridMarkerExamples = gridExampleFences.map((fence) => `${fence}markdown\n`
  + '<!-- aw-regression-matrix:start -->\n<!-- aw-regression-matrix:end -->\n'
  + (fence.length === 4 ? `${fence.slice(1)}\n` : '')
  + `<!-- aw-hook-coverage:start -->\n<!-- aw-hook-coverage:end -->\n${fence}\n`).join('\n');

const awLegacyAnchors = {
  en: {
    index: ['run-a-session', 'choose-capabilities', 'start-here'],
    installation: ['create-configuration', 'launch-and-verify'],
  },
  zh: {
    index: ['一次运行', '选择需要的能力', '从这里开始'],
    installation: ['创建配置', '启动并验证'],
  },
};

const crlfFence = [
  '```bash', '<tag> {expr}', '<!-- aw-hook-coverage:start -->',
  '[English](https://example.com/)', '```',
].join('\r\n');
const listFence = [
  '10. Run the command', '', '    ```bash', '    <tag> {expr}', '    ```',
].join('\n');
const lazyListFence = [
  '10. Run the command.', 'This continues the same paragraph.', '',
  '    ```bash', '    cat < input', '    ```',
].join('\n');

const indentedFence = ['    ```bash', '    indented < input', '    ```'].join('\n');

async function assertRenderedBashFences(markdown) {
  assert.ok(markdown.includes(crlfFence));
  assert.ok(markdown.includes(listFence));
  assert.ok(markdown.includes(lazyListFence));
  assert.ok(markdown.includes('> Quote\nlazy line\n> ```bash\n> quote < input\n&lt;after-quote>'));
  assert.ok(markdown.includes('- List\n\n  ```bash\n  list < input\n&lt;after-list>'));
  assert.ok(markdown.endsWith('A\rB\n\n```bash\nend < input\n'));
  assert.ok(markdown.includes(indentedFence));
  assert.ok(markdown.includes('    &lt;a id="indented-code">&lt;/a>'));
  const {default: Document} = await evaluate(
    markdown.replace(/^---\n[\s\S]*?\n---\n/, ''), {...jsxRuntime, remarkPlugins: [remarkGfm]},
  );
  const html = renderToStaticMarkup(jsxRuntime.jsx(Document, {}));
  const crlfCode = '<pre><code class="language-bash">&lt;tag&gt; {expr}\r\n'
    + '&lt;!-- aw-hook-coverage:start --&gt;\r\n[English](https://example.com/)\n</code></pre>';
  assert.ok(html.includes(crlfCode));
  assert.doesNotMatch(html.replace(crlfCode, ''), /aw-hook-coverage/);
  const lists = [...html.matchAll(/<ol start="10">\s*<li>([\s\S]*?)<\/li>\s*<\/ol>/g)];
  assert.ok(lists.some(([, item]) => item.includes(
    '<pre><code class="language-bash">&lt;tag&gt; {expr}\n</code></pre>',
  )));
  assert.ok(lists.some(([, item]) => item.includes(
    '<p>Run the command.\nThis continues the same paragraph.</p>\n'
    + '<pre><code class="language-bash">cat &lt; input\n</code></pre>',
  )));
  const quote = html.match(/<blockquote>([\s\S]*?)<\/blockquote>/)?.[1];
  assert.ok(quote?.includes('<pre><code class="language-bash">&lt;quoted&gt; {expr}\n</code></pre>'));
  assert.ok(html.includes('<pre><code class="language-bash">indented &lt; input\n</code></pre>'));
  assert.ok(html.includes('&lt;a id=&quot;indented-code&quot;&gt;&lt;/a&gt;'));
}

function awAnchorFixture(title, anchors) {
  const example = `<a id="${anchors[0]}"></a>`;
  return `# ${title}\n\n${anchors.map((id) => `<a id="${id}"></a>`).join('\n')}\n\n`
    + `Inline example: \`${example}\`\n\n\`\`\`html\n${example}\n\`\`\`\n\n`
    + '<a id="nonempty">Visible text</a>\n\n'
    + '<a id="extra-attribute" title="example"></a>\n\n'
    + '<a id="expression-{name}"></a>\n\n'
    + '<a id="self-closing" />\n\n'
    + '<a id=\'single-quoted\'></a>\n\n'
    + 'Inline HTML: <a id="inline-html"></a>\n\n'
    + '    <a id="indented-code"></a>\n\n'
    + '<div id="raw-element">Other raw HTML</div>\n';
}

async function assertRenderedAnchors(markdown, anchors) {
  const {default: Document} = await evaluate(
    markdown.replace(/^---\n[\s\S]*?\n---\n/, ''), jsxRuntime,
  );
  const html = renderToStaticMarkup(jsxRuntime.jsx(Document, {}));
  assert.deepEqual([...html.matchAll(/<a id="([^"]+)"/g)].map((match) => match[1]), anchors,
    'Only standalone empty compatibility anchors must render as real fragment targets');
  const example = `<a id="${anchors[0]}"></a>`;
  assert.ok(markdown.includes(`\`${example}\``), 'Inline anchor examples must remain code');
  assert.ok(markdown.includes(`\`\`\`html\n${example}\n\`\`\``), 'Fenced anchor examples must remain code');
  assert.ok(html.includes(`&lt;a id=&quot;${anchors[0]}&quot;&gt;&lt;/a&gt;`),
    'Code examples must display literal anchor syntax rather than create extra targets');
  for (const id of ['nonempty', 'extra-attribute', 'expression-{name}', 'self-closing',
    'single-quoted', 'inline-html', 'indented-code', 'raw-element']) {
    assert.ok(!html.includes(`id="${id}"`), `${id} must not become a raw HTML element`);
  }
  assert.ok(html.includes('&lt;a id=&quot;nonempty&quot;&gt;Visible text&lt;/a&gt;'));
  assert.ok(html.includes('&lt;div id=&quot;raw-element&quot;&gt;Other raw HTML&lt;/div&gt;'));
}

async function assertRenderedGridTables(markdown, expectedAgents) {
  assert.doesNotMatch(markdown, /aw-(?:hook-coverage|regression-matrix)/);
  const {default: Document} = await evaluate(
    markdown.replace(/^---\n[\s\S]*?\n---\n/, ''), {...jsxRuntime, remarkPlugins: [remarkGfm]},
  );
  const html = renderToStaticMarkup(jsxRuntime.jsx(Document, {}));
  assert.doesNotMatch(html, /aw-(?:hook-coverage|regression-matrix)/);
  const tables = [...html.matchAll(/<table>[\s\S]*?<\/table>/g)];
  for (const [index, label] of ['Hook support matrix', '16-Hook coverage'].entries()) {
    assert.ok(tables[index], `${label} must render as a table`);
    const body = tables[index][0].match(/<tbody>([\s\S]*?)<\/tbody>/)?.[1];
    assert.ok(body, `${label} must have a table body`);
    const renderedAgents = [...body.matchAll(/<tr>\s*<td><code>([^<]+)<\/code><\/td>/g)]
      .map((match) => match[1]);
    assert.equal([...body.matchAll(/<tr>/g)].length, renderedAgents.length,
      `${label} must contain only adapter rows`);
    assert.deepEqual(renderedAgents, expectedAgents);
  }
}

test('publishes current guides and changelogs without Copilot Shell entry points', async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), 'prepare-docs-test-'));
  t.after(() => rm(root, {recursive: true, force: true}));
  const files = {};
  for (const locale of ['en', 'zh']) {
    const suffix = locale === 'zh' ? '_zh' : '';
    for (const name of ['README']) {
      files[`docs/${name}${suffix}.md`] = `# ${name}\n`;
    }
    files[`CHANGELOG${suffix}.md`] = '# Changelog\n\ncopilot-shell release history. [Historical details](deprecated/copilot-shell/CHANGELOG.md)\n';
    files[`src/current/CHANGELOG${suffix}.md`] = '# Current component history\n';
    files[`deprecated/copilot-shell/CHANGELOG${suffix}.md`] = '# Archived component history\n';
    files[`docs/user-guide/${locale}/index.md`] = '# User Guide\n\n<!-- navigation:start -->\n<!-- navigation:end -->\n\n[historical source evidence](https://github.com/alibaba/anolisa/blob/old-commit/src/copilot-shell/core.ts#L10)\n\n## Copilot Shell (cosh)\n\nHistorical integration details remain.\n';
    files[`docs/user-guide/${locale}/getting-started/quickstart.md`] = '# Quickstart\n\n[cosh-ng](../cosh-ng/index.md)\n';
    files[`docs/user-guide/${locale}/getting-started/support.md`] = '# Support\n';
    files[`docs/user-guide/${locale}/cosh-ng/index.md`] = `# cosh-ng\n\n## ${locale === 'zh' ? '快速上手' : 'Quick start'}\n`;
    files[`docs/user-guide/${locale}/cosh-ng/configuration.md`] = '# Configuration\n';
    files[`docs/user-guide/${locale}/tokenless/index.md`] = '# Tokenless\n';
    files[`docs/user-guide/${locale}/aw/index.md`] = awAnchorFixture('AW', awLegacyAnchors[locale].index);
    files[`docs/user-guide/${locale}/aw/installation.md`] = awAnchorFixture('Install AW', awLegacyAnchors[locale].installation);
    files[`docs/user-guide/${locale}/aw/cli-reference.md`] = `# AW CLI\n\n${gridMarkerExamples}`;
    files[`docs/user-guide/${locale}/aw/examples.md`] = [
      '# Examples', crlfFence, '<!-- aw-hook-coverage:end -->', listFence,
      '> 10.\t~~~bash\n>\t\t<quoted> {expr}\n<!-- aw-hook-coverage:end -->',
      lazyListFence, 'Outside the list.', '    <a id="indented-code"></a>', indentedFence,
      '> Quote\nlazy line\n> ```bash\n> quote < input\n<after-quote>',
      '- List\n\n  ```bash\n  list < input\n<after-list>',
      'A\rB', '```bash\nend < input\n',
    ].join('\n\n');
    const capabilities = `docs/user-guide/${locale}/aw/capabilities.md`;
    files[capabilities] = await readFile(path.join(repoRoot, capabilities), 'utf8');
    files[`docs/developer-guide/${locale}/index.md`] = '# Developer Guide\n';
    files[`docs/developer-guide/${locale}/aw/index.md`] = '# AW Integration\n';
    files[`docs/developer-guide/${locale}/aw/providers/index.md`] = '# Providers\n';
    files[`docs/developer-guide/${locale}/aw/providers/tokenless.md`] = '# Tokenless Provider\n\n[SDK](../../sdk/tokenless/index.md)\n';
    files[`docs/developer-guide/${locale}/aw/providers/protocol.md`] = '# Provider Protocol\n\n[Schema](../../../../../src/aw/crates/aw-provider/schemas/request.schema.json)\n\n[Example](../../../../../src/aw/crates/aw-provider/examples/policy.rs#L1)\n';
    files[`docs/developer-guide/${locale}/sdk/tokenless/index.md`] = '# Tokenless SDK\n\n[AgentScope](agentscope.md)\n';
    files[`docs/developer-guide/${locale}/sdk/tokenless/agentscope.md`] = '# AgentScope SDK\n';
    files[`CONTRIBUTING${suffix}.md`] = `# Contribute\n\n[AW](src/aw/CONTRIBUTING${suffix}.md)\n\n[CI](.github/workflows/ci.yaml)\n\n[Sources](src/aw/)\n\n[Website](/docs/user-guide/)\n\n[External](https://example.com/source.yaml#section)\n`;
    files[`src/aw/CONTRIBUTING${suffix}.md`] = `# Contribute to AW\n\n[Build](../../contribute/${locale}/aw/building.md)\n\n[Toolchain](rust-toolchain.toml)\n\n[Check](scripts/check_layout.py)\n`;
    files[`src/cosh-ng/CONTRIBUTING${suffix}.md`] = '# Contribute to cosh-ng\n';
    files[`contribute/${locale}/aw/building.md`] = `# Build AW\n\n[Contribute](../../../CONTRIBUTING${suffix}.md)\n\n[Design](../../../src/aw/docs/design/${locale}/architecture.md)\n`;
    files[`src/aw/docs/design/${locale}/architecture.md`] = '# AW Architecture\n';
    files[`deprecated/copilot-shell/docs/user-guide/${locale}/QUICKSTART.md`] = '# Archived quickstart\n';
    files[`deprecated/copilot-shell/docs/developer-guide/${locale}/architecture.md`] = '# Archived architecture\n';
    files[`deprecated/copilot-shell/docs/developer-guide/${locale}/hooks/index.md`] = '# Archived hooks\n';
  }
  files['.github/workflows/ci.yaml'] = 'name: CI\n';
  files['src/aw/rust-toolchain.toml'] = '[toolchain]\nchannel = "stable"\n';
  files['src/aw/scripts/check_layout.py'] = '# Layout check\n';
  files['src/aw/crates/aw-provider/schemas/request.schema.json'] = '{}\n';
  files['src/aw/crates/aw-provider/examples/policy.rs'] = 'fn main() {}\n';
  for (const manifest of ['regression-matrix.json', 'native-matrix.json']) {
    const source = `src/aw/tests/${manifest}`;
    files[source] = await readFile(path.join(repoRoot, source), 'utf8');
  }
  const expectedAgents = Object.keys(JSON.parse(files['src/aw/tests/regression-matrix.json']).agents).sort();
  files['docs/navigation.yaml'] = `version: 1
groups:
  - id: start
    label: {en: Start, zh: 开始}
    items:
      - path: getting-started/quickstart.md
        label: {en: Quickstart, zh: 快速开始}
      - component: cosh-ng
        label: {en: cosh, zh: cosh}
        description:
          en: Use Agents and Shell commands in the same terminal.
          zh: 在同一个终端中使用 Agent 和 Shell 命令。
  - id: resources
    label: {en: Support resources, zh: 支持资源}
    items:
      - path: getting-started/support.md
        label: {en: Support, zh: 支持}
  - id: capabilities
    label: {en: Runtime services, zh: 运行服务}
    items:
      - component: tokenless
        label: {en: Output compaction, zh: 输出精简}
        description:
          en: Compact tool output for Agents.
          zh: 为 Agent 精简工具输出。
      - component: aw
        label: {en: Agent runtime, zh: Agent 运行时}
        description:
          en: Connect Agents to system services.
          zh: 将 Agent 接入系统服务。
`;
  const website = {
    navbar: [{id: 'sdk', label: {en: 'SDK Catalog', zh: 'SDK 目录'}, to: '/docs/developer-guide/sdk/'}],
    footer: [{id: 'guides', label: {en: 'Guides', zh: '指南'},
      items: [{label: {en: 'SDK Catalog', zh: 'SDK 目录'}, to: '/docs/developer-guide/sdk/'}]}],
    sidebars: {
      sdkGuide: [{id: 'sdk', label: {en: 'SDK Catalog', zh: 'SDK 目录'}, generated: '/developer-guide/sdk',
        items: [{id: 'tokenless', label: {en: 'Tokenless Integration API', zh: 'Tokenless 集成 API'},
          doc: 'developer-guide/sdk/tokenless/index', items: [{id: 'agentscope',
            label: {en: 'AgentScope', zh: 'AgentScope'}, doc: 'developer-guide/sdk/tokenless/agentscope'}]}]}],
      awGuide: [{id: 'providers', label: {en: 'Provider Interfaces', zh: 'Provider 接口'},
        doc: 'developer-guide/aw/providers/index', items: [{id: 'protocol',
          label: {en: 'Protocol', zh: '协议'}, doc: 'developer-guide/aw/providers/protocol'}]}],
      contributeGuide: [{id: 'aw', label: {en: 'AW Contributors', zh: 'AW 贡献者'},
        doc: 'contribute/aw/index', items: [{id: 'building', label: {en: 'Build', zh: '构建'},
          doc: 'contribute/aw/building'}]}],
    },
  };
  files['docs/navigation.yaml'] += `website: ${JSON.stringify(website)}\n`;
  for (const [relativePath, content] of Object.entries(files)) {
    const target = path.join(root, relativePath);
    await mkdir(path.dirname(target), {recursive: true});
    await writeFile(target, content);
  }
  await mkdir(path.join(root, 'website/scripts'), {recursive: true});
  for (const name of ['prepare-docs.mjs', 'generate-changelog.mjs', 'lib.mjs', 'navigation.mjs', 'document-routes.mjs']) {
    await copyFile(path.join(scriptsDir, name), path.join(root, 'website/scripts', name));
  }

  await symlink(path.join(scriptsDir, '../node_modules'), path.join(root, 'website/node_modules'), 'dir');

  for (const script of ['prepare-docs.mjs', 'generate-changelog.mjs']) {
    const result = spawnSync(process.execPath, [path.join(root, 'website/scripts', script)], {
      cwd: root,
      encoding: 'utf8',
      timeout: 30_000,
      env: {...process.env, BASE_URL: '/ANOLISA/'},
    });
    assert.ifError(result.error);
    assert.equal(result.status, 0, result.stderr);
  }
  const homepageComponents = JSON.parse(await readFile(
    path.join(root, 'website/.generated/homepage-components.json'), 'utf8'));
  assert.deepEqual(homepageComponents, {
    'cosh-ng': {
      label: {en: 'cosh', zh: 'cosh'},
      description: {
        en: 'Use Agents and Shell commands in the same terminal.',
        zh: '在同一个终端中使用 Agent 和 Shell 命令。',
      },
      to: '/docs/user-guide/cosh-ng/',
    },
    tokenless: {
      label: {en: 'Output compaction', zh: '输出精简'},
      description: {
        en: 'Compact tool output for Agents.',
        zh: '为 Agent 精简工具输出。',
      },
      to: '/docs/user-guide/tokenless/',
    },
    aw: {
      label: {en: 'Agent runtime', zh: 'Agent 运行时'},
      description: {
        en: 'Connect Agents to system services.',
        zh: '将 Agent 接入系统服务。',
      },
      to: '/docs/user-guide/aw/',
    },
  });
  const homepageLayers = JSON.parse(await readFile(
    path.join(root, 'website/.generated/homepage-layers.json'), 'utf8'));
  assert.deepEqual(homepageLayers, [
    {id: 'start', label: {en: 'Start', zh: '开始'}, components: ['cosh-ng']},
    {id: 'capabilities', label: {en: 'Runtime services', zh: '运行服务'},
      components: ['tokenless', 'aw']},
  ], 'Homepage layers must preserve navigation order and labels while excluding ordinary document entries');
  for (const locale of ['en', 'zh']) {
    const output = path.join(root, 'website/.generated', locale === 'en'
      ? 'docs'
      : 'i18n/zh/docusaurus-plugin-content-docs/current');
    assert.ok(await exists(path.join(output, 'user-guide/getting-started/quickstart.md')));
    const userGuide = await readFile(path.join(output, 'user-guide/index.md'), 'utf8');
    assert.ok(!userGuide.includes('navigation:start'));
    assert.ok(!userGuide.includes('navigation:end'));
    const sourceGuide = await readFile(path.join(root, `docs/user-guide/${locale}/index.md`), 'utf8');
    assert.ok(sourceGuide.includes('<!-- navigation:start -->'));
    assert.ok(sourceGuide.includes('<!-- navigation:end -->'));
    assert.ok(userGuide.includes('historical source evidence'));
    assert.ok(userGuide.includes(locale === 'zh' ? '## 开始' : '## Start'));
    assert.ok(userGuide.includes(locale === 'zh'
      ? '[cosh](/docs/user-guide/cosh-ng)：在同一个终端中使用 Agent 和 Shell 命令。'
      : '[cosh](/docs/user-guide/cosh-ng): Use Agents and Shell commands in the same terminal.'));
    assert.ok(userGuide.includes('/docs/user-guide/getting-started/quickstart'));
    const entry = await readFile(path.join(output, 'user-guide/cosh-ng/index.md'), 'utf8');
    assert.ok(entry.includes(`## ${locale === 'zh' ? '快速上手' : 'Quick start'} {#quick-start}`));
    const quickstart = await readFile(path.join(output, 'user-guide/getting-started/quickstart.md'), 'utf8');
    assert.ok(quickstart.includes('[cosh-ng](/docs/user-guide/cosh-ng)'));
    const aw = await readFile(path.join(output, 'user-guide/aw/installation.md'), 'utf8');
    assert.match(aw, /slug: "\/user-guide\/aw\/installation"/);
    assert.match(aw, /sidebar_position: 2\n/);
    await assertRenderedAnchors(aw, awLegacyAnchors[locale].installation);
    const awEntry = await readFile(path.join(output, 'user-guide/aw/index.md'), 'utf8');
    assert.ok(awEntry.includes(`sidebar_label: ${JSON.stringify(locale === 'zh' ? '快速入门' : 'Quickstart')}`));
    assert.match(awEntry, /sidebar_position: 1\n/);
    await assertRenderedAnchors(awEntry, awLegacyAnchors[locale].index);
    const awReference = await readFile(path.join(output, 'user-guide/aw/cli-reference.md'), 'utf8');
    assert.match(awReference, /sidebar_position: 4\n/);
    assert.ok(awReference.includes(gridMarkerExamples), 'Fenced grid marker examples must remain code');
    const {default: Reference} = await evaluate(
      awReference.replace(/^---\n[\s\S]*?\n---\n/, ''), jsxRuntime,
    );
    const referenceHtml = renderToStaticMarkup(jsxRuntime.jsx(Reference, {}));
    const renderedExamples = [...referenceHtml.matchAll(/<code[^>]*>([\s\S]*?)<\/code>/g)];
    assert.equal(renderedExamples.length, gridExampleFences.length);
    for (const [, code] of renderedExamples) {
      for (const grid of ['regression-matrix', 'hook-coverage']) {
        for (const boundary of ['start', 'end']) {
          assert.ok(code.includes(`&lt;!-- aw-${grid}:${boundary} --&gt;`),
            'Fenced grid markers must render literally inside code');
        }
      }
    }
    const awCapabilities = await readFile(path.join(output, 'user-guide/aw/capabilities.md'), 'utf8');
    await assertRenderedBashFences(await readFile(path.join(output, 'user-guide/aw/examples.md'), 'utf8'));
    assert.match(awCapabilities, /sidebar_position: 9\n/);
    await assertRenderedGridTables(awCapabilities, expectedAgents);
    const contribute = await readFile(path.join(output, 'contribute/index.md'), 'utf8');
    assert.ok(contribute.includes('[AW](/docs/contribute/aw)'));
    assert.ok(contribute.includes('[CI](https://github.com/agentic-os-org/ANOLISA/blob/main/.github/workflows/ci.yaml)'));
    assert.ok(contribute.includes('[Sources](https://github.com/agentic-os-org/ANOLISA/tree/main/src/aw/)'));
    assert.ok(contribute.includes('[Website](/docs/user-guide/)'));
    assert.ok(contribute.includes('[External](https://example.com/source.yaml#section)'));
    assert.ok(contribute.includes(`custom_edit_url: "https://github.com/agentic-os-org/ANOLISA/edit/main/CONTRIBUTING${locale === 'zh' ? '_zh' : ''}.md"`));
    const componentContribute = await readFile(path.join(output, 'contribute/aw/index.md'), 'utf8');
    assert.ok(componentContribute.includes(`sidebar_label: ${JSON.stringify(website.sidebars.contributeGuide[0].label[locale])}`));
    assert.ok(componentContribute.includes('[Build](/docs/contribute/aw/building)'));
    assert.ok(componentContribute.includes('[Toolchain](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/rust-toolchain.toml)'));
    assert.ok(componentContribute.includes('[Check](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/scripts/check_layout.py)'));
    const build = await readFile(path.join(output, 'contribute/aw/building.md'), 'utf8');
    assert.ok(build.includes('[Contribute](/docs/contribute)'));
    assert.ok(build.includes(`[Design](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/docs/design/${locale}/architecture.md)`));
    assert.ok(!(await exists(path.join(output, 'developer-guide/aw/architecture.md'))));
    assert.ok(!(await exists(path.join(output, 'src/aw/docs/design'))));
    const sdk = await readFile(path.join(output, 'developer-guide/sdk/tokenless/index.md'), 'utf8');
    assert.ok(sdk.includes(`sidebar_label: ${JSON.stringify(website.sidebars.sdkGuide[0].items[0].label[locale])}`));
    assert.ok(sdk.includes('[AgentScope](/docs/developer-guide/sdk/tokenless/agentscope)'));
    const provider = await readFile(path.join(output, 'developer-guide/aw/providers/tokenless.md'), 'utf8');
    assert.ok(provider.includes('[SDK](/docs/developer-guide/sdk/tokenless)'));
    const protocol = await readFile(path.join(output, 'developer-guide/aw/providers/protocol.md'), 'utf8');
    assert.ok(protocol.includes('[Schema](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-provider/schemas/request.schema.json)'));
    assert.ok(protocol.includes('[Example](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-provider/examples/policy.rs#L1)'));
    for (const [directory, label] of [
      ['developer-guide/sdk', website.sidebars.sdkGuide[0].label[locale]],
      ['developer-guide/sdk/tokenless', website.sidebars.sdkGuide[0].items[0].label[locale]],
      ['developer-guide/aw/providers', website.sidebars.awGuide[0].label[locale]],
      ['contribute/aw', website.sidebars.contributeGuide[0].label[locale]],
    ]) {
      const category = JSON.parse(await readFile(path.join(output, directory, '_category_.json'), 'utf8'));
      assert.equal(category.label, label, 'Category metadata must follow the canonical navigation labels');
    }
    assert.ok(!(await exists(path.join(output, 'index.md'))));
    assert.ok(!userGuide.includes('old-commit'));
    assert.ok(userGuide.includes('**Copilot Shell (cosh)**'));
    assert.ok(!userGuide.includes('## Copilot Shell'));
    assert.ok(!(await walkFiles(output)).some((file) => file.includes('copilot-shell')));
    for (const file of await walkFiles(output)) {
      const content = await readFile(file, 'utf8');
      assert.ok(!content.includes('copilot-shell'));
      assert.ok(!content.includes('Archived'));
    }
    const changelog = JSON.parse(await readFile(path.join(root, `website/.generated/data/changelog-${locale}.json`), 'utf8'));
    assert.deepEqual(changelog.map(({name}) => name), ['ANOLISA', 'current']);
    assert.ok(changelog[0].markdown.includes('copilot-shell release history. Historical details'));
    assert.ok(!changelog[0].markdown.includes('deprecated/copilot-shell'));
  }
  const translations = await readFile(path.join(root, 'website/.generated/i18n/zh/docusaurus-plugin-content-docs/current.json'), 'utf8');
  assert.ok(!translations.includes('copilot-shell'));
  const sidebar = JSON.parse(await readFile(path.join(root, 'website/.generated/user-guide-sidebar.json'), 'utf8'));
  assert.equal(sidebar[1].label, 'Start');
  assert.equal(sidebar[1].items[1].link.id, 'user-guide/cosh-ng/index');
  assert.ok(!(await exists(path.join(root, 'website/.generated/static/docs'))));
});

test('ws-ckpt guides preserve bilingual chapters, legacy fragments, and a short dual-entry quickstart', async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), 'ws-ckpt-guides-'));
  t.after(() => rm(root, {recursive: true, force: true}));
  const chapters = ['index', 'installation', 'cli-reference', 'framework-integration',
    'configuration', 'troubleshooting'];
  const legacyAnchors = {
    en: ['workspace-checkpoints-ws-ckpt', 'overview', 'prerequisites', 'installation',
      'option-1-anolisa-cli-recommended', 'option-2-yum-alinux-requires-anolisa-yum-repo',
      'option-3-source-build-developers', 'plugin-installation', 'cli-commands',
      'listing-large-snapshot-histories', 'examples', 'rollback-json-output',
      'snapshot-recovery-after-an-interrupted-cleanup',
      'recovering-interrupted-initialization-and-stale-registrations', 'diff-output-markers',
      'service-startup-failures', 'configuration', 'daemon-configuration',
      'storage-backend-selection', 'openclaw-plugin-configuration', 'hermes-plugin-configuration',
      'automatic-checkpoints-after-rollback', 'hermes-snapshot-list-pagination',
      'cli-based-configuration', 'important-notes', 'the-workspace-root-cannot-be-a-mount-point',
      'rolling-back-an-openclaw-workspace-can-trigger-a-safety-block',
      'natural-language-usage-agent-driven', 'faq'],
    zh: ['工作区快照ws-ckpt', '概述', '前置条件', '安装', '方式一anolisa-cli推荐',
      '方式二yumalinux需配置-anolisa-yum-源', '方式三源码编译开发者', '插件安装', 'cli-命令',
      '查询大量快照', '示例', '回滚的-json-输出', 'cleanup-中断后的快照恢复',
      '恢复中断的初始化与悬空注册', 'diff-输出标记', '服务启动失败', '配置', 'daemon-配置',
      '存储后端选择', 'openclaw-插件配置', 'hermes-插件配置', '回滚后的自动检查点',
      'hermes-快照列表分页', 'cli-配置', '重要注意事项', '工作区根目录不能是挂载点',
      '回滚-openclaw-工作区可能触发安全阻断', '自然语言用法agent-驱动', '常见问题'],
  };
  // Keep repository-relative links and their real heading anchors in the fixture.
  for (const source of [
    'src/ws-ckpt/docs/design/guarded-checkpoint-v2.md',
    'src/ws-ckpt/docs/design/guarded-checkpoint-v2_zh.md',
    'providers/ws-ckpt/README.md',
    'providers/ws-ckpt/README_zh.md',
  ]) {
    const target = path.join(root, source);
    await mkdir(path.dirname(target), {recursive: true});
    await copyFile(path.join(repoRoot, source), target);
  }
  const parser = unified().use(remarkParse).use(remarkGfm);
  const codeExamples = {};
  const sources = {};
  for (const locale of ['en', 'zh']) {
    const guideRoot = path.join(root, `docs/user-guide/${locale}`);
    await mkdir(path.join(guideRoot, 'ws-ckpt'), {recursive: true});
    await writeFile(path.join(guideRoot, 'index.md'),
      '# User Guide\n\n<!-- navigation:start -->\n<!-- navigation:end -->\n');
    sources[locale] = {};
    codeExamples[locale] = [];
    for (const chapter of chapters) {
      const source = `docs/user-guide/${locale}/ws-ckpt/${chapter}.md`;
      const markdown = await readFile(path.join(repoRoot, source), 'utf8');
      sources[locale][chapter] = markdown;
      await writeFile(path.join(root, source), markdown);
      function collectCode(node) {
        if (node.type === 'code') {
          const value = node.value.split('\n').map((line) => node.lang === 'bash'
            ? line.replace(/\s+#.*$/, '').replace(/^\s*#.*$/, '').trimEnd() : line)
            .filter((line) => line.trim()).join('\n');
          codeExamples[locale].push({lang: node.lang, value});
        }
        for (const child of node.children ?? []) collectCode(child);
      }
      collectCode(parser.parse(markdown));
    }
    const entry = sources[locale].index;
    assert.ok(entry.trimEnd().split('\n').length <= 180, 'The index must remain a short entry point');
    const anchors = githubSourceAnchors(entry);
    for (const anchor of legacyAnchors[locale]) {
      assert.ok(anchors.has(anchor), `${locale} must retain the published index fragment ${anchor}`);
    }
    const bashBlocks = parser.parse(entry).children
      .filter((node) => node.type === 'code' && node.lang === 'bash')
      .map((node) => node.value);
    const create = bashBlocks.find((value) => value.startsWith('ws-ckpt checkpoint '));
    assert.equal(create, 'ws-ckpt checkpoint -w /home/user/projects/my-project -m "before changes"',
      'Create a fresh snapshot in its own block before checking the receipt');
    const list = bashBlocks.find((value) => value.includes('ws-ckpt list '));
    assert.equal(list, "SNAPSHOT_ID='<snapshot-id-from-successful-receipt>'\n"
      + 'ws-ckpt list -w /home/user/projects/my-project',
      'List only after capturing the ID from this successful creation');
    assert.ok(entry.includes(locale === 'en'
      ? 'Continue only if the command exits 0 and its receipt confirms a snapshot was'
      : '仅在命令退出码为 0 且回执确认已创建快照后继续'));
    assert.ok(entry.includes('Checkpoint created: <id>'));
    assert.ok(entry.includes(locale === 'en'
      ? 'stop; fix the cause and retry before listing, previewing, or rolling back.'
      : '时停止，解决原因并重试后再查看列表、预览或回滚。'));
    assert.doesNotMatch(entry, /quickstart-001/);
    assert.deepEqual(bashBlocks.filter((value) => value.startsWith('ws-ckpt rollback ')), [
      'ws-ckpt rollback -w /home/user/projects/my-project -s "$SNAPSHOT_ID" --preview',
      'ws-ckpt rollback -w /home/user/projects/my-project -s "$SNAPSHOT_ID"',
    ], 'Preview and rollback must use the same receipt ID, including after retries');
    assert.ok(bashBlocks.indexOf(create) < bashBlocks.indexOf(list));
    assert.ok(bashBlocks.indexOf(list) < bashBlocks.findIndex((value) => value.startsWith('ws-ckpt rollback ')));
    for (const block of bashBlocks) {
      const syntax = spawnSync('bash', ['-n'], {input: block, encoding: 'utf8'});
      assert.ifError(syntax.error);
      assert.equal(syntax.status, 0, syntax.stderr);
    }
    assert.ok(entry.includes('plugin install --runtime openclaw'));
    assert.ok(entry.includes('plugin install --runtime hermes'));
  }
  assert.deepEqual(codeExamples.en, codeExamples.zh, 'Both locales must show equivalent code examples');
  await mkdir(path.join(root, 'website/scripts'), {recursive: true});
  await writeFile(path.join(root, 'docs/navigation.yaml'), `version: 1
groups:
  - id: checkpoints
    label: {en: Checkpoints, zh: 检查点}
    items:
      - component: ws-ckpt
        label: {en: Workspace Checkpoint, zh: 工作区快照}
        description: {en: Protect workspace files., zh: 保护工作区文件。}
`);
  for (const name of ['prepare-docs.mjs', 'lib.mjs', 'navigation.mjs', 'document-routes.mjs']) {
    await copyFile(path.join(scriptsDir, name), path.join(root, 'website/scripts', name));
  }
  await symlink(path.join(scriptsDir, '../node_modules'), path.join(root, 'website/node_modules'), 'dir');
  const result = spawnSync(process.execPath, [path.join(root, 'website/scripts/prepare-docs.mjs')], {
    cwd: root, encoding: 'utf8', timeout: 30_000,
  });
  assert.ifError(result.error);
  assert.equal(result.status, 0, result.stderr);
  for (const locale of ['en', 'zh']) {
    const output = path.join(root, 'website/.generated', locale === 'en'
      ? 'docs' : 'i18n/zh/docusaurus-plugin-content-docs/current');
    for (const [index, chapter] of chapters.entries()) {
      const markdown = await readFile(path.join(output, `user-guide/ws-ckpt/${chapter}.md`), 'utf8');
      assert.ok(markdown.includes(`sidebar_position: ${index + 1}\n`));
      assert.match(markdown, /displayed_sidebar: userGuide\n/);
      assert.ok(markdown.includes(`slug: "/user-guide/ws-ckpt${chapter === 'index' ? '' : `/${chapter}`}"`));
      const source = `docs/user-guide/${locale}/ws-ckpt/${chapter}.md`;
      for (const {url} of markdownSourceLinks(sources[locale][chapter])) {
        assert.equal(await checkMarkdownSourceLink(root, source, url), undefined, `${source}: ${url}`);
      }
      if (chapter === 'index') {
        const {default: Entry} = await evaluate(
          markdown.replace(/^---\n[\s\S]*?\n---\n/, ''), jsxRuntime,
        );
        const html = renderToStaticMarkup(jsxRuntime.jsx(Entry, {}));
        const ids = [...html.matchAll(/<a id="([^"]+)"/g)].map((match) => match[1]);
        const expected = [...sources[locale].index.matchAll(/^<a id="([^"]+)"><\/a>$/gm)]
          .map((match) => match[1]);
        assert.deepEqual(ids, expected, 'Compatibility anchors must remain real fragment targets');
        assert.equal(new Set(ids).size, ids.length, 'Compatibility fragments must be unique');
        for (const destination of chapters.slice(1)) {
          assert.ok(html.includes(`/docs/user-guide/ws-ckpt/${destination}`));
        }
      }
    }
  }
  const sidebar = JSON.parse(await readFile(path.join(root, 'website/.generated/user-guide-sidebar.json'), 'utf8'));
  assert.equal(sidebar[1].items[0].link.id, 'user-guide/ws-ckpt/index');
  assert.deepEqual(sidebar[1].items[0].items, [{type: 'autogenerated', dirName: 'user-guide/ws-ckpt'}]);
});

test('migrated developer, SDK, and design routes redirect directly with locale and incoming fragments', async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), 'developer-redirects-'));
  t.after(() => rm(root, {recursive: true, force: true}));
  const redirects = await loadDocumentRedirects();
  const migrated = {
    'developer-guide/aw/building': 'contribute/aw/building',
    'developer-guide/cosh-ng/testing': 'contribute/cosh-ng/testing',
    'developer-guide/ws-ckpt/packaging': 'contribute/ws-ckpt/packaging',
    'developer-guide/aw/packages': 'developer-guide/aw/reference/packages',
    'user-guide/aw/packages': 'developer-guide/aw/reference/packages',
    'user-guide/user-entrypoint/aw/packages': 'developer-guide/aw/reference/packages',
    'developer-guide/aw/tokenless': 'developer-guide/aw/providers/tokenless',
    'developer-guide/aw/sec-core': 'developer-guide/aw/providers/sec-core',
    'user-guide/tokenless/sdk': 'developer-guide/sdk/tokenless',
    'user-guide/tokenless/sdk/agentscope': 'developer-guide/sdk/tokenless/agentscope',
    'user-guide/token-saving/tokenless/sdk': 'developer-guide/sdk/tokenless',
    'user-guide/token-saving/tokenless/sdk/agentscope': 'developer-guide/sdk/tokenless/agentscope',
  };
  for (const [from, to] of Object.entries(migrated)) {
    assert.equal(redirects[from], to);
    assert.ok(!Object.hasOwn(redirects, to), `${from} must redirect directly to the current route`);
  }
  // The Provider entry keeps its public URL when providers.md becomes providers/index.md.
  assert.ok(!Object.hasOwn(redirects, 'developer-guide/aw/providers'));
  for (const locale of ['en', 'zh']) {
    assert.equal(redirectDestination(redirects['user-guide/tokenless/sdk'], locale, '/ANOLISA/'),
      `/ANOLISA/${locale === 'zh' ? 'zh/' : ''}docs/developer-guide/sdk/tokenless/`);
    const design = redirectDestination(redirects['developer-guide/aw/architecture'], locale, '/ANOLISA/');
    assert.equal(design,
      `https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/docs/design/${locale}/architecture.md`);
    await writeDocumentRedirects(path.join(root, locale), locale, redirects, '/ANOLISA/');
    const sourceRedirect = await readFile(path.join(root, locale,
      'docs/developer-guide/aw/architecture/index.html'), 'utf8');
    assert.ok(sourceRedirect.includes(design));
    assert.ok(sourceRedirect.includes('if(location.hash)target.hash=location.hash'));
    assert.ok(!sourceRedirect.includes('{locale}'));
  }
});
