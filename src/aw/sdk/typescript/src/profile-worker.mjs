/** The synchronous JS surface blocks the application thread while AW RPC runs here. */
import { once } from "node:events";
import { AwError } from "./transport.mjs";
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
let cleanupFailure;

async function release(key) {
  const session = requests.get(key);
  requests.delete(key);
  await session?.close();
}

parentPort.on("message", async ({ operation, args, port, wait }) => {
  let active;
  function respond(reply) {
    if (active && !admittedTaskId(active.task)) reply.fallback = active.fallback;
    port.postMessage(reply);
  }
  const cancel = new AbortController();
  port.once("message", () => {
    cancel.abort();
    if (operation === "acquire")
      release(args[0]).catch((error) => { cleanupFailure ??= error; });
  });
  try {
    let value;
    if (operation === "close") {
      startup.abort();
      const binding = await opening.catch((error) => {
        if (error.code === "source_cleanup_unconfirmed") throw error;
      });
      await binding?.source.close(...args);
      if (cleanupFailure) throw cleanupFailure;
    } else {
      const { session, acquire } = await opening;
      if (operation === "prepare") {
        value = profileStatus(session);
      } else if (operation === "acquire") {
        const active = await acquire(cancel.signal);
        // A cancellation can arrive before acquisition has published its key.
        if (cancel.signal.aborted) {
          try { await active.close(); } catch (error) { cleanupFailure ??= error; }
          cancel.signal.throwIfAborted();
        }
        requests.set(args[0], active);
        value = profileStatus(active);
      } else if (operation === "threadBinding") {
        // Only the worker owns the live Task. Check it again even for after-only tools.
        active = session ?? requests.get(args.shift());
        const task = active?.task;
        if (!active?.fallback) {
          if (active?.closed || !args[0] || admittedTaskId(task) !== args[0])
            throw new AwError("tid_carrier_session_unacknowledged");
          task.signal?.throwIfAborted();
          value = {
            cwd: task.cwd,
            adapter: task.instance.options.capabilities.adapter,
            binding_id: task.instance.options.target,
            instance_id: task.connection.handle.binding.instance_id,
          };
        }
      } else if (operation === "release") {
        await release(args[0]);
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
    // The caller closes its end after reading the reply or posting a late cancel.
    if (operation !== "acquire") port.close();
  }
});
