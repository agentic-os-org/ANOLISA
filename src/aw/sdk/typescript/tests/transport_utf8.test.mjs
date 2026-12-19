import test from "node:test";
import assert from "node:assert/strict";
import net from "node:net";
import fs from "node:fs/promises";
import { EventEmitter } from "node:events";
import { syncBuiltinESMExports } from "node:module";
import { resolve } from "node:path";

const responseStart = Buffer.from(
  '{"api_version":"aw-service/v1alpha7","identity":{"generation":"g","config_revision":"r"},"error":null,"result":{"text":"',
);

function responseBody(bytes) {
  return Buffer.concat([responseStart, bytes, Buffer.from('"}}')]);
}

test("rpc decodes UTF-8 replies strictly", async (t) => {
  const origLstat = fs.lstat;
  const origCreateConnection = net.createConnection;
  const hadGeteuid = typeof process.geteuid === "function";
  if (!hadGeteuid) process.geteuid = () => 1000;

  let body;
  try {
    fs.lstat = async () => ({
      uid: process.geteuid(),
      mode: 0o600,
      isDirectory: () => true,
      isSocket: () => true,
    });
    net.createConnection = () => {
      const socket = new EventEmitter();
      socket.destroy = () => {};
      socket.end = () => socket.emit("end");
      socket.write = () => {
        const size = Buffer.alloc(4);
        size.writeUInt32BE(body.length);
        const split = responseStart.length + 1;
        socket.emit("data", Buffer.concat([size, body.subarray(0, split)]));
        socket.emit("data", body.subarray(split));
      };
      queueMicrotask(() => socket.emit("connect"));
      return socket;
    };
    syncBuiltinESMExports();

    const { rpc } = await import("../src/transport.mjs");
    const request = () => rpc(resolve("dummy.sock"), null, { method: "status" }, 1000);
    for (const [label, bytes] of [
      ["invalid byte", [0xff]],
      ["truncated multibyte sequence", [0xe4, 0xb8]],
      ["lone continuation byte", [0x80]],
      ["overlong encoding", [0xc0, 0xaf]],
      ["encoded surrogate", [0xed, 0xa0, 0x80]],
    ]) {
      await t.test(label, async () => {
        body = responseBody(Buffer.from(bytes));
        await assert.rejects(request(), { code: "invalid_response" });
      });
    }

    await t.test("valid CJK and emoji across socket chunks", async () => {
      const text = "\u4e2d\u6587\u{1f680}";
      body = responseBody(Buffer.from(text));
      assert.equal((await request()).result.text, text);
    });

    await t.test("leading BOM", async () => {
      body = Buffer.concat([Buffer.from([0xef, 0xbb, 0xbf]), responseBody(Buffer.from("ok"))]);
      await assert.rejects(request(), { code: "invalid_response" });
    });
  } finally {
    fs.lstat = origLstat;
    net.createConnection = origCreateConnection;
    if (!hadGeteuid) delete process.geteuid;
    syncBuiltinESMExports();
  }
});
