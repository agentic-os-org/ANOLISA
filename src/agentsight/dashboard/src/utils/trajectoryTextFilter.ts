import type { AtifStep } from '../types';

function jsonText(value: unknown): string {
  return typeof value === 'string' ? value : JSON.stringify(value) ?? '';
}

function matchesToolContent(value: unknown, needle: string): boolean {
  if (jsonText(value).toLowerCase().includes(needle)) return true;
  // Tool details indent structured JSON. Only a colon-space or a line break
  // can distinguish a displayed substring from the compact form above.
  return value !== null && typeof value === 'object'
    && (needle.includes(': ') || needle.includes('\n'))
    && JSON.stringify(value, null, 2).toLowerCase().includes(needle);
}

function stepMessageText(message: unknown): string {
  if (message == null) return '';
  if (typeof message === 'string') return message;
  if (
    Array.isArray(message) &&
    message.every(
      (part) =>
        part !== null &&
        typeof part === 'object' &&
        !Array.isArray(part) &&
        typeof (part as Record<string, unknown>).type === 'string',
    )
  ) {
    const parts: string[] = [];
    for (const part of message as Array<Record<string, unknown>>) {
      if (part.type === 'text' && typeof part.text === 'string') {
        if (part.text) parts.push(part.text);
      } else {
        parts.push(jsonText(part));
      }
    }
    return parts.join('\n');
  }
  return jsonText(message);
}

/** Match a literal, case-insensitive query against a round's captured content. */
export function roundMatchesText(steps: AtifStep[], query: string): boolean {
  const needle = query.trim().toLowerCase();
  if (!needle) return true;
  const matches = (value: unknown) => typeof value === 'string' && value.toLowerCase().includes(needle);
  return steps.some((step) => {
    if (matches(stepMessageText(step.message)) || matches(step.reasoning_content)) return true;
    for (const call of Array.isArray(step.tool_calls) ? step.tool_calls : []) {
      if (!call || typeof call !== 'object') continue;
      if (matches(call.function_name) || matchesToolContent(call.arguments, needle)) return true;
    }
    const results = step.observation?.results;
    for (const result of Array.isArray(results) ? results : []) {
      if (!result || typeof result !== 'object') continue;
      if (result.content != null && matchesToolContent(result.content, needle)) return true;
    }
    return false;
  });
}
