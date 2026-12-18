/** Drive acknowledged closes on the same native ACP session and AW binding. */
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createRequire } from "node:module";
import { join } from "node:path";
import { Readable, Writable } from "node:stream";
import { pathToFileURL } from "node:url";
import { LanguageSource } from "../../../../../sdk/typescript/src/sources.mjs";
import { openDeepSeekAcpSession } from "../../../../../sdk/typescript-adapters/deepseek-harness/src/acp.mjs";

const [npm, cwd, endpoint] = process.argv.slice(2);
const packages = createRequire(join(npm, "package.json"));
const { client, methods, ndJsonStream } = await import(pathToFileURL(packages.resolve("@agentclientprotocol/sdk")));
const dsh = spawn(join(npm, "node_modules/.bin/dsh"), ["--profile", "acp", "--patch", join(cwd, "patch.json")], {
  cwd, env: { PATH: process.env.PATH, HOME: cwd, DSH_HOME: join(cwd, "home"),
    DSH_AGENTS_HOME: join(cwd, "agents"), DSH_TELEMETRY_DISABLED: "1" }, stdio: ["pipe", "pipe", "inherit"],
});
const exited = once(dsh, "exit");
const source = LanguageSource.create({ endpoint, target: "app", events: ["session.end"], availability: "required" });
try {
  const { agent } = client({ name: "aw-acp-close" })
    .onRequest(methods.client.session.requestPermission, async () => ({ outcome: { outcome: "cancelled" } }))
    .onNotification(methods.client.session.update, async () => {})
    .connect(ndJsonStream(Writable.toWeb(dsh.stdin), Readable.toWeb(dsh.stdout)));
  const init = await agent.request(methods.agent.initialize, { protocolVersion: 1, clientCapabilities: {} });
  assert.ok(init.agentCapabilities.sessionCapabilities.close);
  assert.ok(init.agentCapabilities.sessionCapabilities.resume);
  assert.equal(await source.connect(), true);
  await source.withSession({ sessionId: "owner" }, async observer => {
    const params = { cwd, mcpServers: [] };
    const first = await openDeepSeekAcpSession(agent, observer, { ...params, sessionId: undefined });
    const resume = () => openDeepSeekAcpSession(agent, observer, { ...params, sessionId: first.sessionId });
    const resumeActive = await Promise.allSettled([resume(), resume()]);
    for (const result of resumeActive) {
      assert.equal(result.status, "rejected");
      assert.equal(result.reason.code, -32602);
      assert.match(result.reason.message, /already active/);
    }
    const end = first.close();
    assert.equal(first.close(), end);
    assert.deepEqual(await end, {});
    const competing = await Promise.allSettled([resume(), resume()]);
    const winners = competing.filter(result => result.status === "fulfilled");
    const losers = competing.filter(result => result.status === "rejected");
    assert.equal(winners.length, 1);
    assert.equal(losers.length, 1);
    assert.equal(losers[0].reason.code, -32602);
    assert.match(losers[0].reason.message, /already active/);
    const resumed = winners[0].value;
    assert.equal(resumed.sessionId, first.sessionId);
    await first.close();
    assert.deepEqual(await resumed.close(), {});

    const stale = await openDeepSeekAcpSession(agent, observer, params);
    await agent.request(methods.agent.session.close, { sessionId: stale.sessionId });
    await assert.rejects(stale.close(), { code: -32602 });
    console.log(JSON.stringify({ session_id: first.sessionId }));
  });
} finally {
  try {
    await source.close();
  } finally {
    dsh.stdin.end();
    dsh.kill("SIGTERM");
    await exited;
  }
}
