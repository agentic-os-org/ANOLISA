/** Serve trusted file requests in a worker with its own connected SDK instance. */
import { on } from "node:events";
import { closeSync, constants, fstatSync, openSync, readFileSync } from "node:fs";
import { parentPort } from "node:worker_threads";

function read(path) {
  let fd;
  try {
    fd = openSync(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    if (!fstatSync(fd).isFile()) return { error: "not_regular_file" };
    return { bytes: readFileSync(fd) };
  } catch (error) {
    return { error: error.code };
  } finally {
    if (fd !== undefined) closeSync(fd);
  }
}

export async function serveFileReads(instance, carrier) {
  for await (const [job] of on(parentPort, "message", { close: ["close"] })) {
    if (job === null) return;
    const { sessionId, sessionEpoch, path } = job;
    const task = await instance.task();
    let result;
    try {
      // Only file errors permit reuse. A carrier failure stops this worker.
      result = carrier.runToolSync(task, sessionId, sessionEpoch, () => read(path));
    } finally {
      await task.close();
    }
    parentPort.postMessage(result);
  }
}
