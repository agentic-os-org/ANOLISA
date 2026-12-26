/** Configuration-driven public Hooks with task admission at the first protected boundary. */
export { createQoderBashBridge } from "./bash.mjs";
import { loadConfiguration } from "../../../typescript/src/configuration.mjs";
import { Admission, AwError, Instance } from "../../../typescript/src/client.mjs";
import {
  qoderOptions,
  qoderProfile,
  qoderCapabilities,
  qoderInstallRoutes,
} from "../../../../crates/aw-adapter/native/qoder-sdk/sdk.mjs";
export { qoderOptions, qoderProfile, qoderCapabilities, qoderInstallRoutes };

import { hookEnvironment, queryIterator, closeQueries } from "./query.mjs";

/** Bind a connected MCP client to a fresh resident SDK server for one Query. */
export async function createQoderRemoteMcpServer(bridge, {
  server, tools, callTool, ...options
}) {
  if (typeof bridge?.createRemoteMcpServer !== "function" || typeof callTool !== "function" ||
      !Array.isArray(tools))
    throw new Error("Remote MCP requires a resident bridge, tool descriptors and callTool");
  return bridge.createRemoteMcpServer({
    ...options, name: server, tools: tools.map(tool => ({ ...tool })),
  }, (tool, input, signal) => callTool({ server, tool, arguments: input }, { signal }));
}

/** Select wiring from a trusted descriptor or AW's offline configuration parser. */
export async function createQoderBridge({
  configFile,
  descriptorFile,
  target,
  query,
  availability = "native_fallback",
  executable = "aw",
  attachTimeoutMs = 5000,
  cwd = process.cwd(),
  environment = process.env,
}) {
  if (typeof query !== "function")
    throw new AwError("qoder_bridge_configuration_required");
  if (!Number.isInteger(attachTimeoutMs) || attachTimeoutMs < 100 || attachTimeoutMs > 60000)
    throw new AwError("invalid_attach_timeout");
  const clean = hookEnvironment(environment);
  const {
    inputEnabled,
    sessionStartEnabled,
    toolPolicy,
    availability: configuredAvailability,
    target: selected,
    endpoint,
  } = await loadConfiguration({
    configFile,
    descriptorFile,
    profile: qoderProfile,
    target,
    executable,
    environment: clean,
  });
  const capabilities = qoderCapabilities(inputEnabled, sessionStartEnabled);
  const supported = Object.keys(capabilities.events);
  if (availability === "native_fallback" && configuredAvailability === "required")
    throw new AwError("sdk_required_policy_conflict");
  const pending = new Set();
  let closed = false;
  const instance = new Instance({
    endpoint,
    target: selected,
    cwd,
    environment: clean,
    availability,
    reconnectMs: 100,
    capabilities,
    install(routes) {
      if (!qoderInstallRoutes(routes, inputEnabled, sessionStartEnabled)) return false;
      // A Query's native subscriptions and detached guards are fixed at creation.
      if (toolPolicy) {
        for (const hook of routes.hooks) {
          if (!hook.event.startsWith("tool.")) continue;
          const installed = toolPolicy[hook.event]?.[hook.assurance];
          if (!installed || !(hook.step_tools ?? ["*"]).every(
            tool => installed.includes("*") || installed.includes(tool),
          )) throw new AwError("qoder_bridge_reinstall_required");
        }
      }
      return true;
    },
  });
  // Preinstall the routes before Query creation; registration stays deployment-owned.
  instance.listen();
  return {
    get state() {
      return instance.state;
    },
    get lastError() {
      return instance.lastError;
    },
    query(input) {
      if (closed) throw new AwError("instance_closed");
      const options = input.options ?? {};
      const lazy = new Admission(instance, {
        events: supported,
        toolPolicy,
        timeoutMs: attachTimeoutMs,
        cwd: options.cwd ?? cwd,
        environment: hookEnvironment({ ...clean, ...options.env }),
      });
      const integration = qoderOptions(lazy, options);
      let session;
      try {
        session = integration.bind(query({ ...input, options: integration.options }));
      } catch (error) {
        void lazy.closeAttached();
        throw error;
      }
      let closing;
      const close = () => {
        closing ??= (async () => {
          // Cancel admission first; stop native callbacks before releasing their Scope.
          lazy.cancel();
          try {
            await session.close();
          } finally {
            try {
              await lazy.closeAttached();
            } finally {
              pending.delete(close);
            }
          }
        })();
        return closing;
      };
      pending.add(close);
      return new Proxy(session, {
        get(object, key) {
          if (key === "close") return close;
          if (key === Symbol.asyncIterator)
            return () => queryIterator(object, close);
          const value = Reflect.get(object, key, object);
          return typeof value === "function" ? value.bind(object) : value;
        },
      });
    },
    async close() {
      closed = true;
      await closeQueries(pending, { close: () => instance.closeAttached() });
    },
  };
}
