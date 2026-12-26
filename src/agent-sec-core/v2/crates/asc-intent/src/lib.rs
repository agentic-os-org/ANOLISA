//! Checks intent drift and generates unapproved Cedar candidates from tasks, commands or rules;
//! base policy is never updated and permission mapping, PDP intersection and execution happen
//! downstream. The model flow lives in `policy_generator.rs`; the deterministic, model-free flow
//! lives in `spec.rs`.

#![forbid(unsafe_code)]
#![deny(missing_docs)]

mod command_files;
pub mod drift;
mod intent_extraction;
mod policy_generator;
mod policy_summary;
mod policy_validation;
/// Structured requirements shared by terminal input and model prefill.
pub mod requirements;
mod spec;
mod task_normalization;
mod task_render;
/// Independent checks for unapproved policies.
pub mod verify;

pub use command_files::required_outputs;
pub use intent_extraction::{
    CommandInput, DRAFT_VERSION, INTENT_BUDGET, IntentError, MAX_COMMAND_BYTES, MAX_CWD_BYTES,
    PROMPT_VERSION, PolicyDraft, PolicyResponse, TaskInput, generate_policy_draft, reasons_valid,
    validate_policy_response,
};
pub use policy_generator::{
    CANDIDATE_VERSION, COVERAGE_NOTE, CandidatePolicy, CommandPolicyOutcome, HUMAN_GATE_NOTE,
    LAUNCH_VIEW_NOTE, MAX_CANDIDATE_BYTES, MAX_PROPOSAL_TTL, ProposalContext, ProposalError,
    ProposalOutcome, RUNTIME_VIEW_NOTE, propose_command, propose_task, propose_task_for_agent,
};
pub use policy_summary::{ActionCategory, PathScope, Permission, PolicySummary, summarize};
pub use policy_validation::{
    Artifact, CEDAR_SCHEMA, HumanGate, MAX_POLICY_BYTES, PolicyError, confirmation_gaps,
    human_gates, launch_view_gaps, prepare_policy, prepare_task_candidate,
    prepare_task_candidate_with_source, prepare_task_policy, requirement_coverage,
    runtime_view_gaps, validate_task_agent_type,
};
pub use spec::{IntentSpec, SPEC_VERSION, SpecError, compile_spec};
pub use task_render::render_task_policy;
