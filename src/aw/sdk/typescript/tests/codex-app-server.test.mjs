import assert from "node:assert/strict";
import test from "node:test";
import { forwardCodexResponses, gatewayArgs, reviewedHookTrust } from "../src/codex-gateway.mjs";

test("each gateway dispatch scrubs the complete AW result and its replay", () => {
  const item = { type: "function_call_output", call_id: "a", output: "left credential [MASK] right" };
  const request = { input: [{ type: "message", content: [] }, item, { ...item, type: "custom_tool_call_output" }] };
  for (let attempt = 0; attempt < 2; attempt++) {
    const sent = forwardCodexResponses(request, value => value.replace("credential", "[redacted]"),
      (payload, counts) => {
        assert.deepEqual(counts, { scanned: 2, changed: 2 });
        return payload;
      });
    assert.equal(sent.input[1].output, "left [redacted] [MASK] right");
    assert.equal(sent.input[2].output, sent.input[1].output);
    assert.equal(item.output, "left credential [MASK] right");
  }
});

const png = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYGAAAAAEAAH2FzhVAAAAAElFTkSuQmCC";

test("text blocks are scrubbed in order across string and array results", () => {
  const output = [{ type: "input_text", text: "one credential" }, { type: "input_text", text: "two" }];
  const input = [
    { type: "function_call_output", output },
    { type: "custom_tool_call_output", output: "three" },
    { type: "custom_tool_call_output", output },
  ];
  const seen = [];
  const checked = forwardCodexResponses({ input }, text => {
    seen.push(text);
    return text.replace("credential", "[redacted]");
  }, (payload, counts) => {
    assert.deepEqual(counts, { scanned: 5, changed: 2 });
    return payload.input;
  });
  assert.deepEqual(seen, ["one credential", "two", "three", "one credential", "two"]);
  assert.deepEqual(checked[0].output, [{ type: "input_text", text: "one [redacted]" }, output[1]]);
  assert.deepEqual(checked[2].output, checked[0].output);
  assert.equal(output[0].text, "one credential");
});

test("inline images require opt-in and accompanying text is always scrubbed", () => {
  const image = { type: "input_image", image_url: png, detail: "high" };
  const output = [{ type: "input_text", text: "credential" }, image, { type: "input_text", text: "public" }];
  const checked = forwardCodexResponses({ input: [{ type: "function_call_output", output }] },
    text => text.replace("credential", "[redacted]"), (payload, counts) => {
      assert.deepEqual(counts, { scanned: 2, changed: 1 });
      return payload.input[0].output;
    }, { allowImageOutput: true });
  assert.deepEqual(checked, [{ type: "input_text", text: "[redacted]" }, image, output[2]]);
  const imageOnly = { input: [{ type: "custom_tool_call_output", output: [{ type: "input_image", image_url: png }] }] };
  forwardCodexResponses(imageOnly, assert.fail, (payload, counts) => {
    assert.deepEqual(payload, imageOnly);
    assert.deepEqual(counts, { scanned: 0, changed: 0 });
  }, { allowImageOutput: true });
  assert.throws(() => forwardCodexResponses(imageOnly, String, assert.fail),
    /Unsupported Codex tool result/);
  assert.throws(() => forwardCodexResponses(imageOnly, String, assert.fail, { allowImageOutput: false }),
    /Unsupported Codex tool result/);
});

test("an invalid content block prevents dispatch of the entire request", () => {
  for (const part of [
    null, false, "credential", [], {}, { type: "input_text" }, { type: "input_text", text: {} },
    { type: "input_text", text: "ok", extra: "credential" }, { type: "input_file", file_id: "id" },
    { type: "input_image", file_id: "id" }, { type: "input_image", image_url: { url: png } },
    { type: "input_image", image_url: png, caption: "credential" },
    { type: "input_image", image_url: png, detail: "credential" },
    ...["", "https://example.org/image.png", "data:text/plain;base64,dGV4dA==",
      "data:image/png;base64,dGV4dA==", png + "\n", png + "!", png.replace("png", "jpeg")]
      .map(image_url => ({ type: "input_image", image_url })),
  ]) {
    const output = [{ type: "input_text", text: "ok" }, part];
    assert.throws(() => forwardCodexResponses({ input: [{ type: "function_call_output", output }] },
      String, assert.fail, { allowImageOutput: true }), /Unsupported Codex tool result/);
  }
});

test("a failed scrub on a later text block stops dispatch and hides the scrubber error", () => {
  const output = [{ type: "input_text", text: "ok" }, { type: "input_text", text: "last" }];
  const request = { input: [{ type: "custom_tool_call_output", output }] };
  for (const [fail, message] of [
    [() => { throw new Error("sensitive error"); }, "Codex credential scrubber unavailable"],
    [() => ({}), "Invalid Codex credential scrubber reply"],
  ]) {
    assert.throws(() => forwardCodexResponses(request, text => text === "last" ? fail() : text,
      assert.fail), { message });
  }
});

