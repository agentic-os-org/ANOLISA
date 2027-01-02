// ATIF trajectory round model.
//
// Pure algorithms for the round-based trajectory view in the ATIF viewer:
// round grouping, initial (highlighted/default) round selection and
// per-round statistics. Extracted from AtifViewerPage so they can be
// exercised directly without reconstructing the whole page; the viewer
// keeps ownership of fetching, importing, navigation and rendering.
//
// Everything here is pure — no React, no fetching. Inputs are never
// mutated: grouping builds its own round/step arrays, and statistics are
// computed read-only.

import type { AtifStep, AtifToolCall } from '../types';
import type { MessageKey } from '../i18n';

/** Translator matching the i18n `t` function used by the viewer. */
export type Translate = (key: MessageKey, params?: Record<string, string | number>) => string;

export interface Round {
  key: number;
  label: string;
  /** True for the synthetic leading round that only carries the system prompt.
   *  Kept separate from `label` so consumers never branch on translated text. */
  isPreamble: boolean;
  userStep: AtifStep | null;
  steps: AtifStep[];
}

export interface RoundStats {
  toolCallCount: number;
  promptSum: number;
  completionSum: number;
  firstTs?: string;
  preview: string;
}

/** XML-style tag pairs injected into user turns by IDEs/CLIs.
 *  Must stay aligned with `SYSTEM_TAG_PAIRS` in
 *  `crates/agentsight-trajectory-collector/src/store.rs` and
 *  `reuse::summarize::round_ranges` / `server::causal::slice_round` so
 *  dashboard round indices match the backend's `round_index`. */
export const SYSTEM_TAG_PAIRS: ReadonlyArray<readonly [string, string]> = [
  ['<system-reminder>', '</system-reminder>'],
  ['<current_notes_content>', '</current_notes_content>'],
  ['<command-message>', '</command-message>'],
  ['<command-name>', '</command-name>'],
  ['<command-args>', '</command-args>'],
  ['<local-command-caveat>', '</local-command-caveat>'],
  ['<local-command-stdout>', '</local-command-stdout>'],
  ['<local-command-stderr>', '</local-command-stderr>'],
];

function stripSystemTags(text: string): string {
  // Strip SYSTEM_TAG_PAIRS left-to-right by earliest opening tag, matching
  // `strip_system_tags` in `agentsight-trajectory-collector/src/store.rs`.
  let out = '';
  let cursor = 0;
  // Keep one lookahead per tag. Only openings inside a consumed block
  // need a new search. A missing tag stays missing for every suffix.
  const next = SYSTEM_TAG_PAIRS.map(([open]) => text.indexOf(open));
  while (cursor < text.length) {
    let bestPos = -1;
    let bestOpen = '';
    let bestClose = '';
    for (let i = 0; i < SYSTEM_TAG_PAIRS.length; i++) {
      const [open, close] = SYSTEM_TAG_PAIRS[i];
      if (next[i] !== -1 && next[i] < cursor) {
        next[i] = text.indexOf(open, cursor);
      }
      if (next[i] !== -1 && (bestPos === -1 || next[i] < bestPos)) {
        bestPos = next[i];
        bestOpen = open;
        bestClose = close;
      }
    }
    if (bestPos === -1) {
      out += text.slice(cursor);
      break;
    }
    out += text.slice(cursor, bestPos);
    const afterOpen = bestPos + bestOpen.length;
    const closePos = text.indexOf(bestClose, afterOpen);
    if (closePos === -1) {
      // An unclosed system tag swallows the remainder of the message.
      break;
    }
    cursor = closePos + bestClose.length;
  }
  // Scan inward so a long run of spaces inside a prompt is never
  // retried as a trailing match. Preserve the collector's NEL handling.
  const space = /[\s\u0085]/;
  let start = 0;
  let end = out.length;
  while (start < end && space.test(out[start])) start++;
  while (end > start && space.test(out[end - 1])) end--;
  return out.slice(start, end).replace(/\n{3,}/g, '\n\n');
}

function isTypedContentParts(value: unknown): value is Array<Record<string, unknown>> {
  return (
    Array.isArray(value) &&
    value.every(
      part =>
        part !== null &&
        typeof part === 'object' &&
        !Array.isArray(part) &&
        typeof (part as Record<string, unknown>).type === 'string',
    )
  );
}

