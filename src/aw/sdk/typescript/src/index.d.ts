export type Availability = "required" | "native_fallback";
export interface Capabilities {
  adapter: string;
  version: string;
  entrypoint: string;
  events: Record<string, string[]>;
  post_permission?: boolean;
  failure_actions?: Record<string, string[]>;
}
export interface Hook {
  event: string;
  step: string;
  on_error: string;
  budget_ms: number;
  ask?: boolean;
  replace_input?: boolean;
  post_permission?: boolean;
  event_tools?: string[];
  step_tools?: string[];
  /** Tools whose checked result the final callback can deliver. */
  delivery_tools?: string[];
  protects_result?: boolean;
  shadow?: { event_tools: string[]; step_tools: string[]; only: boolean };
  assurance?: "enforce" | "best_effort";
  replace_result?: boolean;
  skill_check?: boolean;
}
export interface Routes {
  explicit_hooks?: boolean;
  native_argv?: string[];
  require_final_input?: boolean;
  events: Record<
    string,
    {
      budget_ms: number;
      approval_timeout_ms?: number;
      steps: Record<string, string>;
      replacement_step?: string;
    }
  >;
  hooks: Hook[];
  policy_revision?: string;
}
export type ApprovalDecision = "allow_once" | "reject_once" | "cancelled";
export interface ApprovalRequest {
  version: "aw-approval/v1alpha1";
  requestId: string;
  event: "permission.request" | "tool.before";
  instanceId: string;
  sessionId: string;
  configRevision: string;
  expiresAtMs: number;
  reason?: string;
  reasonCode?: string;
  toolCall: { toolCallId: string; name: string; nativeName?: string; rawInputJson: string;
    cwd: string | null; requestedPermissions?: Record<string, string[]> };
}
export interface ApprovalResponse { version: "aw-approval/v1alpha1"; requestId: string; decision: ApprovalDecision }
export interface AcpPermissionOption { optionId: string; kind: "allow_once" | "reject_once" | "allow_always" | "reject_always"; name: string }
export type AcpPermissionResponse = { outcome: { outcome: "cancelled" } | { outcome: "selected"; optionId: string } };
/** Enable nativeNumbers only when Service checks the held integers and binary64 fractions. */
export function checkNativeApprovalInput(raw: string, input: unknown, nativeNumbers?: boolean): void;
export function toAcpPermissionRequest(request: ApprovalRequest): { sessionId: string; toolCall: {
  toolCallId: string; title: string; rawInput: unknown; locations?: { path: string }[];
  content: { type: "content"; content: { type: "text"; text: string } }[] }; options: AcpPermissionOption[] };
export function resolveAcpPermissionResponse(requestId: string, offeredOptions: readonly AcpPermissionOption[], response: unknown): ApprovalResponse;
export class SingleUseAcpOptions {
  private constructor();
  static fromNative(options: readonly AcpPermissionOption[]): SingleUseAcpOptions;
  response(decision: ApprovalDecision): AcpPermissionResponse;
}
export type ApprovalPresenter = (request: ApprovalRequest, signal: AbortSignal) =>
  ApprovalDecision | ApprovalResponse | Promise<ApprovalDecision | ApprovalResponse>;
export function presentApprovals(endpoint: string, identity: { generation: string; config_revision: string },
  instanceId: string, callback: ApprovalPresenter, signal: AbortSignal): Promise<void>;
