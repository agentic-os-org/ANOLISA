//! OpenAI token data extraction

use super::super::data::{MessageTokenData, ResponseTokenData, TokenData};
use super::utils::extract_model_from_json;
use crate::analyzer::message::{OpenAIParser, ResponsesReasoningReplay, ResponsesToolCalls};
use serde_json::Value;

/// Extract token data from OpenAI format JSON
pub fn extract_token_data(
    request_json: Option<&Value>,
    response_json: Option<&Value>,
) -> Option<TokenData> {
    let model = extract_model_from_json(request_json, response_json)
        .unwrap_or_else(|| "unknown".to_string());

    let mut token_data = TokenData::new("openai", model);
    let mut has_content = false;

    // Extract from request
    if let Some(req) = request_json {
        // Extract messages across Chat Completions (`messages`), Responses API
        // (`input` + `instructions`), DashScope native, Gemini, and `/v1/completions`.
        if let Some((messages, instructions)) = crate::parser::llm::extract_messages_view(req) {
            if let Some(inst) = instructions.filter(|text| !text.is_empty()) {
                token_data.request_messages.push(MessageTokenData {
                    role: "system".to_string(),
                    content: inst,
                });
                has_content = true;
            }
            for msg in &messages {
                if let Some((role, content)) = extract_message(msg) {
                    token_data
                        .request_messages
                        .push(MessageTokenData { role, content });
                    has_content = true;
                }
            }
        }

        // Extract tools
        if let Some(tools) = crate::parser::llm::extract_tools_view(req) {
            for tool in tools {
                if let Ok(tool_str) = serde_json::to_string(&tool) {
                    token_data.tools.push(tool_str);
                    has_content = true;
                }
            }
        }
    }

    // Extract from response using shared logic
    if let Some((content, reasoning, tool_calls)) = extract_response_content(response_json) {
        if !content.is_empty() {
            token_data
                .response_content
                .push(ResponseTokenData { content });
            has_content = true;
        }
        if let Some(r) = reasoning {
            token_data.reasoning_content = Some(r);
            has_content = true;
        }
        for tool_call in tool_calls {
            token_data.tool_calls.push(tool_call);
            has_content = true;
        }
    }

    if has_content { Some(token_data) } else { None }
}

/// OpenAI sends `arguments` as JSON text. Only inside a Qoder envelope does the
/// gateway also send a complete object there; every other provider keeps the
/// previous text-only read so its estimate is unchanged.
fn tool_arguments(func: &Value, is_qoder: bool) -> String {
    match func.get("arguments") {
        Some(Value::String(text)) => text.clone(),
        Some(object) if is_qoder => object.to_string(),
        _ => String::new(),
    }
}

/// Extract response content from OpenAI format response JSON
///
/// Returns a tuple of (content, reasoning_content, tool_calls)
/// - content: The main response text
/// - reasoning_content: Optional reasoning/thinking content
/// - tool_calls: Vec of formatted tool call strings "name: arguments"
pub fn extract_response_content(
    response_json: Option<&Value>,
) -> Option<(String, Option<String>, Vec<String>)> {
    let resp = response_json?;
    let envelope = crate::parser::llm::unwrap_qoder_envelope(resp);
    let is_qoder = envelope.is_some();
    let resp = envelope.as_ref().unwrap_or(resp);

    let mut content = String::new();
    let mut reasoning = None;
    let mut tool_calls = Vec::new();
    let mut has_data = false;

    if let Some(choices) = resp.get("choices").and_then(|c| c.as_array()) {
        for choice in choices {
            // Support both "message" (standard response) and "delta" (SSE streaming) formats
            let msg_or_delta = message_or_delta(choice);

            if let Some(msg) = msg_or_delta {
                // Extract content
                if let Some(c) = msg.get("content").and_then(|c| c.as_str()) {
                    if !c.is_empty() {
                        content.push_str(c);
                        has_data = true;
                    }
                }

                // A refusal answer arrives in `refusal` while `content` stays
                // null (`delta.refusal` on a stream, `message.refusal` in a
                // whole body), so without this arm a refused call counted no
                // output tokens in the manual counters and the drain estimate.
                if let Some(r) = msg.get("refusal").and_then(|r| r.as_str()) {
                    if !r.is_empty() {
                        content.push_str(r);
                        has_data = true;
                    }
                }

                // Extract reasoning_content
                if let Some(r) = msg.get("reasoning_content").and_then(|r| r.as_str()) {
                    if !r.is_empty() {
                        // For SSE chunks, accumulate reasoning content
                        reasoning = match reasoning {
                            Some(existing) => Some(existing + r),
                            None => Some(r.to_string()),
                        };
                        has_data = true;
                    }
                }

                // Extract tool_calls - only extract function name and arguments
                if let Some(calls) = msg.get("tool_calls").and_then(|t| t.as_array()) {
                    for tool_call in calls {
                        if let Some(func) = tool_call.get("function") {
                            let name = func.get("name").and_then(|n| n.as_str()).unwrap_or("");
                            let arguments = tool_arguments(func, is_qoder);
                            let tool_content = format!("{name}: {arguments}");
                            if !tool_content.is_empty() {
                                tool_calls.push(tool_content);
                                has_data = true;
                            }
                        }
                    }
                }

                // SysOM's Copilot streams spell the same tool calls
                // `message.tool_use` — an array of {index, id, type,
                // function: {name, arguments}} — instead of `tool_calls`.
                // Without this arm a SysOM tool call counted zero tool
                // tokens in the manual counters and the drain estimate;
                // the calls arrive whole on cumulative snapshots, whose
                // repetition the merge layer already handles like the
                // snapshot's text.
                if let Some(calls) = msg.get("tool_use").and_then(|t| t.as_array()) {
                    for tool_call in calls {
                        if let Some(func) = tool_call.get("function") {
                            let name = func.get("name").and_then(|n| n.as_str()).unwrap_or("");
                            let arguments =
                                func.get("arguments").and_then(|a| a.as_str()).unwrap_or("");
                            let tool_content = format!("{name}: {arguments}");
                            if !tool_content.is_empty() {
                                tool_calls.push(tool_content);
                                has_data = true;
                            }
                        }
                    }
                }
            } else if let Some(text) = choice.get("text").and_then(|t| t.as_str()) {
                // Legacy `/v1/completions` answers put the generated text
                // directly on the choice, without a `message` or `delta`
                // object. The path is an admitted LLM endpoint, so without
                // this arm a stream that reported no usage counted zero
                // output tokens for the text it generated.
                if !text.is_empty() {
                    content.push_str(text);
                    has_data = true;
                }
            }
        }
    }

    if has_data {
        return Some((content, reasoning, tool_calls));
    }

    // Anthropic streams carry the assistant output in `delta` events and in
    // `content[]` blocks. Without these arms the manual counters recorded a
    // real answer as zero output tokens (and the drain estimate as empty),
    // because nothing here recognised the protocol.
    if let Some(delta) = resp.get("delta") {
        match delta.get("type").and_then(|t| t.as_str()) {
            Some("text_delta") => {
                if let Some(text) = delta.get("text").and_then(|t| t.as_str()) {
                    if !text.is_empty() {
                        content.push_str(text);
                        has_data = true;
                    }
                }
            }
            Some("thinking_delta") => {
                if let Some(thinking) = delta.get("thinking").and_then(|t| t.as_str()) {
                    if !thinking.is_empty() {
                        reasoning = match reasoning {
                            Some(existing) => Some(existing + thinking),
                            None => Some(thinking.to_string()),
                        };
                        has_data = true;
                    }
                }
            }
            _ => {}
        }
    }
    if let Some(blocks) = resp.get("content").and_then(|c| c.as_array()) {
        for block in blocks {
            match block.get("type").and_then(|t| t.as_str()) {
                Some("text") => {
                    if let Some(text) = block.get("text").and_then(|t| t.as_str()) {
                        if !text.is_empty() {
                            content.push_str(text);
                            has_data = true;
                        }
                    }
                }
                Some("tool_use") => {
                    let name = block.get("name").and_then(|n| n.as_str()).unwrap_or("");
                    let arguments = block
                        .get("input")
                        .map(|i| i.to_string())
                        .unwrap_or_default();
                    if !name.is_empty() {
                        tool_calls.push(format!("{name}: {arguments}"));
                        has_data = true;
                    }
                }
                _ => {}
            }
        }
    }

    if has_data {
        return Some((content, reasoning, tool_calls));
    }

    // OpenAI Responses API SSE chunks have a different shape — top-level
    // "type" tags such as `response.output_text.delta` carry text in
    // `delta` / `text`, while `response.output_item.done` embeds the
    // assistant message under `item.content[].text`. Extract text from
    // the kinds that contribute to assistant output tokens.
    if let Some(ty) = resp.get("type").and_then(|t| t.as_str()) {
        match ty {
            "response.output_text.delta" => {
                if let Some(d) = resp.get("delta").and_then(|d| d.as_str()) {
                    if !d.is_empty() {
                        return Some((d.to_string(), None, Vec::new()));
                    }
                }
            }
            "response.output_text.done" => {
                if let Some(t) = resp.get("text").and_then(|t| t.as_str()) {
                    if !t.is_empty() {
                        return Some((t.to_string(), None, Vec::new()));
                    }
                }
            }
            // A refusal is the model's answer for that call: it arrives in
            // `delta` while `content` stays empty, and the closing event
            // repeats it in `refusal` (the same shape the message parser
            // reads). Without these arms a refused Responses call counted no
            // output tokens in the manual counters and the drain estimate.
            "response.refusal.delta" => {
                if let Some(d) = resp.get("delta").and_then(|d| d.as_str()) {
                    if !d.is_empty() {
                        return Some((d.to_string(), None, Vec::new()));
                    }
                }
            }
            "response.refusal.done" => {
                if let Some(r) = resp.get("refusal").and_then(|r| r.as_str()) {
                    if !r.is_empty() {
                        return Some((r.to_string(), None, Vec::new()));
                    }
                }
            }
            "response.reasoning_text.delta" | "response.reasoning_summary_text.delta" => {
                if let Some(d) = resp.get("delta").and_then(|d| d.as_str()) {
                    if !d.is_empty() {
                        return Some((String::new(), Some(d.to_string()), Vec::new()));
                    }
                }
            }
            "response.output_item.done" => {
                if let Some(item) = resp.get("item") {
                    let (answer, thinking) = read_output_item(item);
                    if !answer.is_empty() || !thinking.is_empty() {
                        return Some((
                            answer,
                            (!thinking.is_empty()).then_some(thinking),
                            Vec::new(),
                        ));
                    }
                }
            }
            // Anthropic Messages streams text, thinking and tool input as
            // `content_block_delta` events, each carrying its own
            // `delta.type`. The drained-stream and analyze-chatml paths
            // aggregate the same shape, so leaving it unextracted makes the
            // callers count a response with content as zero output tokens.
            "content_block_delta" => {
                if let Some(delta) = resp.get("delta") {
                    match delta.get("type").and_then(|t| t.as_str()) {
                        Some("text_delta") => {
                            if let Some(text) = delta.get("text").and_then(|t| t.as_str()) {
                                if !text.is_empty() {
                                    return Some((text.to_string(), None, Vec::new()));
                                }
                            }
                        }
                        Some("thinking_delta") => {
                            if let Some(thinking) = delta.get("thinking").and_then(|t| t.as_str()) {
                                if !thinking.is_empty() {
                                    return Some((
                                        String::new(),
                                        Some(thinking.to_string()),
                                        Vec::new(),
                                    ));
                                }
                            }
                        }
                        Some("input_json_delta") => {
                            if let Some(partial) =
                                delta.get("partial_json").and_then(|t| t.as_str())
                            {
                                if !partial.is_empty() {
                                    return Some((String::new(), None, vec![partial.to_string()]));
                                }
                            }
                        }
                        _ => {}
                    }
                }
            }
            // A gateway may put the whole block payload on
            // `content_block_start` and send no deltas at all. The chatml
            // reader seeds its buffers from that event, and the live analyzer
            // does the same, but the manual counters recognised only the
            // deltas — so such a capture counted zero output tokens for an
            // answer that was fully present. The standard Anthropic stream
            // starts every block with an empty payload, where seeding is a
            // no-op; a tool_use's empty `input` object is the placeholder the
            // deltas replace and is not a body.
            "content_block_start" => {
                if let Some(block) = resp.get("content_block") {
                    match block.get("type").and_then(|t| t.as_str()) {
                        Some("text") => {
                            if let Some(text) = block.get("text").and_then(|t| t.as_str()) {
                                if !text.is_empty() {
                                    return Some((text.to_string(), None, Vec::new()));
                                }
                            }
                        }
                        Some("thinking") => {
                            if let Some(thinking) = block.get("thinking").and_then(|t| t.as_str()) {
                                if !thinking.is_empty() {
                                    return Some((
                                        String::new(),
                                        Some(thinking.to_string()),
                                        Vec::new(),
                                    ));
                                }
                            }
                        }
                        Some("tool_use") => {
                            let name = block.get("name").and_then(|n| n.as_str()).unwrap_or("");
                            let input = block.get("input").filter(|input| {
                                input.as_object().is_some_and(|object| !object.is_empty())
                            });
                            if !name.is_empty() {
                                let arguments = input.map(|i| i.to_string()).unwrap_or_default();
                                return Some((
                                    String::new(),
                                    None,
                                    vec![format!("{name}: {arguments}")],
                                ));
                            }
                        }
                        _ => {}
                    }
                }
            }
            // A Responses function call is announced by
            // `response.output_item.added` (which carries the name) and then
            // streamed as `response.function_call_arguments.delta` fragments.
            // The chat-completions and Anthropic arms already produce the
            // `name: arguments` text the manual counters tokenize, so these
            // two events keep that convention: the announcement contributes
            // `name: `, each fragment its raw partial JSON. Without them a
            // truncated stream that only made a tool call counted zero output
            // tokens. `response.function_call_arguments.done` and the
            // function-call `response.output_item.done` repeat the full
            // arguments and are deliberately not read here: the deltas already
            // delivered them, and counting both would double the call.
            "response.output_item.added" => {
                if let Some(item) = resp.get("item") {
                    match item.get("type").and_then(|t| t.as_str()) {
                        // A custom (freeform) tool is announced the same way as a
                        // function call; only the kind differs. The message parser
                        // and the chatml reader both accept it, so a captured
                        // turn that called one must count its name here too.
                        Some("function_call" | "custom_tool_call") => {
                            if let Some(name) = item.get("name").and_then(|n| n.as_str()) {
                                if !name.is_empty() {
                                    return Some((String::new(), None, vec![format!("{name}: ")]));
                                }
                            }
                        }
                        // Codex's `local_shell_call` names the tool implicitly
                        // and carries the whole argv in `action`. The live
                        // message parser and the collector already read it, so
                        // a shell-only turn must not count zero output tokens.
                        Some("local_shell_call") => {
                            if let Some(action) = item.get("action") {
                                return Some((
                                    String::new(),
                                    None,
                                    vec![format!("shell: {action}")],
                                ));
                            }
                        }
                        _ => {}
                    }
                }
            }
            // The two protocols stream a call's body under different event
            // names: `arguments` fragments for a function call, `input`
            // fragments for a custom one. Reading only the first meant a
            // truncated custom call kept its name and lost its body.
            "response.function_call_arguments.delta" | "response.custom_tool_call_input.delta" => {
                if let Some(delta) = resp.get("delta").and_then(|d| d.as_str()) {
                    if !delta.is_empty() {
                        return Some((String::new(), None, vec![delta.to_string()]));
                    }
                }
            }
            // Terminal Responses events carry the full `response.output[]`
            // snapshot (answer, refusal, reasoning, and tool calls).
            "response.completed" | "response.incomplete" => {
                if let Some(output) = resp
                    .get("response")
                    .and_then(|response| response.get("output"))
                    .and_then(Value::as_array)
                {
                    let (answer, thinking, calls) = extract_responses_output_items(output);
                    if !answer.is_empty() || !thinking.is_empty() || !calls.is_empty() {
                        return Some((answer, (!thinking.is_empty()).then_some(thinking), calls));
                    }
                }
            }
            _ => {}
        }
    }

    // Non-streaming OpenAI Responses API bodies carry their output items in a
    // top-level `output` array (disjoint from DashScope native's `output` object).
    if let Some(output) = resp.get("output").and_then(Value::as_array) {
        let (answer, thinking, calls) = extract_responses_output_items(output);
        if !answer.is_empty() || !thinking.is_empty() || !calls.is_empty() {
            return Some((answer, (!thinking.is_empty()).then_some(thinking), calls));
        }
    }

    // The DashScope/Bailian native envelope has no `choices[].delta`: the
    // payload rides a top-level `output` object (`output.text`, or
    // `output.choices[].message` for `result_format: message`), and native
    // streaming repeats the cumulative text on every chunk by default. The
    // drain merger reads it (`extract_dashscope_native_parts`), and the chatml
    // reader routes it too, but the manual counters recognized neither shape —
    // so a native capture counted zero output tokens.
    //
    // The cumulative/delta ambiguity is the drain merger's rule: a value that
    // extends the buffer replaces it, anything else appends.
    if let Some(output) = resp.get("output").filter(|o| o.is_object()) {
        let mut native_content = String::new();
        let mut native_reasoning = String::new();
        let mut native_calls: Vec<String> = Vec::new();
        let native_text = |content: &Value| -> String {
            if let Some(text) = content.as_str() {
                return text.to_string();
            }
            content
                .as_array()
                .map(|blocks| {
                    blocks
                        .iter()
                        .filter_map(|b| b.get("text").and_then(|t| t.as_str()))
                        .collect::<Vec<_>>()
                        .join("")
                })
                .unwrap_or_default()
        };
        if let Some(text) = output.get("text").and_then(|t| t.as_str()) {
            accumulate_native_text(&mut native_content, text);
        }
        for choice in output
            .get("choices")
            .and_then(|c| c.as_array())
            .map(|c| c.as_slice())
            .unwrap_or_default()
        {
            let Some(message) = choice.get("message") else {
                continue;
            };
            if let Some(content) = message.get("content") {
                accumulate_native_text(&mut native_content, &native_text(content));
            }
            if let Some(reasoning) = message.get("reasoning_content").and_then(|r| r.as_str()) {
                accumulate_native_text(&mut native_reasoning, reasoning);
            }
        }
        // This is one chunk's share of the calls. An incremental stream splits
        // the arguments, so `merge_response_output_text` folds native calls
        // across chunks itself instead of using these.
        let mut call_slots = std::collections::BTreeMap::new();
        collect_native_call_slots(resp, &mut call_slots);
        for (name, arguments) in call_slots.into_values() {
            if !name.is_empty() {
                native_calls.push(format!("{name}: {arguments}"));
            }
        }
        if !native_content.is_empty() || !native_reasoning.is_empty() || !native_calls.is_empty() {
            return Some((
                native_content,
                (!native_reasoning.is_empty()).then_some(native_reasoning),
                native_calls,
            ));
        }
    }

    // Gemini's `streamGenerateContent` chunks are standalone generation
    // payloads: there is no `choices` array and no `type` tag, the answer
    // streams as `candidates[].content.parts[].text`, thinking as the parts
    // marked `thought: true`, and calls as whole `parts[].functionCall`
    // objects. Every other reader knows the shape — the drain merger
    // (`merge_gemini_sse_chunks`), the SSE-reduce output predicate, and the
    // usage parser all handle it — but the manual counters did not, so a
    // Gemini capture counted no output tokens at all.
    if let Some(candidates) = resp.get("candidates").and_then(|c| c.as_array()) {
        let mut saw_part = false;
        for candidate in candidates {
            let Some(parts) = candidate
                .get("content")
                .and_then(|c| c.get("parts"))
                .and_then(|p| p.as_array())
            else {
                continue;
            };
            for part in parts {
                if let Some(text) = part.get("text").and_then(|t| t.as_str()) {
                    if !text.is_empty() {
                        saw_part = true;
                        if part.get("thought").and_then(|t| t.as_bool()) == Some(true) {
                            reasoning = match reasoning {
                                Some(existing) => Some(existing + text),
                                None => Some(text.to_string()),
                            };
                        } else {
                            content.push_str(text);
                        }
                    }
                }
                if let Some(call) = part.get("functionCall") {
                    let name = call.get("name").and_then(|n| n.as_str()).unwrap_or("");
                    if !name.is_empty() {
                        saw_part = true;
                        let arguments = call
                            .get("args")
                            .map(|args| args.to_string())
                            .unwrap_or_default();
                        tool_calls.push(format!("{name}: {arguments}"));
                    }
                }
            }
        }
        if saw_part {
            return Some((content, reasoning, tool_calls));
        }
    }

    None
}