test("scalar and array outputs share the same result metadata checks", () => {
  for (const type of ["function_call_output", "custom_tool_call_output"]) {
    for (const output of ["ok", [{ type: "input_text", text: "ok" }]]) {
      for (const status of ["in_progress", "completed", "incomplete"]) {
        const request = { input: [{ type, id: "item", call_id: "call", status, output }] };
        assert.deepEqual(forwardCodexResponses(request, String, checked => checked), request);
      }
      for (const field of ["id", "call_id", "status"]) {
        const invalid = [null, 7, false, ["value"], { nested: "value" }];
        if (field === "status") invalid.push("unrecognized");
        for (const value of invalid) {
          const request = { input: [{ type, output, [field]: value }] };
          assert.throws(() => forwardCodexResponses(request, assert.fail, assert.fail),
            /Unsupported Codex tool result/);
        }
      }
    }
  }
});

test("malformed, opaque or unavailable result scrubbing stops the entire send", () => {
  const good = { type: "function_call_output", output: "value" };
  let sent = 0;
  for (const [request, scrub] of [
    [{ input: [good], previous_response_id: "old" }, String],
    [{ input: [good], conversation: {} }, String],
    [{ input: [good, { ...good, output: [] }] }, String],
    [{ input: [good, { ...good, duplicate: "value" }] }, String],
    [{ input: [good, { type: "future_result" }] }, String],
    [{ input: [good] }, () => { throw new Error("sensitive error"); }],
    [{ input: [good] }, () => null],
    [{ input: [good] }, undefined],
  ]) assert.throws(() => forwardCodexResponses(request, scrub, () => sent++), /Codex/);
  assert.equal(sent, 0);
});

test("new home uses approved hashes and a literal local gateway", () => {
  const pins = Object.fromEntries(["user_prompt_submit", "pre_tool_use", "post_tool_use"].map(
    key => [key, "sha256:" + "a".repeat(64)]));
  const settings = reviewedHookTrust('/new/"home', pins);
  assert.equal(settings.split("trusted_hash").length, 4);
  assert.ok(settings.includes(JSON.stringify('/new/"home/hooks.json:post_tool_use:0:0')));
  for (const event of ["session_start", "stop"]) {
    const pin = "sha256:" + "b".repeat(64);
    const trust = reviewedHookTrust("/new", { ...pins, [event]: pin });
    assert.ok(trust.includes(`[hooks.state."/new/hooks.json:${event}:0:0"]\ntrusted_hash = "${pin}"`));
    assert.throws(() => reviewedHookTrust("/new", { ...pins, [event]: undefined }));
    assert.throws(() => reviewedHookTrust("/new", { ...pins, [event]: "invalid" }));
  }
  assert.throws(() => reviewedHookTrust("/new", {}));
  assert.throws(() => reviewedHookTrust("relative", pins));
  const options = { provider: "gateway", name: "Local Gateway", envKey: "LOCAL_CODEX_GATEWAY_KEY" };
  assert.ok(gatewayArgs(9090, options).includes('model_providers.gateway.base_url="http://127.0.0.1:9090/v1"'));
  for (const port of [0, 65536, "8080", 1.5]) assert.throws(() => gatewayArgs(port, options));
});

test("gateway settings bind one provider and admit only credential environment names", () => {
  const options = { provider: "local-v2_test", name: "Local \\ 网关", envKey: "ROUTE_2_KEY" };
  const prefix = "model_providers.local-v2_test";
  assert.deepEqual(gatewayArgs(1234, options), [
    "-c", `${prefix}.name=${JSON.stringify(options.name)}`,
    "-c", `${prefix}.base_url="http://127.0.0.1:1234/v1"`,
    "-c", `${prefix}.env_key="ROUTE_2_KEY"`,
    "-c", `${prefix}.wire_api="responses"`,
    "-c", `${prefix}.supports_websockets=false`,
  ]);
  assert.doesNotThrow(() => gatewayArgs(1, { ...options, provider: "a".repeat(64), envKey: "A".repeat(64) }));
  const invalid = {
    provider: ["", "A", "0gateway", "a.b", "a/b", "a".repeat(65), "a\n"],
    name: ["", '"quoted"', "one'two", "one\ntwo", "\u0085", "\ud800"],
    envKey: ["", "lower", "A-B", "A".repeat(65), "_KEY", "A\n", "HOME", "PATH",
      "LD_PRELOAD", "CODEX_HOME", "AW_SOCKET", "PYTHONPATH", "NODE_OPTIONS", "HTTPS_PROXY"],
  };
  for (const [field, values] of Object.entries(invalid)) {
    for (const value of values)
      assert.throws(() => gatewayArgs(1234, { ...options, [field]: value }), /Invalid Codex gateway/);
  }
});
