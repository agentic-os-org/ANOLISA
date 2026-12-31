import { copyFile, mkdir, readFile, rm, writeFile } from "node:fs/promises";

const root = new URL("../", import.meta.url);
const dist = new URL("dist/", root);
const native = new URL("../../../crates/aw-adapter/native/", root);
await rm(dist, { recursive: true, force: true });
await mkdir(new URL("native/openclaw/approvals/", dist), { recursive: true });
await mkdir(new URL("native/shared/js-runtime/", dist), { recursive: true });
await copyFile(new URL("../../../../../LICENSE", root), new URL("LICENSE", dist));
await copyFile(new URL("src/index.d.ts", root), new URL("index.d.ts", dist));
for (const file of ["index.mjs", "approvals.mjs", "spawn.mjs"]) {
  const source = (await readFile(new URL("src/" + file, root), "utf8"))
    .replace("../../../typescript/src/client.mjs", "@anolisa/aw-sdk")
    .replace("../../../typescript/src/configuration.mjs", "@anolisa/aw-sdk/configuration")
    .replaceAll("../../../../crates/aw-adapter/native/", "./native/");
  await writeFile(new URL(file, dist), source);
}
for (const file of ["openclaw/approvals/index.mjs", "openclaw/approvals/package.json",
  "openclaw/approvals/openclaw.plugin.json", "shared/js-runtime/module-patch.mjs"])
  await copyFile(new URL(file, native), new URL("native/" + file, dist));
