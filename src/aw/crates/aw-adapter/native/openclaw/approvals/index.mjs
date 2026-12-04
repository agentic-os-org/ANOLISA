/** The foreground application's preload owns the SDK connection and presenter. */
export default {
  id: "aw-native-hooks",
  name: "AW single-use exec approvals",
  register(api) {
    const register = globalThis[Symbol.for("aw.openclaw.registerExecApprovalHooks")];
    if (typeof register !== "function") throw Error("OpenClaw exec approvals require the application preload");
    register(api);
  },
};