/// Merge the assistant output of one SSE capture into
/// `(content, reasoning, tool_call_fragments)`.
///
/// [`extract_response_content`] returns the whole answer for the closing
/// `response.output_text.done` and `response.output_item.done` events in
/// addition to every `response.output_text.delta`, so a plain fold over a
/// complete capture counts the answer two or three times. Deltas are always
/// counted; a closing event is read only when the deltas for the buffer it
/// repeats are missing, which keeps late-joined captures (only the closing
/// events present) working.
pub(crate) fn merge_response_output_text(chunks: &[Value]) -> (String, String, Vec<String>) {
    let (responses_text, responses_refusal, _) =
        OpenAIParser::extract_responses_sse_text_channels(chunks);
    let mut reasoning_replay = ResponsesReasoningReplay::new(chunks);
    let mut responses_calls = ResponsesToolCalls::default();
    let mut orphan_responses_arg_deltas: Vec<(Option<String>, Option<u64>, String)> = Vec::new();

    let mut content = String::new();
    let mut reasoning = String::new();
    let mut tool_calls = Vec::new();
    // A snapshot's tool calls (e.g. `choices[].message.tool_calls`) are whole
    // and repeat what deltas delivered, so they are kept aside and used only
    // when no delta fragment carried any.
    let mut snapshot_tool_calls: Vec<String> = Vec::new();
    // Native calls may be split across chunks (`incremental_output=true`), so
    // the last chunk alone does not hold them.
    let mut native_calls = std::collections::BTreeMap::new();
    for chunk in chunks {
        collect_native_call_slots(chunk, &mut native_calls);
        match chunk.get("type").and_then(Value::as_str) {
            Some(
                "response.output_text.delta"
                | "response.output_text.done"
                | "response.refusal.delta"
                | "response.refusal.done",
            ) => {
                continue;
            }
            Some(
                "response.output_item.added"
                | "response.function_call_arguments.done"
                | "response.custom_tool_call_input.done",
            ) => {
                responses_calls.observe(chunk);
                continue;
            }
            Some(
                "response.function_call_arguments.delta" | "response.custom_tool_call_input.delta",
            ) => {
                let item_id = chunk.get("item_id").and_then(Value::as_str);
                let output_index = chunk.get("output_index").and_then(Value::as_u64);
                if !responses_calls.has_call(item_id, output_index) {
                    if let Some(delta) = chunk
                        .get("delta")
                        .and_then(Value::as_str)
                        .filter(|delta| !delta.is_empty())
                    {
                        orphan_responses_arg_deltas.push((
                            item_id.map(str::to_owned),
                            output_index,
                            delta.to_owned(),
                        ));
                    }
                }
                responses_calls.observe(chunk);
                continue;
            }
            Some("response.output_item.done") => {
                responses_calls.observe(chunk);
                if let Some(item) = chunk.get("item") {
                    if is_reasoning_item(item) {
                        if let Some(text) = reasoning_replay.take_closing_item_text(chunk) {
                            reasoning.push_str(&text);
                        }
                    }
                }
                continue;
            }
            Some("response.completed" | "response.incomplete") => {
                responses_calls.observe(chunk);
                if let Some(output) = chunk
                    .get("response")
                    .and_then(|response| response.get("output"))
                    .and_then(Value::as_array)
                {
                    for (index, item) in output.iter().enumerate() {
                        if item.get("type").and_then(Value::as_str) == Some("reasoning") {
                            if let Some(text) =
                                reasoning_replay.take_terminal_item_text(item, Some(index as u64))
                            {
                                reasoning.push_str(&text);
                            }
                        }
                    }
                }
                continue;
            }
            None if chunk.get("output").is_some_and(Value::is_array) => {
                responses_calls.observe(chunk);
                if let Some(output) = chunk.get("output").and_then(Value::as_array) {
                    let (answer, thinking, _) = extract_responses_output_items(output);
                    content.push_str(&answer);
                    reasoning.push_str(&thinking);
                }
                continue;
            }
            _ => {}
        }

        // A choice carrying `message` instead of `delta` speaks in cumulative
        // snapshots: each frame repeats the answer so far rather than an
        // increment (SysOM's Copilot stream sends nothing else, and an
        // OpenAI-compatible gateway's final frame is a whole `message`).
        // Appending such a frame once per captured chunk counted the answer
        // N times; accumulate it the way the SSE merger does — replace when
        // the snapshot extends what we have.
        let snapshot = carries_message_snapshot(chunk);
        if let Some((chunk_content, chunk_reasoning, chunk_tool_calls)) =
            extract_response_content(Some(chunk))
        {
            if !chunk_content.is_empty() {
                if snapshot {
                    accumulate_text(&mut content, &chunk_content);
                } else {
                    content.push_str(&chunk_content);
                }
            }
            if let Some(reasoning_chunk) = chunk_reasoning {
                if !reasoning_chunk.is_empty() {
                    if snapshot {
                        accumulate_text(&mut reasoning, &reasoning_chunk);
                    } else {
                        reasoning.push_str(&reasoning_chunk);
                    }
                }
            }
            if snapshot {
                snapshot_tool_calls = chunk_tool_calls;
            } else {
                for tool_call in chunk_tool_calls {
                    if !tool_call.is_empty() {
                        tool_calls.push(tool_call);
                    }
                }
            }
        }
    }
    content.push_str(&responses_text);
    content.push_str(&responses_refusal);
    for (item_id, output_index, delta) in orphan_responses_arg_deltas {
        let covered = if item_id.is_some() || output_index.is_some() {
            responses_calls.has_call(item_id.as_deref(), output_index)
        } else {
            !responses_calls.is_empty()
        };
        if !covered {
            tool_calls.push(delta);
        }
    }
    for (_, name, arguments) in responses_calls.into_calls() {
        tool_calls.push(format!("{name}: {arguments}"));
    }
    if tool_calls.is_empty() {
        tool_calls = if native_calls.is_empty() {
            snapshot_tool_calls
        } else {
            native_calls
                .into_values()
                .map(|(name, arguments)| format!("{name}: {arguments}"))
                .collect()
        };
    }

    (content, reasoning, tool_calls)
}

fn format_responses_tool_call_item(item: &Value) -> Option<String> {
    match item.get("type").and_then(Value::as_str) {
        Some("function_call" | "custom_tool_call") => {
            let name = item.get("name").and_then(Value::as_str).unwrap_or("");
            let arguments = item
                .get("arguments")
                .or_else(|| item.get("input"))
                .and_then(Value::as_str)
                .unwrap_or("");
            (!name.is_empty() || !arguments.is_empty()).then(|| format!("{name}: {arguments}"))
        }
        Some("local_shell_call") => {
            let name = item.get("name").and_then(Value::as_str).unwrap_or("shell");
            item.get("action").map(|action| format!("{name}: {action}"))
        }
        _ => None,
    }
}

