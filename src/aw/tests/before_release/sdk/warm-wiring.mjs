import { Admission, Instance } from "@anolisa/aw-sdk";
import { loadConfiguration } from "@anolisa/aw-sdk/configuration";
import {
  qoderProfile,
  qoderCapabilities,
  qoderInstallRoutes,
  qoderOptions,
} from "@anolisa/aw-sdk-qoder";

export async function listen(
  configFile,
  descriptorFile,
  environment = process.env,
) {
  const clean = { ...environment };
  delete clean.QODER_PERSONAL_ACCESS_TOKEN;
  const wiring = await loadConfiguration({
    configFile,
    descriptorFile,
    target: "qoder",
    profile: qoderProfile,
    executable: "/usr/bin/aw",
    environment: clean,
  });
  const { inputEnabled, sessionStartEnabled } = wiring;
  const capabilities = qoderCapabilities(inputEnabled, sessionStartEnabled);
  const instance = new Instance({
    endpoint: wiring.endpoint,
    target: wiring.target,
    availability: wiring.availability,
    environment: clean,
    reconnectMs: 100,
    capabilities,
    install: (routes) =>
      qoderInstallRoutes(routes, inputEnabled, sessionStartEnabled),
  });
  instance.listen();
  return {
    instance,
    prepare(nativeOptions) {
      const env = { ...clean, ...nativeOptions.env };
      delete env.QODER_PERSONAL_ACCESS_TOKEN;
      const admission = new Admission(instance, {
        events: Object.keys(capabilities.events),
        timeoutMs: 5000,
        cwd: nativeOptions.cwd,
        environment: env,
      });
      return { admission, integration: qoderOptions(admission, nativeOptions) };
    },
  };
}
