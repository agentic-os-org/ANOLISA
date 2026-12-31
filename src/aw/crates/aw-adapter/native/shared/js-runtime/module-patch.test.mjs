import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { test } from "node:test";
import assert from "node:assert/strict";

test("a verified patch reaches its exact module and rejects changed or ambiguous builds", () => {
  const root = mkdtempSync(join(tmpdir(), "aw-js-patch-"));
  try {
    const target = join(root, "node_modules/fixture-agent/lib/index.mjs");
    mkdirSync(join(root, "node_modules/fixture-agent/lib"), { recursive: true });
    const source = 'export const result = "raw";\n';
    const digest = createHash("sha256").update(source).digest("hex");
    const helper = pathToFileURL(resolve(import.meta.dirname, "module-patch.mjs")).href;
    const preload = join(root, "preload.mjs");
    const writePreload = (expected, allowVerifiedCopies = false) => writeFileSync(preload, `import { installVerifiedPatch, removeOwnPreload } from ${JSON.stringify(helper)};
      installVerifiedPatch({target:'/node_modules/fixture-agent/lib/index.mjs',
        allowVerifiedCopies:${allowVerifiedCopies},digest:${JSON.stringify(expected)},anchor:${JSON.stringify(source.trim())},
        replacement:'export const result = "checked";'});
      removeOwnPreload(import.meta.url);`);
    writePreload(digest);
    const url = pathToFileURL(target).href;
    const run = (options = "--no-warnings") => spawnSync(process.execPath, ["--input-type=module", "--eval",
      `const module = await import(${JSON.stringify(url)});
       console.log(JSON.stringify({result:module.result,options:process.env.NODE_OPTIONS}));`], {
      encoding: "utf8", timeout: 5000,
      env: { ...process.env, NODE_OPTIONS: `${options} --import=${pathToFileURL(preload).href}` },
    });
    writeFileSync(target, source);
    const accepted = run();
    assert.equal(accepted.status, 0, accepted.stderr);
    assert.deepEqual(JSON.parse(accepted.stdout), { result: "checked", options: "--no-warnings" });
    const duplicate = run(`--import=${pathToFileURL(preload).href}`);
    assert.notEqual(duplicate.status, 0);
    assert.match(duplicate.stderr, /preload is duplicated/);
    const copy = join(root, "capture/node_modules/fixture-agent/lib/index.mjs");
    mkdirSync(join(copy, ".."), { recursive: true });
    writeFileSync(copy, source);
    const loadBoth = () => spawnSync(process.execPath, ["--input-type=module", "--eval",
      `await import(${JSON.stringify(url)});
       console.log((await import(${JSON.stringify(pathToFileURL(copy).href)})).result);`], {
      encoding: "utf8", timeout: 5000,
      env: { ...process.env, NODE_OPTIONS: `--import=${pathToFileURL(preload).href}` },
    });
    assert.match(loadBoth().stderr, /loaded more than once/);
    writePreload(digest, true);
    assert.equal(loadBoth().stdout.trim(), "checked");
    writeFileSync(copy, source + "// changed");
    assert.match(loadBoth().stderr, /does not support .* build/);
    writePreload(digest);
    writeFileSync(target, 'export const result = "changed";\n');
    const changed = run();
    assert.notEqual(changed.status, 0);
    assert.match(changed.stderr, /does not support .* build/);
    writeFileSync(target, source + source);
    writePreload(createHash("sha256").update(source + source).digest("hex"));
    const ambiguous = run();
    assert.notEqual(ambiguous.status, 0);
    assert.match(ambiguous.stderr, /does not support .* build/);
    writeFileSync(target, source);
    writeFileSync(preload, `import { installVerifiedPatch, removeOwnPreload } from ${JSON.stringify(helper)};
      installVerifiedPatch({target:'/node_modules/fixture-agent/lib/index.mjs', variants:[
        {digest:'${"0".repeat(64)}',anchor:'unused',replacement:'other'},
        {digest:'${digest}',anchor:${JSON.stringify(source.trim())},
          replacement:'export const result = "checked";'}]});
      removeOwnPreload(import.meta.url);`);
    const selected = run();
    assert.equal(selected.status, 0, selected.stderr);
    assert.equal(JSON.parse(selected.stdout).result, "checked");
    for (const [patches, expected] of [
      [[{ anchor: 'export const', replacement: 'export let' },
        { anchor: '"raw"', replacement: '"checked"' }], 'checked'],
      [[{ anchor: 'export const', replacement: 'export let' },
        { anchor: 'const result', replacement: 'let result' }], 'overlap'],
      [[{ anchor: 'export const', replacement: 'export let' },
        { anchor: 'missing', replacement: 'changed' }], 'build'],
    ]) {
      writeFileSync(preload, `import { installVerifiedPatch, removeOwnPreload } from ${JSON.stringify(helper)};
        installVerifiedPatch({target:'/node_modules/fixture-agent/lib/index.mjs',
          digest:'${digest}',patches:${JSON.stringify(patches)}});removeOwnPreload(import.meta.url);`);
      const result = run();
      if (expected === 'checked') {
        assert.equal(result.status, 0, result.stderr);
        assert.equal(JSON.parse(result.stdout).result, expected);
      } else {
        assert.notEqual(result.status, 0);
        assert.match(result.stderr, new RegExp(expected));
      }
    }

  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});
