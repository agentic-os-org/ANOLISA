import { truncateText } from "./truncate-text.js";

export type RuntimeLlmCompleteFn = (params: {
  messages: Array<{ role: "system" | "user" | "assistant"; content: string }>;
  systemPrompt?: string;
  maxTokens?: number;
  purpose?: string;
}) => Promise<{ text: string }>;

type SummaryResult = string | { preview: string };
export type SummarizeFn = (text: string) => Promise<SummaryResult>;

export const MAX_PARALLEL_SUMMARIES = 4;
const RETRY_COOLDOWN_MS = 60_000;

/** Shared by assemble and afterTurn for one resident session. */
export class SessionSummaryRequests {
  private readonly pending = new Map<string, Promise<SummaryResult>>();
  private retryAt = 0;
  private retired = false;
  private probe?: { invocation: symbol; result: Promise<SummaryResult> };

  constructor(
    private readonly runBounded: (run: () => Promise<SummaryResult>) => Promise<SummaryResult>,
  ) {}

  retire(): void {
    this.retired = true;
  }

  request(text: string, summarize: SummarizeFn, invocation: symbol): Promise<SummaryResult> {
    const existing = this.pending.get(text);
    if (existing) return existing;

    const admittedRetryAt = this.retryAt;
    const probing = admittedRetryAt !== 0;
    if (this.retired || Date.now() < admittedRetryAt) {
      return Promise.resolve({ preview: fallbackSummary(text) });
    }
    if (this.pending.size >= (probing ? 1 : MAX_PARALLEL_SUMMARIES)) {
      const preview = { preview: fallbackSummary(text) };
      const probe = this.probe;
      // Let the invocation that started the probe resume its waiting turn
      // after recovery. Other invocations can still return previews immediately.
      return probe?.invocation === invocation
        ? probe.result.then(() => this.retryAt === 0
          ? this.request(text, summarize, invocation)
          : preview)
        : Promise.resolve(preview);
    }

    // Reserve the slot before invoking even a synchronously throwing host callback.
    const request = Promise.resolve()
      .then(() => this.runBounded(async () => {
        // A queued request may reach the provider after its session was retired
        // or after a different in-flight request started a cooldown.
        if (this.retired || (this.retryAt !== 0 && this.retryAt !== admittedRetryAt)) {
          return { preview: fallbackSummary(text) };
        }
        const result = await Promise.resolve()
          .then(() => summarize(text))
          .catch(() => undefined);
        if (typeof result === "string" && result.length > 0) {
          if (probing) this.retryAt = 0;
          return result;
        }
        this.retryAt = Date.now() + RETRY_COOLDOWN_MS;
        const preview = typeof result === "object" ? result?.preview : undefined;
        return { preview: typeof preview === "string" && preview.length > 0 ? preview : fallbackSummary(text) };
      }))
      .finally(() => {
        this.pending.delete(text);
        if (probing) this.probe = undefined;
      });
    this.pending.set(text, request);
    if (probing) this.probe = { invocation, result: request };
    return request;
  }
}

const SYSTEM_PROMPT = `Summarize this conversation turn. Your summary must:
1. Preserve key entities: function names, class names, file paths, API endpoints, config keys
2. State the core question/request and the conclusion/answer reached
3. Note any decisions made or code changes proposed

Output a concise paragraph (2-4 sentences). No preamble, no bullet points.`;

export function createSummarizer(
  runtimeLlmComplete: RuntimeLlmCompleteFn,
): SummarizeFn {
  return async (text: string) => {
    try {
      const result = await runtimeLlmComplete({
        messages: [{ role: "user", content: text }],
        systemPrompt: SYSTEM_PROMPT,
        purpose: "selective-claw turn summary",
      });
      const rawText = result?.text?.trim() ?? "";
      const summary = stripThinkingTags(rawText);
      if (summary.length > 0) {
        return summary;
      }
      console.warn("[selective-claw] LLM returned empty text, using fallback");
      return { preview: fallbackSummary(text) };
    } catch (err) {
      console.error("[selective-claw] summarize failed:", err);
      return { preview: fallbackSummary(text) };
    }
  };
}

function stripThinkingTags(text: string): string {
  return text.replace(/<think>[\s\S]*?<\/think>/g, "").trim();
}

export function fallbackSummary(text: string): string {
  const firstLine = text.split("\n").find((line) => line.trim().length > 0) ?? text;
  const clean = firstLine.replace(/^(user|assistant|tool):\s*/i, "").trim();
  // The fallback allows up to 80 code points and keeps graphemes whole.
  const summary = truncateText(clean, 80);
  return summary === clean ? summary : summary + "...";
}
