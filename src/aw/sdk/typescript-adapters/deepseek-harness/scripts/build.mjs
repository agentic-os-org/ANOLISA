import { copyFile, mkdir, readFile, rm, writeFile } from "node:fs/promises";
const root = new URL("../", import.meta.url);
const dist = new URL("dist/", root);
await rm(dist, { recursive: true, force: true });
await mkdir(new URL("native/shared/js-runtime/", dist), { recursive: true });
await mkdir(new URL("native/deepseek-harness/", dist), { recursive: true });
for (const file of ["index.d.ts", "acp.d.ts", "acp.mjs", "native-turns.mjs"])
  await copyFile(new URL("src/" + file, root), new URL(file, dist));
await copyFile(new URL("../../../../../LICENSE", root), new URL("LICENSE", dist));
for (const file of ["index.mjs", "approvals.mjs"]) {
  const entry = (await readFile(new URL("src/" + file, root), "utf8"))
    .replace("../../../typescript/src/client.mjs", "@anolisa/aw-sdk")
    .replace("../../../typescript/src/configuration.mjs", "@anolisa/aw-sdk/configuration")
    .replaceAll("../../../../crates/aw-adapter/native/", "./native/");
  await writeFile(new URL(file, dist), entry);
}
for (const file of ["deepseek-harness/hooks.mjs", "deepseek-harness/callback.mjs",
  "deepseek-harness/tool-hooks.mjs", "shared/tool-hooks.mjs",
  "deepseek-harness/result-preload.mjs", "shared/js-runtime/module-patch.mjs"])
  await copyFile(new URL("../../../crates/aw-adapter/native/" + file, root), new URL("native/" + file, dist));
