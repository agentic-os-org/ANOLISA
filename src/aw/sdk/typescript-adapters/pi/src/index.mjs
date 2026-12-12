/** Application-owned Pi worker using the common SDK Instance, Task and configuration. */
import { realpath } from "node:fs/promises";
import { extname, isAbsolute } from "node:path";
import { AwError, degradesAttachment, Instance } from "../../../typescript/src/client.mjs";
import { loadConfiguration } from "../../../typescript/src/configuration.mjs";
import { Scope } from "../../../../crates/aw-adapter/native/pi/scope.mjs";
import { TaskScope } from "../../../typescript/src/task-scope.mjs";
import {
  packages,
  loadWorker,
} from "../../../../crates/aw-adapter/native/pi/entrypoint.mjs";
import { runWorker } from "../../../../crates/aw-adapter/native/pi/resident.mjs";
import {
  approvalRelease,
  piApprovalProfile,
  piProfile,
  piModelProfile,
  strictOutputRelease,
  workerBinding,
} from "../../../../crates/aw-adapter/native/pi/sdk.mjs";

/** Run an existing Pi worker factory and publish its cooperative attach listener. */
export async function runPiWorker({
  application,
  args = [],
  configFile,
  descriptorFile,
  target,
  executable = "aw",
  attachTimeoutMs = 5000,
  automatic = false,
  modelRequests = false,
  onApprovalRequested,
}) {
  if (
    typeof application !== "string" ||
    !isAbsolute(application) ||
    extname(application) !== ".mjs"
  )
    throw new AwError("pi_application_required");
  if (
    !Number.isInteger(attachTimeoutMs) ||
    attachTimeoutMs < 100 ||
    attachTimeoutMs > 60000
  )
    throw new AwError("invalid_attach_timeout");
  if (typeof automatic !== "boolean")
    throw new AwError("invalid_automatic_option");

  if (typeof modelRequests !== "boolean" || (modelRequests && onApprovalRequested))
    throw new AwError("pi_model_profile_unavailable");
  application = await realpath(application);
  // Resolve wiring before importing the business factory and Pi packages.
  const configured = await loadConfiguration({
    configFile,
    descriptorFile,
    target,
    executable,
    profile: onApprovalRequested ? piApprovalProfile : modelRequests ? piModelProfile : piProfile,
    requiresService: true,
  });
  // Unattached workers may answer text prompts before their first Task policy arrives.
  if (configured.modelEnabled && !modelRequests)
    throw new AwError("pi_model_profile_unavailable");
  const installed = packages(application);
  if (onApprovalRequested !== undefined &&
      (typeof onApprovalRequested !== "function" || !approvalRelease(installed)))
    throw new AwError("pi_approval_profile_unavailable");
  if (onApprovalRequested) await import("../../../../crates/aw-adapter/native/pi/responses.mjs");
  const strictOutput = strictOutputRelease(installed);
  const { worker, sdk, core, modelStream } = await loadWorker(
    application,
    args,
    installed,
    strictOutput,
  );
  if (modelRequests !== Boolean(modelStream))
    throw new AwError("pi_model_stream_mismatch");
  const binding = workerBinding({
    worker,
    modelStream,
    inputEnabled: configured.inputEnabled,
    interactive: Boolean(onApprovalRequested),
    strictOutput,
  });
  const instance = new Instance({
    endpoint: configured.endpoint,
    target: configured.target,
    availability: configured.availability,
    toolPolicy: configured.toolPolicy,
    capabilities: binding.capabilities,
    onApprovalRequested,
    // Give Task release and event cleanup the same bound as the native bridge.
    timeoutMs: 6000,
    reconnectMs: 100,
    install: binding.install,
  });
  try {
    await runWorker(worker, sdk, core, args, {
      startup: binding.startup,
      modelStream,
      createScope: () => new PiAttachment(instance, attachTimeoutMs, configured.inputEnabled),
      ready: () => instance.listen({ automatic }),
    });
  } finally {
    await instance.closeAttached();
  }
}

// Pi owns prompt lifetime. The remote invocation ledger can become unusable
// independently, including while Pi is delivering an already executed tool.
class PiAttachment extends Scope {
  constructor(instance, timeoutMs, inputEnabled) {
    super({});
    this.remote = new TaskScope(instance, { timeoutMs });
    this.inputEnabled = inputEnabled;
    this.unknownPolicy = true;
    this.invocationLimit = 512;
  }

  async reserve() {}
  async release() {}

  check() {
    if (this.closed || this.failed || this.pid !== process.pid)
      throw new Error("AW Pi session is closed or unavailable");
  }

  get attached() {
    return !this.remote.failed && this.remote.admission?.attached === true;
  }

  async open(cwd, environment) {
    try {
      await this.remote.open(cwd, environment, { attached: true });
      this.snapshot = await this.remote.policy();
    } catch (error) {
      this.remote.invalidate();
      this.startupRoutes = this.remote.admission?.startupRoutes;
      this.unknownPolicy = !this.startupRoutes;
      // Startup tool selectors can still govern tools while the Task is offline.
      if (!error?.unavailable && error?.code !== "attachment_unavailable" &&
          !degradesAttachment(this.remote.instance, error)) throw error;
    }
  }

  async policy() { return this.snapshot; }

  async acknowledge() {
    if (!this.snapshot) return;
    try {
      await this.remote.acknowledge();
      this.invocationLimit = this.remote.invocationLimit;
      this.unknownPolicy = false;
    } catch { this.retire(); }
  }

  retire() {
    process.stderr.write("AW Pi session attachment retired\n");
    this.remote.invalidate();
  }

  begin() {
    super.begin();
    if (this.attached) {
      try { this.remote.begin(); }
      catch { this.retire(); }
    }
  }

  async drain() {
    try {
      if (this.remote.running) await this.remote.drain();
    } catch { this.retire(); }
    finally { await super.drain(); }
  }

  async validate() {
    this.check();
    if (this.attached) {
      try { await this.remote.validate(); }
      catch { this.retire(); }
    }
  }

  register(...args) { return this.remote.register(...args); }

  async finish(call) {
    try { await this.remote.finish(call); }
    catch { this.retire(); }
  }

  approvalInput(...args) { return this.remote.approvalInput(...args); }
  nextSubmission() { return this.remote.nextSubmission(); }
  invoke(...args) { return this.remote.invoke(...args); }
  command(...args) { return this.remote.command(...args); }

  async closeOwned() {
    this.closed = true;
    try { await this.remote.close(); }
    catch { process.stderr.write("AW Pi attachment release failed\n"); }
  }
}
