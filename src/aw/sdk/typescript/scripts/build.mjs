/** Package the framework-free core SDK and shared Scope runtime helpers. */
import { mkdir, copyFile, rm, readFile, writeFile } from "node:fs/promises";
import { pathToFileURL } from "node:url";

const root = new URL("../", import.meta.url);
// Isolated consumers build into a fresh directory without touching the shared dist.
const destination = process.argv[2];
const output = destination ? pathToFileURL(destination + "/") : new URL("dist/", root);
if (!destination) await rm(output, { recursive: true, force: true });
await mkdir(output);

await mkdir(new URL("vendor/es-module-lexer/", output), { recursive: true });

for (const file of [
  "vendor/es-module-lexer/lexer.mjs",
  "vendor/es-module-lexer/LICENSE",
  "client.mjs",
  "approval.mjs",
  "admission.mjs",
  "async-publication.mjs",
  "configuration.mjs",
  "codex-gateway.mjs",
  "codex-gateway.d.ts",
  "codex-worker.mjs",
  "codex-worker.d.ts",
  "codex-worker-rpc.mjs",
  "codex-worker-approval.mjs",
  "codex-worker-lifecycle.py",
  "deployment.mjs",
  "execution-context.mjs",
  "transport.mjs",
  "control.mjs",
  "source-profile.mjs",
  "source-mutation.mjs",
  "sources.mjs",
  "profile-eval.mjs",
  "profile-loader.mjs",
  "profile-patch.mjs",
  "profile-set.mjs",
  "profile-callable.mjs",
  "profile-connection.mjs",
  "profile-worker.mjs",
  "profile-call.mjs",
  "profile-source.mjs",
  "profile-source.d.ts",
  "profile-preload.mjs",
  "profile-preload.d.ts",
  "index.d.ts",
  "sources.d.ts",
  "configuration.d.ts",
  "task-scope.d.ts",
  "tid-carrier.mjs",
  "tid-carrier.d.ts",
  "tid-carrier.c",
  "qoder.d.ts",
  "pi.d.ts",
])
  await copyFile(new URL(`src/${file}`, root), new URL(file, output));

await copyFile(
  new URL("../../../../LICENSE", root),
  new URL("LICENSE", output),
);

// Packaged compatibility shims delegate only to installed optional adapter packages.
for (const file of ["qoder.mjs", "pi.mjs"]) {
  const source = await readFile(new URL(`src/${file}`, root), "utf8");
  const packaged = source.replace(
    /\/\* DEV_FALLBACK_START \*\/[\s\S]*?\/\* DEV_FALLBACK_END \*\//g,
    "",
  );
  await writeFile(new URL(file, output), packaged);
}

// Both helpers use the same native contracts in source and installed packages.
for (const file of ["task-scope.mjs", "source-helpers.mjs"])
  await writeFile(
    new URL(file, output),
    (await readFile(new URL(`src/${file}`, root), "utf8")).replaceAll(
      "../../../crates/aw-adapter/native/",
      "./native/",
    ),
  );

await mkdir(new URL("native/shared/", output), { recursive: true });
for (const file of ["scope.mjs", "transport.mjs", "tool-hooks.mjs"])
  await copyFile(
    new URL(`../../crates/aw-adapter/native/shared/${file}`, root),
    new URL(`native/shared/${file}`, output),
  );

await copyFile(
  new URL("../../../../providers/agent-sec-core/include/tid_session_abi.h", root),
  new URL("tid_session_abi.h", output),
);
