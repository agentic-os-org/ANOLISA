/** Run one observe-only command Hook. The CLI owns all decisions and execution. */
import { Instance } from "@anolisa/aw-sdk";
import {
  LanguageSource,
  confirmSourceRoutes,
  sourceCapabilities,
} from "@anolisa/aw-sdk/sources";

async function readCallback() {
  const chunks = [];
  let bytes = 0;
  for await (const chunk of process.stdin) {
    bytes += chunk.length;
    if (bytes > 1024 * 1024) throw new Error("Oversized Hook input");
    chunks.push(chunk);
  }
  const decoder = new TextDecoder("utf-8", { fatal: true });
  return JSON.parse(decoder.decode(Buffer.concat(chunks)));
}

export async function observeCommand(events, mapCallback) {
  try {
    const endpoint = process.argv[2];
    if (!endpoint) throw new Error("Missing AW socket");
    const { sessionId, emit } = mapCallback(await readCallback());
    // SourceSession would otherwise generate an ID local to this process.
    if (typeof sessionId !== "string" || !sessionId.trim())
      throw new Error("Missing native session ID");

    const capabilities = sourceCapabilities(events);
    for (const event of events) capabilities.events[event] = ["observe"];
    const instance = new Instance({
      endpoint,
      target: "app",
      availability: "required",
      environment: {},
      capabilities,
      install: (routes) => confirmSourceRoutes(capabilities, routes),
    });
    const source = new LanguageSource(instance, { ownsInstance: true });
    try {
      await source.connect();
      await source.withSession({ sessionId }, emit);
    } finally {
      await source.close();
    }
  } catch {
    // CLI error output can appear in the session. Never echo the payload.
    process.stderr.write("AW could not observe the Hook callback.\n");
    process.exitCode = 1;
  }
}
