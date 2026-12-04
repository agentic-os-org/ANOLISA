/** Bind the rc.5 committed call to its frozen ToolExecution and native approval. */
import { isAbsolute, sep } from "node:path";
import { AwError, checkNativeApprovalInput, SingleUseAcpOptions } from "../../../typescript/src/client.mjs";

const bashDispatch = Symbol.for("aw.deepseek.bashDispatch");
const cancelled = () => ({ outcome: { outcome: "cancelled" } });
const key = (session, call) => JSON.stringify([session, call]);
function matches(selectors, name) {
  return selectors?.some((value) =>
    ["*", name, "native:deepseek-harness:*", `native:deepseek-harness:${name}`].includes(value),
  );
}

export function createApprovals(mode) {
  const pending = new Map();
  return {
    async requestPermission(params, signal) {
      if (!(signal instanceof AbortSignal) || signal.aborted) return cancelled();
      const ticket = pending.get(key(params.sessionId, params.toolCall?.toolCallId));
      if (!ticket || ticket.claimed) return cancelled();
      ticket.claimed = true;
      try {
        const choices = SingleUseAcpOptions.fromNative(params.options);
        const decision = await ticket.answer(signal);
        if (signal.aborted) return cancelled();
        ticket.granted = decision === "allow_once";
        return choices.response(decision);
      } catch {
        return cancelled();
      }
    },
    install(ctx, lookup) {
      const directory = ctx.workingDirectory;
      if (!ctx.approval || !directory) throw new AwError("deepseek_approval_services_required");
      const live = new WeakMap();
      // Consume only facts observed during this Task. A direct registry call or
      // nested call has no top-level agent-loop argument string to authorize.
      const calls = ctx.on("session/event", (session, event) => {
        const binding = lookup(session.id);
        if (!binding?.interactive) return;
        if (event.type === "tool/result") {
          binding.calls.delete(event.data.message.toolCallId);
          return;
        }
        if (event.type !== "tool/call") return;
        const { callId, name, arguments: raw } = event.data;
        if (!binding.selected(name)) return;
        if (binding.calls.size >= 512) return;
        binding.calls.set(callId, binding.calls.has(callId) ? null : { session, name, raw });
      });
      const permission = ctx.on(
        "approval/request",
        async (req, next) => {
          const binding = lookup(req.agent.id);
          if (!binding?.permission(req.toolName)) return next();
          const call = binding.calls.get(req.callId);
          if (
            !call ||
            call.exec?.agent !== req.agent ||
            call.name !== req.toolName ||
            !call.expectPermission ||
            call.asked
          )
            return "rejected";
          call.asked = true;
          const answer = async (signal) => {
            if (!call.current()) return "cancelled";
            const decision = await binding.decide(
              call.payload,
              req.reason,
              AbortSignal.any([req.signal, call.exec.signal, signal].filter(Boolean)),
            );
            if (decision === "allow_once") await directory.ensure(req.agent, req.signal);
            return call.current() ? decision : "cancelled";
          };
          if (mode === "cordis") {
            const decision = await answer();
            call.granted = decision === "allow_once";
            return call.granted ? "allowed-once" : decision === "reject_once" ? "rejected" : "cancelled";
          }
          const id = key(req.agent.id, req.callId);
          if (pending.has(id)) return "cancelled";
          const ticket = { answer };
          pending.set(id, ticket);
          try {
            const outcome = await next();
            call.granted = outcome === "allowed-once" && ticket.granted === true && call.current();
            return outcome === "allowed-once" && !call.granted ? "rejected" : outcome;
          } finally {
            pending.delete(id);
          }
        },
        { prepend: true },
      );
      return {
        async prepare(exec, record) {
          const binding = record.binding;
          if (!binding.selected(exec.name)) return;
          const call = binding.calls.get(exec.callId);
          if (
            !call ||
            exec.name !== "bash" ||
            exec.parent !== undefined ||
            call.exec ||
            call.session !== exec.agent.session ||
            call.name !== exec.name
          )
            throw new AwError("deepseek_approval_call_unverified");
          call.exec = exec;
          const { agent, callId, arguments: input } = exec;
          if (!Object.isFrozen(input)) throw new AwError("deepseek_approval_input_unverified");
          checkNativeApprovalInput(call.raw, input);
          const sessionCwd = await directory.ensure(exec.agent, exec.signal);
          if (typeof sessionCwd !== "string" || !isAbsolute(sessionCwd))
            throw new AwError("deepseek_approval_cwd_unverified");
          const workdir = input.workdir;
          const cwd =
            workdir === undefined ? sessionCwd : isAbsolute(workdir) ? workdir : sessionCwd + sep + workdir;
          call.payload = { ...record.payload, raw_input_json: call.raw, cwd };
          record.payload = call.payload;
          call.current = () =>
            exec.agent === agent &&
            exec.arguments === input &&
            exec.callId === callId &&
            exec.name === call.name &&
            binding.calls.get(callId) === call &&
            lookup(agent.id) === binding &&
            !binding.signal?.aborted &&
            !exec.signal.aborted &&
            directory.get(call.session) === sessionCwd;
          live.set(exec, call);
        },
        async decision(exec, decision) {
          const call = live.get(exec);
          if (call) {
            if (decision.kind === "allow") await directory.ensure(exec.agent, exec.signal);
            call.nativeDenied = ["cancel", "deny"].includes(decision.kind);
            call.expectPermission = decision.kind === "ask" && lookup(exec.agent.id)?.permission(exec.name);
          }
          return decision;
        },
        guard(exec) {
          const call = live.get(exec);
          if (call && (call.nativeDenied || !call.current() || (call.expectPermission && !call.granted)))
            return "AW approval no longer covers this execution";
        },
        dispatch(exec, tool) {
          const call = live.get(exec);
          if (!call) return;
          if (!tool.execute[bashDispatch]) throw new AwError("deepseek_bash_dispatch_unverified");
          Object.defineProperty(exec, bashDispatch, { value(spec) {
            if (!call.current() || spec.workdir !== call.payload.cwd)
              throw new AwError("deepseek_approval_cwd_changed");
          } });
        },
        dispose() {
          calls();
          permission();
          pending.clear();
        },
      };
    },
  };
}

export function approvalBinding(hooks, routes) {
  const before =
    routes["tool.before"]?.approval_timeout_ms && hooks.filter((h) => h.event === "tool.before" && h.ask);
  const prompt = hooks.find((h) => h.event === "permission.request" && h.step === "$aw.permission");
  const permission = (name) => matches(prompt?.event_tools, name);
  return {
    interactive: Boolean(before || prompt),
    calls: new Map(),
    permission,
    selected: (name) =>
      permission(name) || before?.some((h) => matches(h.event_tools, name) && matches(h.step_tools, name)),
  };
}
