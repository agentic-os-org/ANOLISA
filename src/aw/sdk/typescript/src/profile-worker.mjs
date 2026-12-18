/** The synchronous JS surface blocks the application thread while AW RPC runs here. */
import { once } from "node:events";
import { admittedTaskId } from "./execution-context.mjs";
import { MessageChannel, parentPort, workerData } from "node:worker_threads";
import {
  openProfileConnection,
  packProfileError,
  profileStatus,
  unpackProfileError,
} from "./profile-connection.mjs";

const startup = new AbortController();
const { options, checks, wake } = workerData;
function notify() {
  Atomics.add(wake, 0, 1);
  Atomics.notify(wake, 0);
}

async function checkInstalled() {
  const { port1, port2 } = new MessageChannel();
  try {
    checks.postMessage(port2, [port2]);
    notify();
    const [error] = await once(port1, "message", {
      signal: AbortSignal.timeout(options.session.timeoutMs),
    });
    if (error) throw unpackProfileError(error);
  } finally {
    port1.close();
  }
}

const opening = openProfileConnection(options, startup.signal, checkInstalled);
opening.catch(() => {});
const requests = new Map();
parentPort.on("message", async ({ operation, args, port, wait }) => {
  let active;
  function respond(reply) {
    if (active && !admittedTaskId(active.task)) reply.fallback = active.fallback;
    port.postMessage(reply);
  }
  const cancel = new AbortController();
  port.on("message", () => cancel.abort());
  try {
    let value;
    if (operation === "close") {
      startup.abort();
      const binding = await opening.catch((error) => {
        if (error.code === "source_cleanup_unconfirmed") throw error;
      });
      await binding?.source.close(...args);
    } else {
      const { session, acquire } = await opening;
      if (operation === "prepare") {
        value = profileStatus(session);
      } else if (operation === "acquire") {
        const active = await acquire(cancel.signal);
        requests.set(args[0], active);
        value = profileStatus(active);
      } else if (operation === "release") {
        const active = requests.get(args[0]);
        requests.delete(args[0]);
        await active?.close();
      } else {
        active = session ?? requests.get(args.shift());
        const options = { ...args.at(-1), signal: cancel.signal };
        value = await active[operation](...args.slice(0, -1), options);
      }
    }
    respond({ value });
  } catch (error) {
    respond({ error: packProfileError(error) });
  } finally {
    if (wait) notify();
    port.close();
  }
});
