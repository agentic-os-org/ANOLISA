// Run the upstream AW Node writer inside the fixture's restricted PID namespace.
import { readFileSync, readSync, writeSync } from "node:fs";
import { pathToFileURL } from "node:url";

const fd = Number(process.argv[2]);
const options = JSON.parse(process.argv[3]);
const { connectSightSessionWriterSync } = await import(pathToFileURL(options.node_module));
const instanceId = "fixture-runtime";
const writer = connectSightSessionWriterSync({
  socketPath: options.endpoint,
  peerUid: 0,
  registrationId: options.registration_id,
  instanceKey: options.instance_key,
  awInstanceId: instanceId,
});

const send = (result) => writeSync(fd, JSON.stringify(result));
send({ mapped: true });
const buffer = Buffer.alloc(16384);
for (;;) {
  const size = readSync(fd, buffer);
  if (!size) break;
  const request = JSON.parse(buffer.toString("utf8", 0, size));
  if (request.action === "stop") {
    writer(null);
    writer.close();
    send({ closed: true });
    break;
  }
  if (request.action === "mark") {
    if (!writer({ instanceId, sessionKey: request.session_key })) throw Error("marker failed");
    send({});
  } else if (request.action === "read") {
    try {
      send({ value: readFileSync(request.path, "utf8") });
    } catch (error) {
      send({ errno: -error.errno });
    }
  } else {
    throw Error("unexpected fixture command");
  }
}
