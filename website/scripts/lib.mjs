import {access, mkdir, readdir, readFile, writeFile} from 'node:fs/promises';
import path from 'node:path';
import {fileURLToPath} from 'node:url';

export const websiteDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
export const repoRoot = path.resolve(websiteDir, '..');
export const generatedDir = path.join(websiteDir, '.generated');

export async function exists(filePath) {
  try {
    await access(filePath);
    return true;
  } catch {
    return false;
  }
}

export async function readText(relativePath) {
  return readFile(path.join(repoRoot, relativePath), 'utf8');
}

export async function writeGenerated(relativePath, content) {
  const outputPath = path.join(generatedDir, relativePath);
  await mkdir(path.dirname(outputPath), {recursive: true});
  await writeFile(outputPath, content);
}

// maxDepth counts directory levels whose entries are listed; 1 lists only root.
export async function walkFiles(root, predicate = () => true, {maxDepth = Infinity} = {}) {
  const entries = await readdir(root, {withFileTypes: true});
  const files = [];
  for (const entry of entries) {
    const entryPath = path.join(root, entry.name);
    if (entry.isDirectory()) {
      if (maxDepth > 1) files.push(...(await walkFiles(entryPath, predicate, {maxDepth: maxDepth - 1})));
    } else if (predicate(entryPath)) files.push(entryPath);
  }
  return files.sort();
}

export function toPosix(filePath) {
  return filePath.split(path.sep).join('/');
}

export function titleFromMarkdown(markdown, fallback) {
  const heading = markdown.match(/^#\s+(.+)$/m)?.[1];
  return heading?.replace(/\[([^\]]+)\]\([^)]+\)/g, '$1').trim() || fallback;
}

export function kebabCase(value) {
  return value
    .replace(/([a-z0-9])([A-Z])/g, '$1-$2')
    .replace(/[_\s]+/g, '-')
    .toLowerCase();
}

export function stripCopilotShellNavigation(markdown) {
  // Preserve historical claims and integration details without navigation to the deprecated component.
  return markdown
    .replace(/(?<!!)\[([^\]]+)\]\(([^)]+)\)/g, (match, label, target) =>
      /copilot-shell/i.test(target) ? label : match,
    )
    .replace(/^#{1,6}[ \t]+([^\n]*copilot[ -]shell[^\n]*)$/gim, '**$1**');
}
