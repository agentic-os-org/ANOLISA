/** Map final Anthropic tool blocks to native Claude callback identities. */
import { createHash } from 'node:crypto';
import { isDeepStrictEqual } from 'node:util';

export function finalRoutes(hooks) {
  const handlers = hooks.filter(hook => hook.event === 'security.violation');
  const action = handlers[0]?.on_error;
  // A report route is the neutral trigger for a shadow-only event. Rust omits
  // shadow routes from the native callback path when enforcing steps exist.
  if (!['block', 'report'].includes(action) || handlers.some(hook => hook.on_error !== action)) {
    throw Error('AW final gate requires consistent final routes');
  }
  return { handlers, enforce: action === 'block' };
}

export function finalBody(gate, enforce) {
  if (enforce) return gate;
  return async (body, signal) => {
    signal?.throwIfAborted();
    try { await gate(body, signal); } catch { /* No supported observation. */ }
    signal?.throwIfAborted();
    return body;
  };
}

export const WITHHELD = 'AW withheld the final tool result';
const digest = value => createHash('sha256').update(JSON.stringify(value ?? null)).digest('hex');
const cacheControl = value => value === undefined || (value?.type === 'ephemeral' &&
  Object.keys(value).every(key => ['type', 'ttl'].includes(key)) &&
  (value.ttl === undefined || ['5m', '1h'].includes(value.ttl)));

// Cache placement is transport metadata; validate it before comparing history.
function resultDigest(block) {
  const { cache_control, ...result } = block;
  if (Array.isArray(result.content)) result.content = result.content.map(item => {
    if (item?.type !== 'text') return item;
    const { cache_control, ...text } = item;
    return text;
  });
  return digest(result);
}

export function createToolGate(records, invoke) {
  const receipts = new Map();
  return async (body, signal, budget = {}, initialIdentities) => {
    if (Buffer.byteLength(body) > 16 * 1024 * 1024) throw Error('AW model request exceeds limit');
    const request = JSON.parse(body);
    const session = JSON.parse(request.metadata?.user_id ?? '{}').session_id;
    if (typeof session !== 'string' || !session || !Array.isArray(request.messages)) {
      throw Error('AW final gate requires native session and messages');
    }
    const identities = initialIdentities ?? await records(signal, budget);
    signal?.throwIfAborted();
    const calls = new Map();
    const seen = new Set();
    const checked = [];
    for (const message of request.messages) {
      if (!Array.isArray(message.content)) continue;
      for (const block of message.content) {
        if (block.type === 'tool_use') {
          if (message.role !== 'assistant' || calls.has(block.id)) {
            throw Error('AW final gate found an ambiguous tool call');
          }
          calls.set(block.id, block);
        }
        if (block.type !== 'tool_result') continue;
        if (Object.keys(block).some(key => !['type', 'tool_use_id', 'content', 'is_error', 'cache_control'].includes(key)) ||
            (block.is_error !== undefined && typeof block.is_error !== 'boolean') || !cacheControl(block.cache_control)) {
          throw Error('AW final gate found an unsupported result envelope');
        }
        const id = block.tool_use_id;
        if (message.role !== 'user' || typeof id !== 'string' || !id || seen.has(id)) {
          throw Error('AW final gate found an ambiguous tool result');
        }
        seen.add(id);
        const call = calls.get(id);
        const native = identities[id];
        const nativeDigest = digest(native);
        checked.push({ block, id, nativeDigest });
        const key = JSON.stringify([session, id]);
        const text = typeof block.content === 'string' || (Array.isArray(block.content) &&
          block.content.every(item => item?.type === 'text' && typeof item.text === 'string' &&
            Object.keys(item).every(key => ['type', 'text', 'cache_control'].includes(key)) && cacheControl(item.cache_control)));
        const hash = resultDigest(block);
        const previous = receipts.get(key);
        if (previous) {
          if (!text || previous.call !== digest(call) || previous.native !== nativeDigest) block.content = WITHHELD;
          else if (previous.source === hash) { if (previous.withheld) block.content = WITHHELD; }
          else if (previous.delivered !== hash) block.content = WITHHELD;
          continue;
        }
        let allowed = text && native && call && native.session_id === session &&
          native.tool_name === call.name && isDeepStrictEqual(native.tool_input, call.input) &&
          !native.ambiguous && receipts.size < 1024;
        if (allowed) {
          const payload = { ...native, hook_event_name: 'AWFinalToolResult',
            tool_response: { content: typeof block.content === 'string'
              ? [{ type: 'text', text: block.content }] : block.content,
            isError: block.is_error === true } };
          try { allowed = await invoke(payload, signal); }
          catch { allowed = false; }
        }
        if (!allowed) block.content = WITHHELD;
        if (receipts.size < 1024) receipts.set(key, {
          call: digest(call), native: nativeDigest, source: hash,
          delivered: resultDigest(block), withheld: !allowed,
        });
      }
    }
    const current = await records(signal, budget);
    signal?.throwIfAborted();
    for (const { block, id, nativeDigest } of checked) {
      if (digest(current[id]) !== nativeDigest) block.content = WITHHELD;
    }
    return JSON.stringify(request);
  };
}
