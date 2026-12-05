/** Gate the rc.5 tools registry after final content projection and before publication. */
import { installVerifiedPatch } from "../shared/js-runtime/module-patch.mjs";

const slot = '[Symbol.for("aw.deepseek.resultGate")]';
const prepare = "const created = this.createExecution(input);";
const finish = "this.cancellationResult(exec, postResult) : postResult)";
const preparationError = 'return next({\n\t\t\t\tkind: "final-result",\n\t\t\t\texec,\n\t\t\t\tresult: toolErrorResult(error)';
const publish = "this.notifyResult(exec, finalResult);\n\t\treturn finalResult;";
installVerifiedPatch({
  target: "/node_modules/@deepseek-ai/dsh-tools/lib/index.js",
  digest: "1e53932e7c4213ea24a7d87f06960b7a7702cb21f8a5741c97242b4a470a442a",
  patches: [
    { anchor: "var ToolRuntime = class extends Service {",
      replacement: `var ToolRuntime = class extends Service {
        ${slot} = { current: null, approvalDispatch: true, executions: new WeakMap() };` },
    // Pin the owner across scheduler stages, including plugin disposal during execution.
    { anchor: prepare, replacement: `${prepare}
      const slot = this${slot};
      if (slot.current) slot.executions.set(created.exec, { gate: slot.current });` },
    // A native pre-execute denial can bypass the plugin entirely. Rebuild its
    // message from the original string so unchecked post metadata stays local.
    { anchor: 'const denialInfo = decision.kind === "deny" ? decision.info : void 0;',
      replacement: `const owner = this${slot}.executions.get(exec);
        if (owner) owner.denial = denialReason;
        const denialInfo = decision.kind === "deny" ? decision.info : void 0;` },
    // Preserve the native cancellation category when a pre listener propagates
    // the caller's abort reason. Independent preparation errors keep precedence.
    { anchor: preparationError, replacement: preparationError.replace("toolErrorResult(error)",
      `this${slot}.executions.has(exec) && this.callerCancelled(exec) && error === exec.signal.reason
        ? this.cancellationResult(exec) : toolErrorResult(error)`) },
    { anchor: "state.bodyInvoked = true;",
      replacement: `this${slot}.executions.get(exec)?.gate.dispatch?.(exec, tool);
        state.bodyInvoked = true;` },
    { anchor: finish, replacement: finish.slice(0, -1) + ", true)" },
    { anchor: "finishScheduledExecution(exec, result) {",
      replacement: "finishScheduledExecution(exec, result, afterPost = false) {" },
    // A native projection error replaces even an already checked post decision.
    ...["materializedResult", "finalResult"].map(name => {
      const anchor = name + " = this.materializeFinalResult(toolErrorResult(error));";
      return { anchor, replacement: "afterPost = false; " + anchor };
    }),
    { anchor: publish, replacement: `const executions = this${slot}.executions;
      const { gate, denial } = executions.get(exec) ?? {};
      if (!gate) { ${publish} }
      executions.delete(exec);
      const publishChecked = (checked) => {
        const result = checked === finalResult ? finalResult : this.materializeFinalResult(checked);
        this.notifyResult(exec, result);
        return result;
      };
      const fallback = () => {
        if (this.callerCancelled(exec)) {
          const cancelled = this.cancellationResult(exec);
          if (!finalResult.isError ||
              (finalResult.error?.info?.code === cancelled.error.info.code &&
               finalResult.error.message === cancelled.error.message &&
               finalResult.content.length === 1 && finalResult.content[0].type === "text" &&
               finalResult.content[0].text === cancelled.content[0].text))
            return cancelled;
        }
        if (afterPost && typeof denial === "string" && finalResult.isError &&
            finalResult.error?.message === denial && finalResult.content.length === 1 &&
            finalResult.content[0].type === "text" && finalResult.content[0].text === "Error: " + denial)
          return { isError: true, error: { message: denial },
            content: [{ type: "text", text: "Error: " + denial }] };
      };
      if (!afterPost) return publishChecked(gate.skipped(exec, finalResult, fallback));
      return gate.after(exec, finalResult, fallback).then(checked => publishChecked(
        !checked.isError && this.callerCancelled(exec) ? this.cancellationResult(exec, checked) : checked
      ));` },
  ],
});

// Bash resolves its shell spec after native permission, escalation and around
// listeners. Check the resolved spec before foreground execution or job start.
const dispatch = '[Symbol.for("aw.deepseek.bashDispatch")]';
installVerifiedPatch({
  target: "/node_modules/@deepseek-ai/dsh-tool-bash/lib/index.js",
  digest: "a1215d7bcaf82c0755be48321ef6bb45075f1cb33296d6263009e9d10fd596f6",
  patches: [
    { anchor: "return defineTool({", replacement: "const tool = defineTool({" },
    { anchor: "presentResult: presentBashResult\n\t\t});",
      replacement: `presentResult: presentBashResult });
        tool.execute${dispatch} = true;
        return tool;` },
    ...['return {\n\t\t\t\t\t\tkind: "background",', "let attached;",
      "const result = await (await ctx.shell.execute(spec)).result();"].map(anchor => ({
      anchor, replacement: `exec${dispatch}?.(spec);\n${anchor}`,
    })),
  ],
});