function inspectUserMessage(message: unknown): { text: string; hasNonText: boolean } {
  if (message === null || message === undefined) {
    return { text: '', hasNonText: false };
  }
  if (isTypedContentParts(message)) {
    const texts: string[] = [];
    let hasNonText = false;
    for (const part of message) {
      if (part.type === 'text') {
        if (typeof part.text === 'string') {
          const cleaned = stripSystemTags(part.text);
          if (cleaned) texts.push(cleaned);
        }
      } else {
        hasNonText = true;
      }
    }
    return { text: texts.join('\n'), hasNonText };
  }
  const raw = typeof message === 'string' ? message : (JSON.stringify(message) ?? '');
  return { text: stripSystemTags(raw), hasNonText: false };
}

/** Render a step message (string or ATIF v1.6+ Array<ContentPart>) as plain text. */
export function formatStepMessage(message: unknown): string {
  if (message === null || message === undefined) return '';
  if (typeof message === 'string') return message;
  if (isTypedContentParts(message)) {
    const parts: string[] = [];
    for (const part of message) {
      if (part.type === 'text' && typeof part.text === 'string') {
        if (part.text) parts.push(part.text);
      } else {
        parts.push(JSON.stringify(part) ?? '');
      }
    }
    return parts.join('\n');
  }
  return JSON.stringify(message) ?? '';
}

/** Strip IDE/CLI-injected context blocks from a user step message. */
export function stripSystemContext(message: unknown): string {
  return inspectUserMessage(message).text;
}

/** Whether a user step carries genuine user-authored text (or a non-text
 *  content part such as an image), matching the backend's round boundary rule. */
export function hasUserAuthoredText(message: unknown): boolean {
  const { text, hasNonText } = inspectUserMessage(message);
  return text.length > 0 || hasNonText;
}

function toolCallsOf(step: AtifStep): AtifToolCall[] {
  return Array.isArray(step.tool_calls) ? step.tool_calls : [];
}

/** Group steps into rounds: a round starts at each genuine user turn (skipping
 *  empty or system-injected user steps) and spans the following steps, matching
 *  backend `reuse::summarize::round_ranges` and `server::causal::slice_round`. */
export function groupIntoRounds(steps: AtifStep[], t: Translate): Round[] {
  const rounds: Round[] = [];
  let userRoundCount = 0;
  for (const step of steps) {
    const isUserTurn = step.source === 'user' && hasUserAuthoredText(step.message);
    if (isUserTurn || rounds.length === 0) {
      if (isUserTurn) userRoundCount++;
      rounds.push({
        key: rounds.length,
        label: isUserTurn ? t('atif.round', { n: userRoundCount }) : t('atif.preamble'),
        isPreamble: !isUserTurn,
        userStep: isUserTurn ? step : null,
        steps: [step],
      });
    } else {
      rounds[rounds.length - 1].steps.push(step);
    }
  }
  return rounds;
}

/** Round to auto-select: prefer the highlighted round, else the first round. */
export function initialRound(rounds: Round[], sections: Set<string>): number | null {
  if (rounds.length === 0) return null;
  if (sections.size > 0) {
    const stepIds = new Set<number>();
    sections.forEach(k => stepIds.add(parseInt(k, 10)));
    for (const round of rounds) {
      if (round.steps.some(s => stepIds.has(s.step_id))) return round.key;
    }
  }
  return rounds[0].key;
}

/** Aggregate per-round statistics: tool-call and token totals, the round's
 *  first timestamp and a whitespace-collapsed preview of its opening
 *  message (the user step's user-authored message, else the first step carrying one). */
export function roundStats(round: Round): RoundStats {
  let toolCallCount = 0, promptSum = 0, completionSum = 0;
  let previewSource = round.userStep ? stripSystemContext(round.userStep.message) : '';
  for (const s of round.steps) {
    toolCallCount += toolCallsOf(s).length;
    promptSum += s.metrics?.prompt_tokens ?? 0;
    completionSum += s.metrics?.completion_tokens ?? 0;
    if (previewSource) continue;

    // Only the opening user step can carry authored text. Keep attachments
    // without reintroducing injected text from any user step in the round.
    if (s.source !== 'user') {
      previewSource = formatStepMessage(s.message).trim();
    } else if (isTypedContentParts(s.message)) {
      previewSource = formatStepMessage(s.message.filter(part => part.type !== 'text'));
    }
  }
  const preview = previewSource
    .replace(/\s+/g, ' ')
    .trim();
  return { toolCallCount, promptSum, completionSum, firstTs: round.steps.find(s => s.timestamp)?.timestamp, preview };
}
