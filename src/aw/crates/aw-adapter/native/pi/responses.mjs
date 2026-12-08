/** Retain the exact Responses item independently decoded at toolcall_end. */
import { installVerifiedPatch } from "../shared/js-runtime/module-patch.mjs";

const variants = [
  ["7006d5fc69946078ae4113906bd251d0387f148e06756a2670e00807a0aa8744",
    'slot.block.arguments = parseStreamingJson(item.arguments || slot.block.partialJson || "{}");'],
  ["aff96f7cf1bbb4ffb1a9c2366620dfbedaa5e8b667a0c5f89d726428e3006d77",
    "Object.assign(slot.block, parseToolCallArguments(item.arguments || slot.block.partialJson));"],
  ["00796997da00cd4cb77ae8c1c4bb92a3d4a4a4dd5bea18524de7173e4f877e4c",
    "Object.assign(slot.block, slot.input.arguments.finish());"],
];

installVerifiedPatch({
  target: "/node_modules/@earendil-works/pi-ai/dist/api/openai-responses-shared.js",
  variants: variants.map(([digest, anchor]) => ({
    digest, anchor, replacement: `${anchor}
      if (slot.block.name === "bash" && typeof item.arguments === "string")
        Object.defineProperty(slot.block, Symbol.for("aw.pi.rawArguments"), { value: item.arguments });`,
  })),
});
