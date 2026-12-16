/** Install the selected launch-scoped gates before Gateway modules load. */
import { readFileSync } from "node:fs";
import { removeOwnPreload } from "../shared/js-runtime/module-patch.mjs";

const settings = JSON.parse(readFileSync(process.env.OPENCLAW_CONFIG_PATH, "utf8"));
const { hooks } = settings.plugins.entries["aw-native-hooks"].config;
if (hooks.final?.length) await import("./final-preload.mjs");
if (hooks["compact.before"]?.length) await import("./compact-preload.mjs");
removeOwnPreload(import.meta.url);