export interface InstanceOptions {
  onApprovalRequested?: ApprovalPresenter;
  /** Accept policy updates between sdk/application sessions. */
  reloadable?: boolean;
  endpoint: string;
  target: string;
  capabilities: Capabilities;
  availability: Availability;
  cwd?: string;
  environment?: Record<string, string>;
  config?: string;
  timeoutMs?: number;
  reconnectMs?: number;
  /** Return true only after the application has installed the supplied callback routes. */
  install: (routes: Routes) => boolean | Promise<boolean>;
}
export class AwError extends Error {
  readonly code: string;
  readonly unavailable: boolean;
  readonly requestSent: boolean;
}
export class Instance {
  constructor(options: InstanceOptions);
  readonly state: "detached" | "ready" | "unavailable" | "closed";
  readonly lastError?: Error;
  readonly applicationId?: string;
  /** Publish cooperative support; attach automatically only when explicitly selected. */
  listen(options?: { automatic?: boolean }): void;
  /** Register and confirm actual installed callbacks; never starts AW or an Agent. */
  connect(): Promise<boolean>;
  /** Enable one bounded reconnect attempt at a time; known policy errors stop the loop. */
  start(): void;
  /** Reconcile pending uncertain child Task releases independently of active siblings. */
  retryRelease(): Promise<void>;
  stop(): Promise<void>;
  task(options?: {
    signal?: AbortSignal;
    cwd?: string;
    environment?: Record<string, string>;
    deferAcknowledgement?: boolean;
  }): Promise<Task>;
  closeAttached(): Promise<void>;
  close(): Promise<void>;
}
export class Task {
  private constructor();
  readonly fallback: boolean;
  readonly routes: Routes;
  /** Confirm a Task opened with deferAcknowledgement after native installation. */
  acknowledge(): Promise<void>;
  /** Requires the sdk profile; the application adopts the returned decision. */
  emit<Event extends keyof SemanticLifecycle>(
    event: Event,
    payload: SemanticLifecycle[Event],
    signal?: AbortSignal,
  ): Promise<SemanticDecision>;
  emit(
    event: "input.submit",
    payload: { session_id: string; turn_id: string; text: string },
    signal?: AbortSignal,
  ): Promise<SemanticDecision>;
  emit(
    event: "tool.before" | "permission.request",
    payload: SemanticTool,
    signal?: AbortSignal,
  ): Promise<SemanticDecision>;
  emit(
    event: "tool.after",
    payload: SemanticTool & { result: unknown },
    signal?: AbortSignal,
  ): Promise<SemanticDecision>;
  invoke(
    hook: Hook,
    payload: unknown,
    signal?: AbortSignal,
  ): Promise<{
    code: number;
    stdout: Uint8Array;
    stderr: Uint8Array;
    reasonCode?: string;
    approvalDecision?: "allow_once";
  }>;
  /** Drain an interrupted native event; does not inherit an aborted task signal. */
  closeEvent(hook: Hook, payload: unknown): Promise<void>;
  close(): Promise<void>;
}

export type ModelApi = "responses" | "chat-completions" | "anthropic-messages";

export interface SemanticLifecycle {
  "model.before_request": {
    session_id: string;
    turn_id?: string;
    model_request: { request_id: string; attempt: number; model: string; api: ModelApi; body_sha256: string };
  };
  "compact.before": {
    session_id: string;
    turn_id?: string;
    compaction_context?: { scope: "history" | "selected"; messages: Record<string, unknown>[] };
    compaction: { id: string; trigger: "manual" | "automatic" | "unknown"; context_revision?: string };
  };
  "session.start": { session_id: string; session_epoch?: string };
  "turn.stop": { session_id: string; turn_id: string; reason: string; attempt_id?: string };
  "session.end": { session_id: string; reason: string; session_epoch?: string };
}

export interface SemanticTool {
  raw_input_json?: string;
  cwd?: string | null;
  native_name?: string;
  requested_permissions?: Record<string, string[]>;
  reason?: string;
  reason_code?: string;
  session_id: string;
  call_id: string;
  name: string;
  input: Record<string, unknown>;
}
export interface SemanticDecision {
  reason_code?: string;
  decision: "continue" | "block" | "withhold";
  coverage: "checked" | "unavailable" | "not_configured";
  updated_input?: Record<string, unknown>;
  replaced_result?: unknown;
}

/** Install Sources first; prepare before protected input or the first native tool. */
export class Admission {
  constructor(
    instance: Instance,
    options: {
      events: string[];
      timeoutMs?: number;
      cwd?: string;
      environment?: Record<string, string>;
      deferAcknowledgement?: boolean;
    },
  );
  readonly task?: Task;
  readonly fallback: boolean;
  readonly routes:
    | Routes
    | {
        events: Record<string, never>;
        hooks: Pick<Hook, "event" | "budget_ms">[];
      };
  /** Current Task is acknowledged, live and belongs to the active registration. */
  readonly attached: boolean;
  /** Deployment error that degraded this side attachment to unknown policy. */
  readonly diagnostic?: unknown;
  /**
   * Guard missing routes locally. Cancellation and closure reject; deployment
   * errors are reported once, stay on `diagnostic` and return undefined.
   */
  prepareAttached(signal?: AbortSignal): Promise<Routes | undefined>;
  prepare(signal?: AbortSignal): Promise<void>;
  emit: Task["emit"];
  invoke: Task["invoke"];
  cancel(): void;
  closeAttached(): Promise<void>;
  close(): Promise<void>;
}
/** Whether a side attachment degrades on this AW fault; reports it once. */
export function degradesAttachment(instance: Instance, error: unknown): boolean;