fn extract_responses_output_items(output: &[Value]) -> (String, String, Vec<String>) {
    let mut answer = String::new();
    let mut thinking = String::new();
    let mut calls = Vec::new();
    for item in output {
        match item.get("type").and_then(Value::as_str) {
            Some("message" | "reasoning") => {
                let (item_answer, item_thinking) = read_output_item(item);
                answer.push_str(&item_answer);
                thinking.push_str(&item_thinking);
            }
            _ => {
                if let Some(call) = format_responses_tool_call_item(item) {
                    calls.push(call);
                }
            }
        }
    }
    (answer, thinking, calls)
}

/// Read a finished output item as `(answer text, thinking text)`.
///
/// A `message` item carries the answer in its `content[]` parts (a refusal
/// part keeps it in `refusal`), while a `reasoning` item carries its thinking
/// there (parts typed `reasoning_text`) and, for the summary-only shape, in
/// `summary[]`. The live message parser
/// keeps the two buffers apart; reading every part as answer text made a
/// drained capture count the thinking as answer text and, once the closing
/// item repeated the deltas, twice over.
fn read_output_item(item: &Value) -> (String, String) {
    let text_of = |field: &str| -> String {
        item.get(field)
            .and_then(Value::as_array)
            .map(|parts| {
                parts
                    .iter()
                    // A refusal part keeps the answer in `refusal`, not `text`.
                    .filter_map(|part| {
                        part.get("text")
                            .or_else(|| part.get("refusal"))
                            .and_then(Value::as_str)
                    })
                    .collect::<String>()
            })
            .unwrap_or_default()
    };
    if is_reasoning_item(item) {
        // Content first, then the summary, matching the message parser.
        (String::new(), text_of("content") + &text_of("summary"))
    } else {
        (text_of("content"), String::new())
    }
}

/// Fold one native-protocol text value into `buf`.
///
/// Native streaming repeats the cumulative text on every chunk by default and
/// sends only the delta with `incremental_output=true`; a passive observer
/// cannot see that flag, so a value that extends the buffer replaces it and
/// anything else appends — the rule the drain merger applies.
fn accumulate_native_text(buf: &mut String, text: &str) {
    if text.is_empty() {
        return;
    }
    if text.starts_with(buf.as_str()) {
        buf.clear();
    }
    buf.push_str(text);
}

/// Whether an `output_item` payload is a reasoning item.
fn is_reasoning_item(item: &Value) -> bool {
    item.get("type").and_then(Value::as_str) == Some("reasoning")
}

/// Returns the message or delta object of a choice, treating an explicit
/// `"message": null` as absent.
///
/// Some OpenAI-compatible gateways include `"message": null` next to a
/// streaming `delta`. Preferring the present-but-null value hid the delta's
/// content, refusal, reasoning and tool calls from the manual counter and the
/// drain estimate.
fn message_or_delta(choice: &Value) -> Option<&Value> {
    choice
        .get("message")
        .filter(|value| !value.is_null())
        .or_else(|| choice.get("delta").filter(|value| !value.is_null()))
}

/// A choice that carries `message` instead of `delta` speaks in cumulative
/// snapshots: each frame repeats the answer so far rather than an increment.
fn carries_message_snapshot(chunk: &Value) -> bool {
    // The DashScope/Bailian native envelope is a snapshot too, and the most
    // literal one: it has no `choices[].delta` at all, and by default every
    // chunk repeats the cumulative text (`incremental_output=false`). Treating
    // it as a fragment made a multi-chunk native stream concatenate the
    // cumulative text once per chunk — "The The answer" — because the
    // per-chunk read buffers are local to `extract_response_content` and start
    // empty, so its own replace-or-append rule can never see the previous
    // chunk. The fold across chunks has to happen here.
    if chunk.get("output").is_some_and(Value::is_object) {
        return true;
    }
    chunk
        .get("choices")
        .and_then(|c| c.as_array())
        .is_some_and(|choices| {
            choices.iter().any(|choice| {
                choice
                    .get("message")
                    .is_some_and(|message| !message.is_null())
                    && choice.get("delta").is_none_or(Value::is_null)
            })
        })
}

/// Accumulate cumulative-or-incremental text into `buf`, mirroring the SSE
/// merger's helper: a frame that repeats the whole text so far replaces the
/// buffer; a frame that carries only an increment appends.
fn accumulate_text(buf: &mut String, next: &str) {
    if next.is_empty() {
        return;
    }
    if next.starts_with(buf.as_str()) {
        *buf = next.to_string();
    } else {
        buf.push_str(next);
    }
}

/// Reconstruct complete tool calls before discarding their protocol identity.
pub(crate) fn merge_response_tool_calls(chunks: &[Value]) -> Vec<String> {
    use crate::analyzer::message::ResponsesToolCalls;
    use std::collections::BTreeMap;

    // Maps bound the number of calls, without allocating slots up to a wire
    // index. Choice identity matters too: each choice starts its indices at 0.
    let mut chat: BTreeMap<(u64, u64), (String, String)> = BTreeMap::new();
    let mut current: BTreeMap<u64, u64> = BTreeMap::new();
    let mut responses = ResponsesToolCalls::default();
    let mut compatible: Vec<String> = Vec::new();
    // The DashScope/Bailian native envelope either repeats its whole value on
    // every chunk (`incremental_output=false`) or sends fragments (`true`), tool
    // calls included. Folding by slot, as `extract_dashscope_native_parts` does,
    // counts each call once with its complete arguments in both modes.
    let mut native: BTreeMap<u64, (String, String)> = BTreeMap::new();
    let mut gemini_calls = crate::analyzer::message::gemini::GeminiFunctionCallCollector::default();
    for chunk in chunks {
        responses.observe(chunk);
        if let Some(choices) = chunk.get("choices").and_then(Value::as_array) {
            for (choice_pos, choice) in choices.iter().enumerate() {
                if choice.get("index").is_some_and(|v| v.as_u64().is_none()) {
                    continue;
                }
                let choice_index = choice
                    .get("index")
                    .and_then(Value::as_u64)
                    .unwrap_or(choice_pos as u64);
                let snapshot = choice.get("message").filter(|message| !message.is_null());
                let message = snapshot.or_else(|| choice.get("delta"));
                let Some(message) = message else {
                    continue;
                };
                // SysOM uses tool_use for the same Chat call shape.
                let calls = ["tool_calls", "tool_use"]
                    .into_iter()
                    .filter_map(|field| message.get(field).and_then(Value::as_array))
                    .flatten();
                for (call_pos, call) in calls.enumerate() {
                    if call.get("index").is_some_and(|v| v.as_u64().is_none()) {
                        continue;
                    }
                    let Some(function) = call.get("function") else {
                        continue;
                    };
                    let index = call
                        .get("index")
                        .and_then(Value::as_u64)
                        .unwrap_or_else(|| {
                            if snapshot.is_some() {
                                call_pos as u64
                            } else if function
                                .get("name")
                                .and_then(Value::as_str)
                                .is_some_and(|name| !name.is_empty())
                            {
                                // Unindexed compatible streams retain the sequential
                                // fallback: a name starts a call, continuations use it.
                                chat.keys()
                                    .filter(|(choice, _)| *choice == choice_index)
                                    .map(|(_, index)| *index)
                                    .max()
                                    .map_or(0, |index| index.saturating_add(1))
                            } else {
                                current.get(&choice_index).copied().unwrap_or(0)
                            }
                        });
                    let key = (choice_index, index);
                    if !chat.contains_key(&key) && chat.len() >= 256 {
                        continue;
                    }
                    current.insert(choice_index, index);
                    let (name, arguments) = chat.entry(key).or_default();
                    if snapshot.is_some() {
                        // A message carries the whole call, not another delta.
                        *name = function
                            .get("name")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_owned();
                        *arguments = function
                            .get("arguments")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_owned();
                    } else {
                        if let Some(fragment) = function.get("name").and_then(Value::as_str) {
                            name.push_str(fragment);
                        }
                        if let Some(fragment) = function.get("arguments").and_then(Value::as_str) {
                            arguments.push_str(fragment);
                        }
                    }
                }
            }
            continue;
        }
        if chunk
            .get("type")
            .and_then(Value::as_str)
            .is_some_and(|kind| kind.starts_with("response."))
        {
            continue;
        }
        // Non-streaming OpenAI Responses payloads (`output: [...]`) are already
        // observed by `ResponsesToolCalls::observe` above.
        if chunk.get("output").is_some_and(Value::is_array) {
            continue;
        }
        // Native calls are folded by slot instead of appended: an appended copy
        // per chunk counted one call several times.
        if chunk.get("output").is_some_and(Value::is_object) {
            collect_native_call_slots(chunk, &mut native);
            continue;
        }
        // Gemini's stream chunks can carry incremental calls at `parts[0]`,
        // repeated snapshots, or `streamFunctionCallArguments` `partialArgs`
        // fragments — reuse the shared assembler so token extraction agrees
        // with message parsing and drained GenAI enrichment.
        if chunk.get("candidates").is_some_and(Value::is_array) {
            collect_gemini_calls(chunk, &mut gemini_calls);
            continue;
        }
        // Retain the legacy fragment contract for other compatible providers;
        // Responses and Chat calls never pass through this unnamed stream.
        if let Some((_, _, fragments)) = extract_response_content(Some(chunk)) {
            for fragment in fragments {
                let starts_call = matches!(fragment.split_once(": "), Some((name, _)) if !name.is_empty() && name.chars().all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '-' || ch == '.'));
                if starts_call || compatible.is_empty() {
                    compatible.push(fragment);
                } else if let Some(last) = compatible.last_mut() {
                    last.push_str(fragment.strip_prefix(": ").unwrap_or(&fragment));
                }
            }
        }
    }
    chat.into_values()
        .filter(|(name, arguments)| !name.is_empty() || !arguments.is_empty())
        .map(|(name, arguments)| format!("{name}: {arguments}"))
        .chain(
            responses
                .into_calls()
                .map(|(_, name, arguments)| format!("{name}: {arguments}")),
        )
        .chain(compatible)
        .chain(
            native
                .into_values()
                .map(|(name, arguments)| format!("{name}: {arguments}")),
        )
        .chain(
            gemini_calls
                .into_calls()
                .into_iter()
                .filter(|call| !call.name.is_empty())
                .map(|call| {
                    let arguments = call.args.map(|args| args.to_string()).unwrap_or_default();
                    format!("{}: {arguments}", call.name)
                }),
        )
        .collect()
}

