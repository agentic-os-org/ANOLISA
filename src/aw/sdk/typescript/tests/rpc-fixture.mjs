/** One framed request per connection. Tests control reply timing and socket closure. */
import { once } from "node:events";
import { chmod, mkdtemp, readFile, rm } from "node:fs/promises";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";

export const contract = JSON.parse(
  await readFile(new URL("../../tests/fixtures/contract.json", import.meta.url)),
);

export async function listenRpc(endpoint, handle, options = {}) {
  const sockets = new Set();
  const listener = createServer(options, (socket) => {
    sockets.add(socket);
    socket.on("close", () => sockets.delete(socket));
    let data = Buffer.alloc(0);
    socket.on("data", (chunk) => {
      data = Buffer.concat([data, chunk]);
      if (data.length < 4 || data.length < data.readUInt32BE() + 4) return;
      handle(JSON.parse(data.subarray(4)), socket, (reply, end = true) => {
        if (socket.destroyed) return;
        const body = Buffer.from(JSON.stringify({ api_version: contract.service_protocol, ...reply }));
        const size = Buffer.alloc(4);
        size.writeUInt32BE(body.length);
        const frame = Buffer.concat([size, body]);
        if (end) socket.end(frame);
        else socket.write(frame);
      });
    });
  });
  const stop = async () => {
    for (const socket of sockets) socket.destroy();
    if (listener.listening) await new Promise((resolve) => listener.close(resolve));
  };
  try {
    listener.listen(endpoint);
    await once(listener, "listening");
    await chmod(endpoint, 0o600);
  } catch (error) {
    await stop();
    throw error;
  }
  return stop;
}

export async function rpcServer(handle, options) {
  const directory = await mkdtemp(join(tmpdir(), "aw-sdk-wire-"));
  const endpoint = join(directory, "aw.sock");
  let stop;
  try {
    stop = await listenRpc(endpoint, (request, socket, send) => {
      socket.on("error", () => {});
      handle(request, socket, send);
    }, options);
  } catch (error) {
    await rm(directory, { recursive: true, force: true });
    throw error;
  }
  return {
    endpoint,
    async close() {
      await stop();
      await rm(directory, { recursive: true, force: true });
    },
  };
}