/// Record the tool calls of one native DashScope/Bailian envelope chunk into
/// `slots`, keyed by the call's `index`.
///
/// With `incremental_output=false` every chunk repeats the call so far; with
/// `true` it carries only the next fragment of the arguments. Accumulating per
/// slot handles both.
fn collect_native_call_slots(
    chunk: &Value,
    slots: &mut std::collections::BTreeMap<u64, (String, String)>,
) {
    let Some(output) = chunk.get("output").filter(|output| output.is_object()) else {
        return;
    };
    for (choice_pos, choice) in output
        .get("choices")
        .and_then(Value::as_array)
        .map(|choices| choices.as_slice())
        .unwrap_or_default()
        .iter()
        .enumerate()
    {
        let message = message_or_delta(choice);
        let Some(message) = message else {
            continue;
        };
        for (call_pos, call) in message
            .get("tool_calls")
            .and_then(Value::as_array)
            .map(|calls| calls.as_slice())
            .unwrap_or_default()
            .iter()
            .enumerate()
        {
            let function = call.get("function");
            let name = function
                .and_then(|f| f.get("name"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let arguments = function
                .and_then(|f| f.get("arguments"))
                .and_then(Value::as_str)
                .unwrap_or("");
            if name.is_empty() && arguments.is_empty() {
                continue;
            }
            // A choice's calls are numbered within that choice, so the choice
            // position keeps two choices' index 0 apart.
            let slot = call
                .get("index")
                .and_then(Value::as_u64)
                .unwrap_or(call_pos as u64)
                .saturating_add((choice_pos as u64) << 32);
            let entry = slots.entry(slot).or_default();
            if !name.is_empty() {
                entry.0 = name.to_string();
            }
            accumulate_text(&mut entry.1, arguments);
        }
    }
}

/// Feed the `functionCall` parts of one Gemini stream chunk into `collector`.
fn collect_gemini_calls(
    chunk: &Value,
    collector: &mut crate::analyzer::message::gemini::GeminiFunctionCallCollector,
) {
    for (candidate_pos, candidate) in chunk
        .get("candidates")
        .and_then(Value::as_array)
        .map(|candidates| candidates.as_slice())
        .unwrap_or_default()
        .iter()
        .enumerate()
    {
        let candidate_index = candidate
            .get("index")
            .and_then(Value::as_u64)
            .and_then(|index| usize::try_from(index).ok())
            .unwrap_or(candidate_pos);
        for (part_pos, part) in candidate
            .get("content")
            .and_then(|content| content.get("parts"))
            .and_then(Value::as_array)
            .map(|parts| parts.as_slice())
            .unwrap_or_default()
            .iter()
            .enumerate()
        {
            if let Some(call) = part.get("functionCall") {
                collector.push(candidate_index, part_pos, call);
            }
        }
    }
}

/// Extract role and content from OpenAI / Responses message JSON
fn extract_message(msg: &Value) -> Option<(String, String)> {
    // Handle Responses API non-message `input` items (`function_call`,
    // `custom_tool_call`, `local_shell_call`, and their `*_output` replies).
    if msg.get("role").is_none() {
        match msg.get("type").and_then(Value::as_str) {
            Some("function_call" | "custom_tool_call" | "local_shell_call") => {
                return format_responses_tool_call_item(msg)
                    .map(|call| ("assistant".to_string(), call));
            }
            Some(
                "function_call_output" | "custom_tool_call_output" | "local_shell_call_output",
            ) => {
                let output = match msg.get("output") {
                    Some(Value::String(s)) => s.clone(),
                    Some(v) if !v.is_null() => v.to_string(),
                    _ => String::new(),
                };
                return (!output.is_empty()).then(|| ("tool".to_string(), output));
            }
            _ => return None,
        }
    }
    let role = msg.get("role").and_then(|r| r.as_str())?;
    let mut content = extract_content(msg.get("content")).unwrap_or_default();
    // A replayed conversation keeps the assistant's tool request as a
    // `tool_calls` array with `content: null`, so reading the content field
    // alone dropped the turn that asked for the tool. Render each call as
    // `name: arguments`, the same shape the response reader emits.
    if let Some(calls) = msg.get("tool_calls").and_then(|c| c.as_array()) {
        for call in calls {
            if let Some(func) = call.get("function") {
                let name = func.get("name").and_then(|n| n.as_str()).unwrap_or("");
                let arguments = match func.get("arguments") {
                    Some(Value::String(text)) => text.clone(),
                    Some(value) if !value.is_null() => value.to_string(),
                    _ => String::new(),
                };
                if !name.is_empty() {
                    if !content.is_empty() {
                        content.push('\n');
                    }
                    content.push_str(&format!("{name}: {arguments}"));
                }
            }
        }
    }

    if content.is_empty() {
        None
    } else {
        Some((role.to_string(), content))
    }
}

/// Extract text content from OpenAI content field (string or array)
fn extract_content(content: Option<&Value>) -> Option<String> {
    match content? {
        Value::String(s) => {
            if s.is_empty() {
                None
            } else {
                Some(s.clone())
            }
        }
        Value::Array(parts) => {
            let text: String = parts
                .iter()
                .filter_map(|p| match p.get("type").and_then(|t| t.as_str()) {
                    Some("text" | "input_text" | "output_text") => {
                        p.get("text").and_then(|t| t.as_str())
                    }
                    Some("refusal") => p.get("refusal").and_then(|r| r.as_str()),
                    _ => None,
                })
                .collect::<Vec<_>>()
                .join("");

            if text.is_empty() { None } else { Some(text) }
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn manual_tools_replace_cumulative_chat_snapshots() {
        let chunks = [
            serde_json::json!({"choices":[{"message":{"tool_calls":[{"function":{"name":"lookup","arguments":"{\"x\":"}}]}}]}),
            serde_json::json!({"choices":[{"message":{"tool_calls":[{"function":{"name":"lookup","arguments":"{\"x\":1}"}}]}}]}),
        ];
        assert_eq!(merge_response_tool_calls(&chunks), ["lookup: {\"x\":1}"]);
        assert_eq!(
            merge_response_tool_calls(&[
                serde_json::json!({"choices":[{"message":{"tool_calls":[{"function":{}}]}}]})
            ]),
            Vec::<String>::new()
        );
    }

    #[test]
    fn manual_tools_ignore_invalid_identities_and_keep_sparse_calls() {
        let chunks = [
            serde_json::json!({"choices":[{"index":-1,"delta":{"tool_calls":[{"function":{"name":"invalid"}}]}}]}),
            serde_json::json!({"choices":[{"index":0,"delta":{"tool_calls":[{"index":-1,"function":{"name":"invalid"}},{"index":0}]}}]}),
            serde_json::json!({"choices":[{"index":0,"delta":{"tool_calls":[{"index":u64::MAX,"function":{"name":"lookup","arguments":"{}"}}]}},{"index":1,"delta":{"content":"hello"}}]}),
        ];
        assert_eq!(merge_response_tool_calls(&chunks), ["lookup: {}"]);
        let mut chunks = Vec::new();
        for index in 0..257 {
            chunks.push(serde_json::json!({"choices":[{"delta":{"tool_calls":[{"index":index,"function":{"name":"lookup","arguments":"a"}}]}}]}));
        }
        chunks.push(serde_json::json!({"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"b"}}]}}]}));
        let calls = merge_response_tool_calls(&chunks);
        assert_eq!(calls.len(), 256);
        assert_eq!(calls[0], "lookup: ab");
        assert!(calls[1..].iter().all(|call| call == "lookup: a"));
    }

    #[test]
    fn manual_tools_keep_unindexed_sequential_continuations() {
        let chunks = [
            serde_json::json!({"choices":[{"delta":{"tool_calls":[{"function":{"arguments":"orphan"}}]}}]}),
            serde_json::json!({"choices":[{"delta":{"tool_calls":[{"function":{"name":"first","arguments":"a"}}]}}]}),
            serde_json::json!({"choices":[{"delta":{"tool_calls":[{"function":{"arguments":"b"}}]}}]}),
            serde_json::json!({"choices":[{"delta":{"tool_calls":[{"function":{"name":"second","arguments":"c"}}]}}]}),
        ];
        assert_eq!(
            merge_response_tool_calls(&chunks),
            [": orphan", "first: ab", "second: c"]
        );
    }

    #[test]
    fn manual_tools_keep_compatible_provider_fragments() {
        let chunks = [
            serde_json::json!({"content":[{"type":"tool_use","name":"lookup","input":{}}]}),
            serde_json::json!({"type":"content_block_delta","delta":{"type":"input_json_delta","partial_json":"{\"x\":"}}),
            serde_json::json!({"type":"content_block_delta","delta":{"type":"input_json_delta","partial_json":"1}"}}),
            serde_json::json!({"content":[{"type":"tool_use","name":"other","input":{"y":2}}]}),
            serde_json::json!({"type":"content_block_delta","delta":{"type":"text_delta","text":"hello"}}),
        ];
        assert_eq!(
            merge_response_tool_calls(&chunks),
            ["lookup: {}{\"x\":1}", "other: {\"y\":2}"]
        );
        assert_eq!(merge_response_tool_calls(&chunks[1..3]), ["{\"x\":1}"]);
    }

    #[test]
    fn test_extract_openai_request() {
        let request = serde_json::json!({
            "model": "gpt-4",
            "messages": [
                {"role": "system", "content": "You are helpful"},
                {"role": "user", "content": "Hello"}
            ]
        });

        let token_data = extract_token_data(Some(&request), None);
        assert!(token_data.is_some());

        let data = token_data.unwrap();
        assert_eq!(data.provider, "openai");
        assert_eq!(data.model, "gpt-4");
        assert_eq!(data.request_messages.len(), 2);
        assert_eq!(data.request_messages[0].role, "system");
        assert_eq!(data.request_messages[0].content, "You are helpful");
    }

    /// A replayed conversation carries the assistant's tool request as a
    /// `tool_calls` array with `content: null`. The request reader builds its
    /// message from `content` alone, so such a turn extracted to nothing and
    /// was dropped from `request_messages` — the tool name and its JSON
    /// arguments vanished from the request token estimate, and the request
    /// read as if the assistant never asked for the tool whose result follows.
    #[test]
    fn test_extract_request_keeps_a_replayed_tool_call() {
        let request = serde_json::json!({
            "model": "gpt-4",
            "messages": [
                {"role": "user", "content": "list /tmp"},
                {"role": "assistant", "content": null, "tool_calls": [
                    {"id": "call_1", "type": "function",
                     "function": {"name": "Bash", "arguments": "{\"command\":\"ls /tmp\"}"}}
                ]},
                {"role": "tool", "tool_call_id": "call_1", "content": "a.txt"}
            ]
        });

        let token_data = extract_token_data(Some(&request), None).expect("request yields data");
        assert_eq!(
            token_data.request_messages.len(),
            3,
            "the replayed assistant tool call must be counted"
        );
        let call = &token_data.request_messages[1];
        assert_eq!(call.role, "assistant");
        assert!(call.content.contains("Bash"), "got {:?}", call.content);
        assert!(call.content.contains("ls /tmp"), "got {:?}", call.content);
    }

    #[test]
    fn test_extract_openai_response() {
        let response = serde_json::json!({
            "model": "gpt-4",
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "Hi there!"
                }
            }]
        });

        let token_data = extract_token_data(None, Some(&response));
        assert!(token_data.is_some());

        let data = token_data.unwrap();
        assert_eq!(data.response_content.len(), 1);
        assert_eq!(data.response_content[0].content, "Hi there!");
    }

    #[test]
    fn test_extract_with_tools() {
        let request = serde_json::json!({
            "model": "gpt-4",
            "messages": [{"role": "user", "content": "What's the weather?"}],
            "tools": [{
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get weather info"
                }
            }]
        });

        let token_data = extract_token_data(Some(&request), None);
        assert!(token_data.is_some());

        let data = token_data.unwrap();
        assert_eq!(data.tools.len(), 1);
    }

    /// DashScope/Bailian native requests carry their tool definitions under
    /// the top-level `parameters` object, so a top-level-only read reports no
    /// tools at all for that protocol.
    #[test]
    fn test_extract_native_parameters_tools() {
        let request = serde_json::json!({
            "model": "qwen3-max",
            "input": {"messages": [{"role": "user", "content": "What's the weather?"}]},
            "parameters": {
                "temperature": 0.5,
                "tools": [{
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "Get weather info"
                    }
                }]
            }
        });

        let token_data = extract_token_data(Some(&request), None);
        assert!(token_data.is_some());

        let data = token_data.unwrap();
        assert_eq!(data.tools.len(), 1, "native parameters.tools must be read");
    }

    #[test]
    fn test_extract_reasoning_content() {
        let response = serde_json::json!({
            "model": "qwen",
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "The answer is 42",
                    "reasoning_content": "Let me think about this..."
                }
            }]
        });

        let token_data = extract_token_data(None, Some(&response));
        assert!(token_data.is_some());

        let data = token_data.unwrap();
        assert_eq!(
            data.reasoning_content,
            Some("Let me think about this...".to_string())
        );
    }

    #[test]
    fn test_extract_content_array() {
        let request = serde_json::json!({
            "model": "gpt-4-vision",
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": "What's in this image?"},
                    {"type": "image_url", "image_url": {"url": "http://example.com/image.jpg"}}
                ]
            }]
        });

        let token_data = extract_token_data(Some(&request), None);
        assert!(token_data.is_some());

        let data = token_data.unwrap();
        assert_eq!(data.request_messages.len(), 1);
        assert_eq!(data.request_messages[0].content, "What's in this image?");
    }

    #[test]
    fn test_empty_content_returns_none() {
        let request = serde_json::json!({"model": "gpt-4"});
        let result = extract_token_data(Some(&request), None);
        assert!(result.is_none());
    }

    /// Legacy `/v1/completions` streams put each fragment on `choices[].text`
    /// instead of a `message`/`delta` object, so the shared extractor used to
    /// return nothing and the manual counter reported zero output tokens.
    #[test]
    fn test_legacy_completion_choice_text_counts_as_output() {
        let first = serde_json::json!({"choices": [{"index": 0, "text": "hello "}]});
        let second = serde_json::json!({"choices": [{"index": 0, "text": "there"}]});

        let (content, _, tools) =
            extract_response_content(Some(&first)).expect("legacy text must extract");
        assert_eq!(content, "hello ");
        assert!(tools.is_empty());

        assert_eq!(
            merge_response_output_text(&[first, second]).0,
            "hello there",
            "the manual counter must join the streamed fragments"
        );
    }

    #[test]
    fn test_responses_api_output_text_delta() {
        let chunk = serde_json::json!({
            "type": "response.output_text.delta",
            "delta": "hello world",
        });
        let (content, reasoning, tools) =
            extract_response_content(Some(&chunk)).expect("should extract delta text");
        assert_eq!(content, "hello world");
        assert!(reasoning.is_none());
        assert!(tools.is_empty());
    }

    #[test]
    fn test_responses_api_output_text_done() {
        let chunk = serde_json::json!({
            "type": "response.output_text.done",
            "text": "complete output text",
        });
        let (content, _, _) =
            extract_response_content(Some(&chunk)).expect("should extract final text");
        assert_eq!(content, "complete output text");
    }

    #[test]
    fn test_responses_api_output_item_done() {
        let chunk = serde_json::json!({
            "type": "response.output_item.done",
            "item": {
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "output_text", "text": "first"},
                    {"type": "output_text", "text": " second"},
                ],
            },
        });
        let (content, _, _) =
            extract_response_content(Some(&chunk)).expect("should extract item content");
        assert_eq!(content, "first second");
    }

    /// The closing `*.done` events replay the whole answer; merging must count
    /// the deltas once and read the closing events only as a late-join
    /// fallback.
    #[test]
    fn test_merge_response_output_text_counts_deltas_once() {
        let chunks = vec![
            serde_json::json!({"type": "response.output_text.delta", "delta": "hello "}),
            serde_json::json!({"type": "response.output_text.delta", "delta": "there"}),
            serde_json::json!({"type": "response.output_text.done", "text": "hello there"}),
            serde_json::json!({"type": "response.output_item.done",
                "item": {"type": "message", "content": [{"text": "hello there"}]}}),
        ];
        let (content, reasoning, tool_calls) = merge_response_output_text(&chunks);
        assert_eq!(content, "hello there");
        assert!(reasoning.is_empty());
        assert!(tool_calls.is_empty());
    }

    /// A capture that joined late only has the closing events; they must still
    /// provide the answer. An empty delta carries no text and must not
    /// suppress that fallback.
    #[test]
    fn test_merge_response_output_text_falls_back_to_closing_events() {
        let only_done =
            vec![serde_json::json!({"type": "response.output_text.done", "text": "hello there"})];
        assert_eq!(merge_response_output_text(&only_done).0, "hello there");

        let only_item_done = vec![serde_json::json!({"type": "response.output_item.done",
            "item": {"type": "message", "content": [{"text": "hello there"}]}})];
        assert_eq!(merge_response_output_text(&only_item_done).0, "hello there");

        let empty_delta = vec![
            serde_json::json!({"type": "response.output_text.delta", "delta": ""}),
            serde_json::json!({"type": "response.output_text.done", "text": "hello there"}),
        ];
        assert_eq!(merge_response_output_text(&empty_delta).0, "hello there");
    }

    /// A late-join capture can hold both closing events and no delta at all:
    /// `response.output_text.done` and the message inside
    /// `response.output_item.done` each replay the whole answer. Both passed
    /// the "no delta" gate independently, so the merge appended the answer
    /// twice and doubled the estimated output tokens.
    #[test]
    fn test_merge_response_output_text_two_closing_events_count_once() {
        let chunks = vec![
            serde_json::json!({"type": "response.output_text.done", "text": "hello there"}),
            serde_json::json!({"type": "response.output_item.done",
                "item": {"type": "message", "content": [{"text": "hello there"}]}}),
        ];
        assert_eq!(merge_response_output_text(&chunks).0, "hello there");
    }

    /// A `choices[].message` snapshot repeats the answer so far (SysOM's
    /// Copilot stream sends nothing else), so the fold must count the answer
    /// once, not once per captured chunk.
    #[test]
    fn test_merge_response_output_text_counts_message_snapshots_once() {
        let chunks = vec![
            serde_json::json!({"choices":[{"message":{"content":"Hello"}}]}),
            serde_json::json!({"choices":[{"message":{"content":"Hello there"}}]}),
            serde_json::json!({"choices":[{"message":{"content":"Hello there!"},"finish_reason":"stop"}]}),
        ];
        let (content, reasoning, tool_calls) = merge_response_output_text(&chunks);
        assert_eq!(content, "Hello there!");
        assert!(reasoning.is_empty());
        assert!(tool_calls.is_empty());
    }

    /// A gateway may emit `"message": null` alongside a streaming `delta`.
    /// Treating the null value as a present message hid the delta's content
    /// and tool calls from the manual counters and the drain estimate, while
    /// the live message parser kept them.
    #[test]
    fn test_null_message_does_not_hide_delta() {
        let chunk = serde_json::json!({
            "choices": [{"index": 0, "message": null, "delta": {"content": "hello there"}}]
        });
        let (content, reasoning, tool_calls) =
            extract_response_content(Some(&chunk)).expect("the delta content must be extracted");
        assert_eq!(content, "hello there");
        assert!(reasoning.is_none());
        assert!(tool_calls.is_empty());

        let tool_chunk = serde_json::json!({
            "choices": [{"index": 0, "message": null, "delta": {"tool_calls": [
                {"index": 0, "function": {"name": "lookup", "arguments": "{}"}}
            ]}}]
        });
        let (_, _, tool_calls) = extract_response_content(Some(&tool_chunk))
            .expect("the delta tool call must be extracted");
        assert_eq!(tool_calls, vec!["lookup: {}".to_string()]);
        assert_eq!(
            merge_response_tool_calls(&[tool_chunk]),
            vec!["lookup: {}".to_string()]
        );

        assert_eq!(
            merge_response_output_text(&[chunk]).0,
            "hello there",
            "a null message must not turn a delta chunk into a snapshot"
        );
    }

    /// The mirror case: a gateway repeats a whole `message` frame beside
    /// `"delta": null`. A present-but-null delta must count as absent, or the
    /// cumulative snapshots are appended as increments and the answer is
    /// counted twice.
    #[test]
    fn test_null_delta_does_not_hide_message_snapshot() {
        let first = serde_json::json!({
            "choices": [{"index": 0, "message": {"content": "hello"}, "delta": null}]
        });
        let second = serde_json::json!({
            "choices": [{"index": 0, "message": {"content": "hello world"}, "delta": null}]
        });
        assert!(carries_message_snapshot(&first));
        assert_eq!(
            merge_response_output_text(&[first, second]).0,
            "hello world",
            "a cumulative snapshot repeated beside a null delta must not be appended"
        );
    }

    /// An OpenAI-compatible gateway's final frame can be a whole `message`
    /// after a run of deltas; the snapshot completes the text instead of
    /// appending to it.
    #[test]
    fn test_merge_response_output_text_snapshot_completes_delta_text() {
        let chunks = vec![
            serde_json::json!({"choices":[{"delta":{"content":"Do"},"finish_reason":null}]}),
            serde_json::json!({"choices":[{"message":{"content":"Done"},"finish_reason":"stop"}]}),
        ];
        let (content, _, _) = merge_response_output_text(&chunks);
        assert_eq!(content, "Done");
    }

    /// A snapshot's tool calls are whole and repeat with every chunk; the
    /// last snapshot's calls must be counted once, not once per chunk.
    #[test]
    fn test_merge_response_output_text_snapshot_tool_calls_do_not_repeat() {
        let second = serde_json::json!({
            "choices": [{
                "message": {
                    "content": "",
                    "tool_calls": [
                        {"index":0,"id":"c1","function":{
                            "name":"get_weather",
                            "arguments": serde_json::json!({"city":"Beijing"}).to_string()}}
                    ]
                },
                "finish_reason": "tool_calls"
            }]
        });
        let chunks = vec![
            serde_json::json!({"choices":[{"message":{"content":"","tool_calls":[
                {"index":0,"id":"c1","function":{"name":"get_weather","arguments":"{}"}}]}}]}),
            second,
        ];
        let (content, _, tool_calls) = merge_response_output_text(&chunks);
        assert!(content.is_empty());
        assert_eq!(
            tool_calls,
            vec![format!(
                "get_weather: {}",
                serde_json::json!({"city":"Beijing"})
            )]
        );
    }

    /// A capture that attached after both thinking deltas has only the
    /// closing reasoning items, and an agentic response interleaves one with
    /// each call it precedes. They carry different thinking, so the closing
    /// replacement rule that keeps a repeated answer from being counted twice
    /// must not throw the earlier items away here.
    #[test]
    fn test_merge_response_output_text_keeps_every_closing_reasoning_item() {
        let chunks = vec![
            serde_json::json!({"type": "response.output_item.done",
                "item": {"type": "reasoning", "content": [{"type": "reasoning_text", "text": "Check the logs. "}]}}),
            serde_json::json!({"type": "response.output_item.done",
                "item": {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Then retry."}]}}),
            serde_json::json!({"type": "response.output_item.done",
                "item": {"type": "message", "content": [{"type": "output_text", "text": "Done"}]}}),
        ];
        let (content, reasoning, _tool_calls) = merge_response_output_text(&chunks);
        assert_eq!(content, "Done");
        assert_eq!(
            reasoning, "Check the logs. Then retry.",
            "every closing reasoning item carries different thinking and must be kept"
        );

        // Accumulating closing items must not weaken legacy identity-less
        // suppression: when the thinking arrived as deltas, replay filtering
        // drops every closing reasoning item whatever their number.
        let with_deltas = vec![
            serde_json::json!({"type": "response.reasoning_text.delta", "delta": "Check the logs. "}),
            serde_json::json!({"type": "response.reasoning_text.delta", "delta": "Then retry."}),
            serde_json::json!({"type": "response.output_item.done",
                "item": {"type": "reasoning", "content": [{"type": "reasoning_text", "text": "Check the logs. "}]}}),
            serde_json::json!({"type": "response.output_item.done",
                "item": {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Then retry."}]}}),
        ];
        let (_content, reasoning, _tool_calls) = merge_response_output_text(&with_deltas);
        assert_eq!(
            reasoning, "Check the logs. Then retry.",
            "delivered identity-less deltas supersede every closing reasoning item"
        );
    }

    #[test]
    fn test_merge_response_output_text_scopes_reasoning_replay_to_the_item() {
        let chunks = vec![
            serde_json::json!({"type": "response.output_item.done", "output_index": 0,
                "item": {"type": "reasoning", "id": "rs_0", "summary": [{"type": "summary_text", "text": "Inspect logs. "}]}}),
            serde_json::json!({"type": "response.reasoning_summary_text.delta", "item_id": "rs_1", "output_index": 1, "summary_index": 0, "delta": "Then retry."}),
            serde_json::json!({"type": "response.output_item.done", "output_index": 1,
                "item": {"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "Then retry."}]}}),
        ];

        let (_content, reasoning, _tool_calls) = merge_response_output_text(&chunks);
        assert_eq!(reasoning, "Inspect logs. Then retry.");
    }

    /// Reasoning and tool fragments pass through the same merge unchanged.
    #[test]
    fn test_merge_response_output_text_keeps_reasoning_and_tool_fragments() {
        let chunks = vec![
            serde_json::json!({"type": "response.reasoning_text.delta", "delta": "think "}),
            serde_json::json!({"type": "response.reasoning_text.delta", "delta": "again"}),
            serde_json::json!({"type": "response.output_text.delta", "delta": "answer"}),
            serde_json::json!({"type": "content_block_delta", "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": "{\"path\":"}}),
            serde_json::json!({"type": "content_block_delta", "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": "\"/tmp/a\"}"}}),
        ];
        let (content, reasoning, tool_calls) = merge_response_output_text(&chunks);
        assert_eq!(content, "answer");
        assert_eq!(reasoning, "think again");
        assert_eq!(tool_calls, vec!["{\"path\":", "\"/tmp/a\"}"]);
    }

    /// A reasoning item repeats the thinking, not the answer: it carries its
    /// text in `content[]` parts typed `reasoning_text` and, for the
    /// summary-only shape, in `summary[]` (the item shape the live message
    /// parser normalizes, `analyzer::message::openai`). Reading every part as
    /// answer text put the thinking in the answer buffer and, because the
    /// closing-event rule is keyed on the answer deltas, did not suppress it.
    #[test]
    fn test_responses_api_reasoning_item_done_is_reasoning() {
        let chunk = serde_json::json!({
            "type": "response.output_item.done",
            "item": {
                "type": "reasoning",
                "id": "rs_101",
                "summary": [{"type": "summary_text", "text": " pondered"}],
                "content": [{"type": "reasoning_text", "text": "Think"}],
            },
        });
        let (content, reasoning, tool_calls) =
            extract_response_content(Some(&chunk)).expect("the item must extract");
        assert!(content.is_empty(), "a reasoning item is not answer text");
        assert_eq!(reasoning.as_deref(), Some("Think pondered"));
        assert!(tool_calls.is_empty());
    }

    /// A capture cut after the reasoning item and before the first answer
    /// delta — the case the drained and manual estimates exist for — has
    /// reasoning deltas plus the closing item and no answer delta. The item
    /// repeats what the deltas delivered, so it must be skipped rather than
    /// counted again; a late-joined capture has only the item and must still
    /// read it.
    #[test]
    fn test_merge_response_output_text_counts_a_reasoning_closing_item_once() {
        let cut = vec![
            serde_json::json!({"type": "response.reasoning_text.delta", "delta": "Think "}),
            serde_json::json!({"type": "response.reasoning_text.delta", "delta": "step by step"}),
            serde_json::json!({"type": "response.output_item.done",
                "item": {"type": "reasoning", "id": "rs_1",
                         "content": [{"type": "reasoning_text", "text": "Think step by step"}]}}),
        ];
        let (content, reasoning, _) = merge_response_output_text(&cut);
        assert!(content.is_empty(), "the thinking is not answer text");
        assert_eq!(reasoning, "Think step by step", "the thinking counts once");

        let closing_only = vec![serde_json::json!({"type": "response.output_item.done",
            "item": {"type": "reasoning", "id": "rs_2",
                     "content": [{"type": "reasoning_text", "text": "Think"}]}})];
        assert_eq!(merge_response_output_text(&closing_only).1, "Think");

        // The summary-only shape repeats its `summary[]` and its deltas are
        // the summary spelling.
        let summary_cut = vec![
            serde_json::json!({"type": "response.reasoning_summary_text.delta", "delta": "concise"}),
            serde_json::json!({"type": "response.output_item.done",
                "item": {"type": "reasoning", "id": "rs_4",
                         "summary": [{"type": "summary_text", "text": "concise"}]}}),
        ];
        let (content, reasoning, _) = merge_response_output_text(&summary_cut);
        assert!(content.is_empty());
        assert_eq!(reasoning, "concise");

        // Answer deltas do not suppress the reasoning item's thinking.
        let with_answer = vec![
            serde_json::json!({"type": "response.output_item.done",
                "item": {"type": "reasoning", "id": "rs_3",
                         "content": [{"type": "reasoning_text", "text": "Think"}]}}),
            serde_json::json!({"type": "response.output_text.delta", "delta": "42"}),
        ];
        let (content, reasoning, _) = merge_response_output_text(&with_answer);
        assert_eq!(content, "42");
        assert_eq!(reasoning, "Think");
    }

    /// A refusal is the model's answer for that call: the Responses protocol
    /// streams it as `response.refusal.delta` and closes it with
    /// `response.refusal.done`, whose `refusal` field carries the finalized
    /// text (the shape the message parser reads). The extractor knew only the
    /// `output_text` events, so a refused call counted no output tokens.
    #[test]
    fn test_responses_api_refusal_events_yield_content() {
        let delta = serde_json::json!({"type": "response.refusal.delta", "delta": "I can't help"});
        let (content, reasoning, _) =
            extract_response_content(Some(&delta)).expect("the refusal delta must extract");
        assert_eq!(content, "I can't help");
        assert!(reasoning.is_none());

        let done = serde_json::json!({"type": "response.refusal.done", "refusal": "I can't help with that."});
        let (content, _, _) =
            extract_response_content(Some(&done)).expect("the closing refusal must extract");
        assert_eq!(content, "I can't help with that.");

        // The empty shapes keep yielding nothing.
        for chunk in [
            serde_json::json!({"type": "response.refusal.delta", "delta": ""}),
            serde_json::json!({"type": "response.refusal.done", "refusal": ""}),
            serde_json::json!({"type": "response.refusal.done"}),
        ] {
            assert!(
                extract_response_content(Some(&chunk)).is_none(),
                "{chunk} must stay unextracted"
            );
        }
    }

    /// The closing refusal repeats what the deltas delivered, so the merge
    /// must count it once; a late-joined capture (only the closing event)
    /// must still read it.
    #[test]
    fn test_merge_response_output_text_counts_a_refusal_once() {
        let complete = vec![
            serde_json::json!({"type": "response.refusal.delta", "delta": "I can't help"}),
            serde_json::json!({"type": "response.refusal.delta", "delta": " with that."}),
            serde_json::json!({"type": "response.refusal.done",
                "refusal": "I can't help with that."}),
        ];
        let (content, reasoning, tool_calls) = merge_response_output_text(&complete);
        assert_eq!(content, "I can't help with that.");
        assert!(reasoning.is_empty());
        assert!(tool_calls.is_empty());

        let closing_only = vec![serde_json::json!({"type": "response.refusal.done",
            "refusal": "I can't help with that."})];
        assert_eq!(
            merge_response_output_text(&closing_only).0,
            "I can't help with that."
        );
    }

    /// A capture that joined after `response.refusal.done` still sees the
    /// closing message item, whose content part is typed `refusal` and keeps
    /// the answer in `refusal` rather than `text`; reading only `text` counted
    /// that call as no output. When the deltas were captured, the item repeats
    /// them and must not count again.
    #[test]
    fn test_output_item_done_reads_a_refusal_part() {
        let item_done = serde_json::json!({"type": "response.output_item.done",
            "item": {"type": "message", "role": "assistant", "content": [
                {"type": "refusal", "refusal": "I can't help with that."}]}});

        let (content, _, _) = extract_response_content(Some(&item_done))
            .expect("the closing refusal item must extract");
        assert_eq!(content, "I can't help with that.");
        assert_eq!(
            merge_response_output_text(std::slice::from_ref(&item_done)).0,
            "I can't help with that."
        );

        let complete = vec![
            serde_json::json!({"type": "response.refusal.delta", "delta": "I can't help"}),
            serde_json::json!({"type": "response.refusal.delta", "delta": " with that."}),
            item_done,
        ];
        assert_eq!(
            merge_response_output_text(&complete).0,
            "I can't help with that."
        );
    }

    /// The Chat Completions protocols spell the same answer `refusal` next to
    /// a null `content`: `choices[].delta.refusal` on a stream and
    /// `choices[].message.refusal` in a whole body/snapshot.
    #[test]
    fn test_chat_refusal_is_read_as_content() {
        let response = serde_json::json!({
            "model": "gpt-4o",
            "choices": [{"message": {"role": "assistant", "content": null,
                                     "refusal": "I can't help with that."}}],
        });
        let (content, _, _) =
            extract_response_content(Some(&response)).expect("a refused body must extract");
        assert_eq!(content, "I can't help with that.");

        let chunks = vec![
            serde_json::json!({"choices": [{"delta": {"content": null, "refusal": "I can't"}}]}),
            serde_json::json!({"choices": [{"delta": {"content": null, "refusal": " help"}}]}),
            serde_json::json!({"choices": [{"message": {"content": null,
                                                       "refusal": "I can't help"}}]}),
        ];
        let (content, _, _) = merge_response_output_text(&chunks);
        assert_eq!(content, "I can't help");
    }

    #[test]
    fn test_responses_api_unknown_type_returns_none() {
        let chunk = serde_json::json!({
            "type": "response.created",
            "response": {"id": "abc"},
        });
        assert!(extract_response_content(Some(&chunk)).is_none());
    }

    /// Responses streams a function call as `response.output_item.added`
    /// (carrying the name) followed by `response.function_call_arguments.delta`
    /// fragments. The chat-completions and Anthropic arms already produce the
    /// `name: arguments` text the manual counters tokenize; the Responses arm
    /// recognised neither event, so a tool-only turn counted zero output
    /// tokens.
    #[test]
    fn test_responses_api_function_call_events_yield_tool_call_fragments() {
        let added = serde_json::json!({
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_1",
                "name": "read_file",
            },
        });
        let (content, reasoning, tool_calls) =
            extract_response_content(Some(&added)).expect("the call's name must be extracted");
        assert_eq!(content, "");
        assert!(reasoning.is_none());
        assert_eq!(tool_calls, vec!["read_file: ".to_string()]);

        let first = serde_json::json!({
            "type": "response.function_call_arguments.delta",
            "item_id": "fc_1",
            "output_index": 0,
            "delta": "{\"path\":",
        });
        let (_, _, tool_calls) =
            extract_response_content(Some(&first)).expect("delta fragments must be extracted");
        assert_eq!(tool_calls, vec!["{\"path\":".to_string()]);

        let second = serde_json::json!({
            "type": "response.function_call_arguments.delta",
            "item_id": "fc_1",
            "output_index": 0,
            "delta": "\"/tmp/a.md\"}",
        });
        let (_, _, tool_calls) =
            extract_response_content(Some(&second)).expect("delta fragments must be extracted");
        assert_eq!(tool_calls, vec!["\"/tmp/a.md\"}".to_string()]);

        // The consumers join the fragments and split on the first ": " to
        // recover `name` and `arguments`; the pieces above must reconstruct the
        // exact string they expect.
        let joined = "read_file: ".to_string() + "{\"path\":" + "\"/tmp/a.md\"}";
        assert_eq!(joined, "read_file: {\"path\":\"/tmp/a.md\"}");
    }

    /// Codex's Responses protocol announces a shell call as
    /// `local_shell_call`, with the argv in `action` and the tool name
    /// implicit. The live message parser and the collector already read that
    /// shape, but the manual counter and drain estimate counted a shell-only
    /// turn as zero output tokens.
    #[test]
    fn test_responses_api_local_shell_call_yields_a_tool_call() {
        let added = serde_json::json!({
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {
                "type": "local_shell_call",
                "id": "lsc_1",
                "call_id": "call_shell",
                "action": {"type": "exec", "command": ["ls", "-l"]},
            },
        });
        let (content, reasoning, tool_calls) =
            extract_response_content(Some(&added)).expect("the shell call must be extracted");
        assert_eq!(content, "");
        assert!(reasoning.is_none());
        assert_eq!(
            tool_calls,
            vec![format!(
                "shell: {}",
                serde_json::json!({"type": "exec", "command": ["ls", "-l"]})
            )]
        );

        let (_, _, merged) = merge_response_output_text(&[added]);
        assert_eq!(
            merged,
            vec![format!(
                "shell: {}",
                serde_json::json!({"type": "exec", "command": ["ls", "-l"]})
            )]
        );
    }

    /// A custom (freeform) tool call is announced and streamed exactly like a
    /// function call, under `custom_tool_call` and
    /// `response.custom_tool_call_input.delta`. The arm only claimed
    /// `function_call`, so a truncated capture that caught the call counted
    /// nothing for it and the drained turn's output tokens came up short.
    #[test]
    fn test_responses_api_custom_tool_call_events_yield_tool_call_fragments() {
        let added = serde_json::json!({
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {
                "type": "custom_tool_call",
                "id": "ctc_1",
                "call_id": "call_patch",
                "name": "apply_patch",
            },
        });
        let (content, reasoning, tool_calls) =
            extract_response_content(Some(&added)).expect("the call's name must be extracted");
        assert_eq!(content, "");
        assert!(reasoning.is_none());
        assert_eq!(tool_calls, vec!["apply_patch: ".to_string()]);

        let delta = serde_json::json!({
            "type": "response.custom_tool_call_input.delta",
            "item_id": "ctc_1",
            "output_index": 0,
            "delta": "*** Begin Patch\n",
        });
        let (_, _, tool_calls) =
            extract_response_content(Some(&delta)).expect("input fragments must be extracted");
        assert_eq!(tool_calls, vec!["*** Begin Patch\n".to_string()]);
    }

    /// A message item that arrives after the call is announced must keep
    /// counting as text: the new arm only claims function-call items.
    #[test]
    fn test_responses_api_output_item_added_message_is_not_a_tool_call() {
        let chunk = serde_json::json!({
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {"type": "message", "role": "assistant", "content": []},
        });
        let extracted = extract_response_content(Some(&chunk));
        assert!(
            extracted.is_none_or(|(_, _, calls)| calls.is_empty()),
            "a message item must not be reported as a tool call"
        );
    }

    /// Anthropic streams content as `content_block_delta` events; the drained
    /// and analyze-chatml paths aggregate them, so the shared extractor must
    /// not count the whole response as zero output tokens.
    #[test]
    fn test_anthropic_text_delta() {
        let chunk = serde_json::json!({
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "Hel"},
        });
        let (content, reasoning, tools) =
            extract_response_content(Some(&chunk)).expect("should extract the text delta");
        assert_eq!(content, "Hel");
        assert!(reasoning.is_none());
        assert!(tools.is_empty());
    }

    #[test]
    fn test_anthropic_thinking_delta() {
        let chunk = serde_json::json!({
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "step by step"},
        });
        let (content, reasoning, _) =
            extract_response_content(Some(&chunk)).expect("should extract the thinking delta");
        assert!(content.is_empty());
        assert_eq!(reasoning.as_deref(), Some("step by step"));
    }

    #[test]
    fn test_anthropic_input_json_delta() {
        let chunk = serde_json::json!({
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": "{\"city\":"},
        });
        let (content, _, tools) =
            extract_response_content(Some(&chunk)).expect("should extract the tool input fragment");
        assert!(content.is_empty());
        assert_eq!(tools, vec!["{\"city\":".to_string()]);
    }

    /// The DashScope/Bailian native envelope has no `choices[].delta`: the
    /// payload rides a top-level `output` object. The drain merger reads it
    /// (`extract_dashscope_native_parts`) and the chatml reader routes it, so a
    /// native capture drained on the dead-pid path recorded its parts while
    /// the manual counters recorded none.
    #[test]
    fn test_dashscope_native_envelope_is_counted() {
        // `result_format: text` and the cumulative default: every chunk
        // repeats the whole answer so far, which must not be appended twice.
        let chunks = [
            serde_json::json!({"output": {"text": "The "}, "usage": {"output_tokens": 1}}),
            serde_json::json!({"output": {"text": "The answer"}, "usage": {"output_tokens": 2}}),
        ];
        let mut plain = String::new();
        for chunk in &chunks {
            let (content, _, _) =
                extract_response_content(Some(chunk)).expect("native text is the answer");
            plain.push_str(&content);
        }
        // Each chunk is read on its own here; folding the cumulative repeats
        // is `merge_response_output_text`'s job, already covered elsewhere.
        assert_eq!(plain, "The The answer");

        // The envelope itself, in one chunk, with its reasoning and a whole
        // tool call.
        let single = serde_json::json!({
            "output": {
                "choices": [{"index": 0, "message": {
                    "role": "assistant",
                    "content": [{"text": "look "}, {"text": "here"}],
                    "reasoning_content": "weighing it",
                    "tool_calls": [
                        {"index": 0, "function": {"name": "read_file", "arguments": "{\"p\":\"a\"}"}}
                    ]
                }}]
            }
        });
        let (content, reasoning, tools) =
            extract_response_content(Some(&single)).expect("native message is the answer");
        assert_eq!(content, "look here");
        assert_eq!(reasoning.as_deref(), Some("weighing it"));
        assert_eq!(tools, vec!["read_file: {\"p\":\"a\"}".to_string()]);
    }

    /// The merge across chunks, not the single-chunk read, is where a native
    /// stream's cumulative repeats have to be folded. Native streaming
    /// defaults to `incremental_output=false`, so every chunk repeats the whole
    /// answer so far; appending each one counted the answer once per chunk.
    #[test]
    fn test_native_stream_cumulative_text_is_folded_once() {
        let chunks = [
            serde_json::json!({"output": {"text": "The "}}),
            serde_json::json!({"output": {"text": "The answer"}}),
        ];
        assert_eq!(merge_response_output_text(&chunks).0, "The answer");

        // The incremental form (`incremental_output=true`) appends instead.
        let incremental = [
            serde_json::json!({"output": {"text": "The "}}),
            serde_json::json!({"output": {"text": "answer"}}),
        ];
        assert_eq!(merge_response_output_text(&incremental).0, "The answer");

        // Reasoning rides the same rule.
        let reasoning = [
            serde_json::json!({"output": {"choices": [{"message": {"reasoning_content": "weigh"}}]}}),
            serde_json::json!({"output": {"choices": [{"message": {"reasoning_content": "weighing"}}]}}),
        ];
        assert_eq!(merge_response_output_text(&reasoning).1, "weighing");
    }

    /// By default a native stream repeats the whole call on every chunk;
    /// pushing each chunk's copy counted the same call once per chunk.
    #[test]
    fn test_native_stream_repeated_tool_calls_are_not_duplicated() {
        let call = |name: &str, args: &str| {
            serde_json::json!({"output": {"choices": [{"message": {"tool_calls": [
                {"index": 0, "function": {"name": name, "arguments": args}}
            ]}}]}})
        };
        let chunks = [
            call("read_file", "{\"p\":\"a\"}"),
            call("read_file", "{\"p\":\"a\"}"),
        ];
        assert_eq!(
            merge_response_output_text(&chunks).2,
            vec!["read_file: {\"p\":\"a\"}".to_string()]
        );
    }

    /// Gemini's `streamGenerateContent` repeats a candidate's parts as whole
    /// `functionCall` objects. Reaching the merge through the fragment
    /// contract appended one copy per chunk.
    #[test]
    fn test_gemini_stream_repeated_tool_call_is_folded_once() {
        let chunks = [
            serde_json::json!({"candidates": [{"content": {"parts": [
                {"functionCall": {"name": "read_file", "args": {"p": "a"}}}
            ]}}]}),
            serde_json::json!({"candidates": [{"content": {"parts": [
                {"functionCall": {"name": "read_file", "args": {"p": "a"}}}
            ]}}]}),
        ];
        assert_eq!(
            merge_response_tool_calls(&chunks),
            vec!["read_file: {\"p\":\"a\"}".to_string()]
        );
    }

    /// Native streaming repeats the whole answer on every chunk
    /// (`incremental_output=false`), and a tool call is part of that whole
    /// value: each chunk carries the same call. The merge keeps the last value
    /// per slot, so a two-chunk native stream must describe the call once.
    #[test]
    fn test_native_stream_repeated_tool_call_is_folded_once() {
        let chunks = [
            serde_json::json!({"output": {"choices": [{"message": {"tool_calls": [
                {"index": 0, "function": {"name": "read_file", "arguments": "{\"p\":\"a\"}"}}
            ]}}]}}),
            serde_json::json!({"output": {"choices": [{"message": {"tool_calls": [
                {"index": 0, "function": {"name": "read_file", "arguments": "{\"p\":\"a\"}"}}
            ]}}]}}),
        ];
        assert_eq!(
            merge_response_tool_calls(&chunks),
            vec!["read_file: {\"p\":\"a\"}".to_string()]
        );
    }

    /// With `incremental_output=true` the arguments arrive in fragments, and
    /// only the first one names the call.
    #[test]
    fn test_native_stream_incremental_tool_call_arguments_are_joined() {
        let chunk = |name: &str, arguments: &str| {
            serde_json::json!({"output": {"choices": [{"message": {"tool_calls": [
                {"index": 0, "function": {"name": name, "arguments": arguments}}
            ]}}]}})
        };
        let chunks = [chunk("read_file", "{\"p\":"), chunk("", " \"a\"}")];
        assert_eq!(
            merge_response_tool_calls(&chunks),
            vec!["read_file: {\"p\": \"a\"}".to_string()]
        );
    }

    /// The output-token fallback for a stream that ended before its usage
    /// chunk reads the calls through `merge_response_output_text`. It kept the
    /// last chunk's calls only, which dropped the first call here.
    #[test]
    fn test_native_stream_incremental_tool_calls_reach_the_output_merge() {
        let chunk = |index: u64, name: &str, arguments: &str| {
            serde_json::json!({"output": {"choices": [{"message": {"tool_calls": [
                {"index": index, "function": {"name": name, "arguments": arguments}}
            ]}}]}})
        };
        let chunks = [
            chunk(0, "get_weather", "{\"city\":"),
            chunk(0, "", " \"Paris\"}"),
            chunk(1, "get_time", "{\"tz\":"),
            chunk(1, "", " \"CET\"}"),
        ];
        let expected = vec![
            "get_weather: {\"city\": \"Paris\"}".to_string(),
            "get_time: {\"tz\": \"CET\"}".to_string(),
        ];
        assert_eq!(merge_response_output_text(&chunks).2, expected);
        assert_eq!(merge_response_tool_calls(&chunks), expected);
    }

    /// A native chunk that carries only its terminal state (`finish_reason`,
    /// `usage`) must stay unextracted, so the counters do not invent an empty
    /// answer for it.
    #[test]
    fn test_dashscope_native_terminal_chunk_is_not_extracted() {
        for chunk in [
            serde_json::json!({"output": {"finish_reason": "stop"},
                "usage": {"output_tokens": 3}}),
            serde_json::json!({"output": {"choices": [{"index": 0, "finish_reason": "stop"}]}}),
            serde_json::json!({"output": {"text": ""}}),
        ] {
            assert!(
                extract_response_content(Some(&chunk)).is_none(),
                "{chunk} must stay unextracted"
            );
        }
    }

    /// Gemini's `streamGenerateContent` chunks have no `choices` array and no
    /// `type` tag: the answer rides `candidates[].content.parts[].text`,
    /// thinking the parts marked `thought`, and calls whole
    /// `parts[].functionCall` objects. The drain merger and the SSE-reduce
    /// output predicate both know the shape, so a Gemini capture counted no
    /// output tokens here while the drain recorded its parts.
    #[test]
    fn test_gemini_stream_parts_are_counted() {
        let text = serde_json::json!({
            "candidates": [{"content": {"role": "model", "parts": [{"text": "hel"}]}, "index": 0}],
        });
        let (content, reasoning, tools) =
            extract_response_content(Some(&text)).expect("a Gemini text part is the answer");
        assert_eq!(content, "hel");
        assert!(reasoning.is_none());
        assert!(tools.is_empty());

        let thought = serde_json::json!({
            "candidates": [{"content": {"role": "model",
                "parts": [{"text": "weighing ", "thought": true}, {"text": "the options", "thought": true}]}}],
        });
        let (content, reasoning, tools) =
            extract_response_content(Some(&thought)).expect("a thought part is reasoning");
        assert!(content.is_empty());
        assert_eq!(reasoning.as_deref(), Some("weighing the options"));
        assert!(tools.is_empty());

        let call = serde_json::json!({
            "candidates": [{"content": {"role": "model",
                "parts": [{"functionCall": {"name": "get_weather", "args": {"city": "Paris"}}}]}}],
        });
        let (content, reasoning, tools) =
            extract_response_content(Some(&call)).expect("a functionCall part is a call");
        assert!(content.is_empty());
        assert!(reasoning.is_none());
        assert_eq!(tools, vec!["get_weather: {\"city\":\"Paris\"}".to_string()]);
    }

    /// The terminal Gemini chunk carries `usageMetadata` and `finishReason`
    /// but no parts. It must not be mistaken for an answer, and a candidate
    /// with an empty parts array stays unextracted like every other
    /// content-free event.
    #[test]
    fn test_gemini_terminal_chunk_without_parts_is_not_extracted() {
        for chunk in [
            serde_json::json!({
                "candidates": [{"finishReason": "STOP", "index": 0}],
                "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 1},
            }),
            serde_json::json!({"candidates": [{"content": {"parts": []}, "index": 0}]}),
            serde_json::json!({"candidates": [{"content": {"parts": [{"text": ""}]}, "index": 0}]}),
        ] {
            assert!(
                extract_response_content(Some(&chunk)).is_none(),
                "{chunk} must stay unextracted"
            );
        }
    }

    /// A gateway may deliver the whole block on `content_block_start` and
    /// send no delta at all. The chatml reader seeds its buffers from that
    /// event and the live analyzer does too, but the manual counters read
    /// only the deltas, so such a capture counted zero output tokens for a
    /// fully captured answer.
    #[test]
    fn test_anthropic_content_block_start_payload_is_kept() {
        let text = serde_json::json!({
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": "the whole answer"},
        });
        let (content, reasoning, tools) =
            extract_response_content(Some(&text)).expect("a seeded text block is answer text");
        assert_eq!(content, "the whole answer");
        assert!(reasoning.is_none());
        assert!(tools.is_empty());

        let thinking = serde_json::json!({
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": "weighing options"},
        });
        let (content, reasoning, tools) = extract_response_content(Some(&thinking))
            .expect("a seeded thinking block is reasoning");
        assert!(content.is_empty());
        assert_eq!(reasoning.as_deref(), Some("weighing options"));
        assert!(tools.is_empty());

        let call = serde_json::json!({
            "type": "content_block_start",
            "index": 1,
            "content_block": {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "get_weather",
                "input": {"city": "Paris"},
            },
        });
        let (content, _, tools) =
            extract_response_content(Some(&call)).expect("a seeded tool block is a call");
        assert!(content.is_empty());
        assert_eq!(tools, vec!["get_weather: {\"city\":\"Paris\"}".to_string()]);
    }

    /// The standard stream opens every block with an empty payload and lets
    /// the deltas fill it. Seeding must stay a no-op there, or the same text
    /// would be counted twice.
    ///
    /// A named tool_use is the exception: its name is the announcement's
    /// whole contribution, exactly as the Responses `output_item.added` arm
    /// contributes `name: `, and its empty `input` object is the placeholder
    /// the deltas replace rather than a body.
    #[test]
    fn test_anthropic_content_block_start_without_payload_is_not_extracted() {
        for chunk in [
            serde_json::json!({
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            }),
            serde_json::json!({
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": ""},
            }),
            serde_json::json!({
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "tool_use", "id": "toolu_1", "name": "", "input": {}},
            }),
        ] {
            assert!(
                extract_response_content(Some(&chunk)).is_none(),
                "{chunk} must stay unextracted"
            );
        }
    }

    #[test]
    fn test_anthropic_non_content_events_are_not_extracted() {
        // Guard: a message_start/message_delta/ping carries no assistant text
        // and must keep returning None instead of a fabricated empty payload.
        for chunk in [
            serde_json::json!({"type": "message_start", "message": {"id": "msg_1"}}),
            serde_json::json!({"type": "message_delta", "delta": {"stop_reason": "end_turn"}}),
            serde_json::json!({"type": "ping"}),
        ] {
            assert!(
                extract_response_content(Some(&chunk)).is_none(),
                "{chunk} must stay unextracted"
            );
        }
    }

    #[test]
    fn test_responses_api_reasoning_text_delta() {
        let chunk = serde_json::json!({
            "type": "response.reasoning_text.delta",
            "delta": "thinking...",
        });
        let (content, reasoning, tools) =
            extract_response_content(Some(&chunk)).expect("should extract reasoning");
        assert!(content.is_empty());
        assert_eq!(reasoning, Some("thinking...".to_string()));
        assert!(tools.is_empty());
    }

    #[test]
    fn test_responses_api_reasoning_summary_text_delta() {
        let chunk = serde_json::json!({
            "type": "response.reasoning_summary_text.delta",
            "delta": "summary...",
        });
        let (content, reasoning, tools) =
            extract_response_content(Some(&chunk)).expect("should extract reasoning summary");
        assert!(content.is_empty());
        assert_eq!(reasoning, Some("summary...".to_string()));
        assert!(tools.is_empty());
    }

    #[test]
    fn test_responses_api_output_text_delta_empty() {
        let chunk = serde_json::json!({
            "type": "response.output_text.delta",
            "delta": "",
        });
        assert!(extract_response_content(Some(&chunk)).is_none());
    }

    #[test]
    fn test_responses_api_output_text_done_empty() {
        let chunk = serde_json::json!({
            "type": "response.output_text.done",
            "text": "",
        });
        assert!(extract_response_content(Some(&chunk)).is_none());
    }

    #[test]
    fn test_responses_api_output_item_done_empty() {
        let chunk = serde_json::json!({
            "type": "response.output_item.done",
            "item": {
                "type": "message",
                "role": "assistant",
                "content": [],
            },
        });
        assert!(extract_response_content(Some(&chunk)).is_none());
    }

    #[test]
    fn test_extract_response_with_tool_calls() {
        let response = serde_json::json!({
            "model": "gpt-4",
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": "tc_1",
                        "function": {"name": "search", "arguments": "{\"q\":\"rust\"}"}
                    }]
                }
            }]
        });
        let token_data = extract_token_data(None, Some(&response)).unwrap();
        assert_eq!(token_data.tool_calls.len(), 1);
        assert!(token_data.tool_calls[0].contains("search"));
    }

    #[test]
    fn test_extract_sse_reasoning_content_accumulation() {
        let chunk = serde_json::json!({
            "model": "qwen",
            "choices": [
                {"delta": {"content": "a", "reasoning_content": "think1"}},
                {"delta": {"content": "b", "reasoning_content": "think2"}}
            ]
        });
        let (content, reasoning, _) =
            extract_response_content(Some(&chunk)).expect("should extract");
        assert_eq!(content, "ab");
        assert_eq!(reasoning, Some("think1think2".to_string()));
    }

    #[test]
    fn test_extract_tool_calls_skips_missing_function() {
        let response = serde_json::json!({
            "model": "gpt-4",
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "answer",
                    "tool_calls": [{"id": "tc_1"}]
                }
            }]
        });
        let (content, _, tool_calls) =
            extract_response_content(Some(&response)).expect("should extract content");
        assert_eq!(content, "answer");
        assert!(
            tool_calls.is_empty(),
            "tool_call without function should be skipped"
        );
    }

    /// SysOM's Copilot streams spell the assistant's tool calls
    /// `choices[].message.tool_use` — an array of
    /// `{index, id, type, function: {name, arguments}}` — instead of the
    /// OpenAI `tool_calls`. The extractor read only the OpenAI spelling, so
    /// a SysOM tool call counted zero tool tokens in the manual counters and
    /// the drain estimate.
    #[test]
    fn sysom_tool_use_snapshots_yield_tool_calls() {
        let response = serde_json::json!({
            "model": "qwen3-coder-plus",
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_use": [{
                        "index": 0,
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": "{\"file_path\":\"/tmp/a.md\"}"}
                    }]
                }
            }]
        });
        let (_, _, tool_calls) =
            extract_response_content(Some(&response)).expect("a SysOM tool call must count");
        assert_eq!(
            tool_calls,
            vec!["read_file: {\"file_path\":\"/tmp/a.md\"}".to_string()]
        );
    }

    /// A SysOM snapshot can carry text and tool calls together: both feed the
    /// counters (the text as content, the call as its `name: arguments`
    /// string), exactly like an OpenAI message carrying both.
    #[test]
    fn sysom_tool_use_alongside_content_is_extracted() {
        let response = serde_json::json!({
            "choices": [{
                "message": {
                    "content": "Reading the file first.",
                    "tool_use": [{
                        "index": 0,
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": "{\"file_path\":\"/tmp/a.md\"}"}
                    }]
                }
            }]
        });
        let (content, _, tool_calls) =
            extract_response_content(Some(&response)).expect("text and calls must both count");
        assert_eq!(content, "Reading the file first.");
        assert_eq!(tool_calls.len(), 1);
        assert!(tool_calls[0].starts_with("read_file: "));
    }

    /// Anthropic streams deliver the answer as `content_block_delta` events and
    /// complete bodies as `content[]` blocks; neither shape was recognised, so
    /// the manual counters recorded a real answer as zero output tokens.
    #[test]
    fn anthropic_shapes_yield_content_reasoning_and_tool_calls() {
        let delta = serde_json::json!({
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "hello there"}
        });
        let (content, reasoning, tool_calls) =
            extract_response_content(Some(&delta)).expect("text delta extracts");
        assert_eq!(content, "hello there");
        assert!(reasoning.is_none());
        assert!(tool_calls.is_empty());

        let thinking = serde_json::json!({
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "let me think"}
        });
        let (_, reasoning, _) =
            extract_response_content(Some(&thinking)).expect("thinking extracts");
        assert_eq!(reasoning.as_deref(), Some("let me think"));

        let body = serde_json::json!({
            "id": "msg_1",
            "content": [
                {"type": "text", "text": "the answer"},
                {"type": "tool_use", "id": "toolu_1", "name": "get_weather",
                 "input": {"city": "Paris"}}
            ]
        });
        let (content, _, tool_calls) =
            extract_response_content(Some(&body)).expect("complete body extracts");
        assert_eq!(content, "the answer");
        assert_eq!(tool_calls.len(), 1);
        assert!(tool_calls[0].starts_with("get_weather: "));
    }

    /// Qoder's gateway sends the tool-call arguments as a complete object
    /// inside its `statusCode`/`body` envelope. The estimate used to read only
    /// text arguments, so a fallback estimate counted `name: ` and dropped the
    /// parameter text. Only the enveloped path gains the object read: a plain
    /// OpenAI body keeps the text-only behaviour, so no other provider's
    /// estimate moves.
    #[test]
    fn test_qoder_envelope_object_arguments_join_the_estimate() {
        let inner = serde_json::json!({
            "choices": [{"message": {
                "content": "",
                "tool_calls": [{"function": {
                    "name": "lookup",
                    "arguments": {"city": "Paris"}
                }}]
            }}]
        });
        let enveloped = serde_json::json!({
            "statusCode": 200,
            "statusCodeValue": 200,
            "body": inner.to_string()
        });
        let (_, _, tool_calls) =
            extract_response_content(Some(&enveloped)).expect("an enveloped call must extract");
        assert_eq!(tool_calls, vec![r#"lookup: {"city":"Paris"}"#.to_string()]);

        let plain = serde_json::json!({
            "choices": [{"message": {"tool_calls": [{"function": {
                "name": "lookup", "arguments": {"city": "Paris"}
            }}]}}]
        });
        let (_, _, tool_calls) =
            extract_response_content(Some(&plain)).expect("the call name still extracts");
        assert_eq!(tool_calls, vec!["lookup: ".to_string()]);
    }

    #[test]
    fn responses_terminal_and_nonstreaming_extract_content_reasoning_and_tool_calls() {
        let incomplete = serde_json::json!({
            "type": "response.incomplete",
            "response": {
                "id": "resp_inc_1",
                "status": "incomplete",
                "output": [
                    {
                        "type": "reasoning",
                        "id": "rs_1",
                        "content": [{"type": "reasoning_text", "text": "Think "}],
                        "summary": [{"type": "summary_text", "text": "Plan"}]
                    },
                    {
                        "type": "message",
                        "id": "msg_1",
                        "content": [{"type": "output_text", "text": "Partial"}]
                    },
                    {
                        "type": "function_call",
                        "id": "fc_1",
                        "call_id": "call_1",
                        "name": "bash",
                        "arguments": "{\"cmd\":\"ls\"}"
                    },
                    {
                        "type": "local_shell_call",
                        "id": "sh_1",
                        "call_id": "call_2",
                        "action": {"type": "exec", "command": ["pwd"]}
                    }
                ]
            }
        });
        let (content, reasoning, calls) =
            extract_response_content(Some(&incomplete)).expect("terminal event extracts");
        assert_eq!(content, "Partial");
        assert_eq!(reasoning.as_deref(), Some("Think Plan"));
        assert_eq!(calls.len(), 2);
        assert_eq!(calls[0], r#"bash: {"cmd":"ls"}"#);
        assert!(calls[1].starts_with("shell: "));

        // Non-streaming Responses JSON (top-level `output` array).
        let non_streaming = serde_json::json!({
            "id": "resp_ns_1",
            "object": "response",
            "model": "gpt-5",
            "output": [
                {
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": "Reason"}]
                },
                {
                    "type": "message",
                    "content": [
                        {"type": "output_text", "text": "Hello "},
                        {"type": "refusal", "refusal": "declined"}
                    ]
                },
                {
                    "type": "custom_tool_call",
                    "id": "ctc_1",
                    "call_id": "call_3",
                    "name": "apply_patch",
                    "input": "*** Begin Patch"
                }
            ]
        });
        let (content, reasoning, calls) =
            extract_response_content(Some(&non_streaming)).expect("non-streaming body extracts");
        assert_eq!(content, "Hello declined");
        assert_eq!(reasoning.as_deref(), Some("Reason"));
        assert_eq!(calls, vec!["apply_patch: *** Begin Patch"]);
        // Non-streaming Responses passed through `merge_response_tool_calls` must emit once.
        assert_eq!(
            merge_response_tool_calls(&[non_streaming]),
            vec!["apply_patch: *** Begin Patch"]
        );
    }

    #[test]
    fn merge_response_output_recovers_terminal_and_dedups_complete_streams() {
        let terminal_only = vec![serde_json::json!({
            "type": "response.completed",
            "response": {
                "status": "completed",
                "output": [
                    {"type": "reasoning", "id": "rs_0", "summary": [{"type": "summary_text", "text": "Step 1"}]},
                    {"type": "message", "id": "msg_1", "content": [{"type": "output_text", "text": "Part 1. "}]},
                    {"type": "message", "id": "msg_2", "content": [{"type": "output_text", "text": "Part 2."}]},
                    {"type": "function_call", "id": "fc_1", "call_id": "c1", "name": "read", "arguments": "{}"}
                ]
            }
        })];
        let (content, reasoning, calls) = merge_response_output_text(&terminal_only);
        assert_eq!(content, "Part 1. Part 2.");
        assert_eq!(reasoning, "Step 1");
        assert_eq!(calls, vec!["read: {}"]);
        assert_eq!(merge_response_tool_calls(&terminal_only), vec!["read: {}"]);

        // Complete stream with deltas + output_item.done + response.completed must count once.
        let complete = vec![
            serde_json::json!({"type": "response.reasoning_summary_text.delta", "item_id": "rs_0", "output_index": 0, "summary_index": 0, "delta": "Step 1"}),
            serde_json::json!({"type": "response.output_item.done", "output_index": 0, "item": {"type": "reasoning", "id": "rs_0", "summary": [{"type": "summary_text", "text": "Step 1"}]}}),
            serde_json::json!({"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 1, "delta": "Answer"}),
            serde_json::json!({"type": "response.output_text.done", "item_id": "msg_1", "output_index": 1, "text": "Answer"}),
            serde_json::json!({"type": "response.output_item.done", "output_index": 1, "item": {"type": "message", "id": "msg_1", "content": [{"type": "output_text", "text": "Answer"}]}}),
            serde_json::json!({"type": "response.output_item.added", "output_index": 2, "item": {"type": "function_call", "id": "fc_1", "call_id": "c1", "name": "read", "arguments": ""}}),
            serde_json::json!({"type": "response.function_call_arguments.delta", "item_id": "fc_1", "output_index": 2, "delta": "{}"}),
            serde_json::json!({"type": "response.output_item.done", "output_index": 2, "item": {"type": "function_call", "id": "fc_1", "call_id": "c1", "name": "read", "arguments": "{}"}}),
            serde_json::json!({
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "output": [
                        {"type": "reasoning", "id": "rs_0", "summary": [{"type": "summary_text", "text": "Step 1"}]},
                        {"type": "message", "id": "msg_1", "content": [{"type": "output_text", "text": "Answer"}]},
                        {"type": "function_call", "id": "fc_1", "call_id": "c1", "name": "read", "arguments": "{}"}
                    ]
                }
            }),
        ];
        let (content, reasoning, calls) = merge_response_output_text(&complete);
        assert_eq!(content, "Answer");
        assert_eq!(reasoning, "Step 1");
        assert_eq!(calls, vec!["read: {}"]);
        assert_eq!(merge_response_tool_calls(&complete), vec!["read: {}"]);
    }

    #[test]
    fn merge_response_output_text_merges_partial_tool_announcement_and_sibling_terminal_items() {
        let chunks = vec![
            serde_json::json!({
                "type": "response.output_text.delta",
                "item_id": "msg_a",
                "output_index": 0,
                "delta": "First. "
            }),
            serde_json::json!({
                "type": "response.output_item.added",
                "output_index": 2,
                "item": {
                    "type": "function_call",
                    "id": "fc_a",
                    "call_id": "call_a",
                    "name": "search",
                    "arguments": ""
                }
            }),
            serde_json::json!({
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "id": "msg_a",
                            "content": [{"type": "output_text", "text": "First. "}]
                        },
                        {
                            "type": "message",
                            "id": "msg_b",
                            "content": [{"type": "output_text", "text": "Second."}]
                        },
                        {
                            "type": "function_call",
                            "id": "fc_a",
                            "call_id": "call_a",
                            "name": "search",
                            "arguments": "{\"q\":\"rust\"}"
                        },
                        {
                            "type": "function_call",
                            "id": "fc_b",
                            "call_id": "call_b",
                            "name": "read",
                            "arguments": "{\"path\":\"lib.rs\"}"
                        }
                    ]
                }
            }),
        ];
        let (content, reasoning, calls) = merge_response_output_text(&chunks);
        assert_eq!(content, "First. Second.");
        assert!(reasoning.is_empty());
        assert_eq!(
            calls,
            vec!["search: {\"q\":\"rust\"}", "read: {\"path\":\"lib.rs\"}"]
        );
    }

    #[test]
    fn extract_token_data_reads_responses_request_and_nonstreaming_response() {
        let request = serde_json::json!({
            "model": "gpt-5",
            "instructions": "Be concise.",
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "Check files"}]},
                {"type": "function_call", "call_id": "c1", "name": "ls", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "c1", "output": "a.rs"}
            ],
            "tools": [{"type": "function", "name": "ls"}]
        });
        let response = serde_json::json!({
            "id": "resp_1",
            "object": "response",
            "model": "gpt-5",
            "output": [
                {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Found a.rs"}]},
                {"type": "message", "content": [{"type": "output_text", "text": "Only a.rs exists."}]}
            ]
        });
        let data = extract_token_data(Some(&request), Some(&response))
            .expect("Responses request + response must extract");
        assert_eq!(data.model, "gpt-5");
        assert_eq!(data.request_messages.len(), 4);
        assert_eq!(data.request_messages[0].role, "system");
        assert_eq!(data.request_messages[0].content, "Be concise.");
        assert_eq!(data.request_messages[1].content, "Check files");
        assert_eq!(data.request_messages[2].role, "assistant");
        assert_eq!(data.request_messages[2].content, "ls: {}");
        assert_eq!(data.request_messages[3].role, "tool");
        assert_eq!(data.request_messages[3].content, "a.rs");
        assert_eq!(data.tools.len(), 1);
        assert_eq!(data.reasoning_content.as_deref(), Some("Found a.rs"));
        assert_eq!(data.response_content[0].content, "Only a.rs exists.");
    }

    #[test]
    fn merge_response_output_text_recovers_full_refusal_after_partial_delta() {
        for partial in ["I can't", "with that."] {
            let chunks = vec![
                serde_json::json!({"type": "response.refusal.delta", "item_id": "msg_1", "output_index": 0, "delta": partial}),
                serde_json::json!({"type": "response.refusal.done", "item_id": "msg_1", "output_index": 0, "refusal": "I can't help with that."}),
            ];
            let (content, reasoning, tool_calls) = merge_response_output_text(&chunks);
            assert_eq!(content, "I can't help with that.", "partial={partial:?}");
            assert!(reasoning.is_empty());
            assert!(tool_calls.is_empty());
        }
    }

    #[test]
    fn test_merge_response_tool_calls_preserves_distinct_gemini_calls_and_partial_args() {
        let chunks = vec![
            serde_json::json!({
                "candidates": [
                    {"index": 0, "content": {"parts": []}},
                    {"index": 1, "content": {"parts": [
                        {"functionCall": {
                            "id": "c1",
                            "name": "write_file",
                            "partialArgs": [{"jsonPath": "$.path", "stringValue": "a.rs"}],
                            "willContinue": true
                        }}
                    ]}}
                ]
            }),
            serde_json::json!({
                "candidates": [{"index": 1, "content": {"parts": [
                    {"functionCall": {}}
                ]}}]
            }),
            serde_json::json!({
                "candidates": [{"index": 1, "content": {"parts": [
                    {"functionCall": {"id": "c2", "name": "read_file", "args": {"path": "b.rs"}}}
                ]}}]
            }),
        ];
        let merged = merge_response_tool_calls(&chunks);
        assert_eq!(
            merged,
            vec![
                r#"write_file: {"path":"a.rs"}"#.to_string(),
                r#"read_file: {"path":"b.rs"}"#.to_string(),
            ]
        );
    }
}
