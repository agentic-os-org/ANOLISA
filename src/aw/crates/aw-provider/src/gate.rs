//! Execution gate classification for runtime-admitted semantic Hooks.
//!
//! Sharing one explicit gate model across protocol checking, static policy
//! admission and Host dispatch keeps new Hook points on the same bounded
//! execution pipeline without allowing synthetic blocking or unverified rewrites.

/// Authority class governing candidate effects and failure actions for a Hook.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum GateKind {
    /// Allows observation and policy blocking without payload mutation.
    Decision,
    /// Allows observation and an explicit payload mutation slot, plus blocking where defined.
    Mutation(MutationSlot),
    /// Allows observation only; blocking, mutation and withholding are forbidden.
    Lifecycle,
}

/// Authorized payload slot rewritable by a [`GateKind::Mutation`] Hook.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum MutationSlot {
    /// Pre-tool argument object (`replace_input`), retaining original keys.
    PreToolInput,
    /// Final post-tool projected text slot (`replace_result`), never blocking completion.
    PostToolResult,
}

/// Runtime execution contract for one implemented semantic Hook event.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct EventGate {
    event: &'static str,
    kind: GateKind,
    has_tool_payload: bool,
    allows_native_hook: bool,
}

impl EventGate {
    const fn new(event: &'static str, kind: GateKind) -> Self {
        Self {
            event,
            kind,
            has_tool_payload: false,
            allows_native_hook: false,
        }
    }

    const fn tool_decision(event: &'static str) -> Self {
        Self {
            has_tool_payload: true,
            ..Self::new(event, GateKind::Decision)
        }
    }

    const fn tool_mutation(event: &'static str, slot: MutationSlot) -> Self {
        Self {
            event,
            kind: GateKind::Mutation(slot),
            has_tool_payload: true,
            allows_native_hook: true,
        }
    }

    /// All runtime-admitted semantic Hook gates in canonical configuration order.
    pub const ALL: &'static [Self] = &[
        Self::new("session.start", GateKind::Lifecycle),
        Self::new("input.submit", GateKind::Decision),
        Self::tool_mutation("tool.before", MutationSlot::PreToolInput),
        Self::tool_decision("permission.request"),
        Self::tool_mutation("tool.after", MutationSlot::PostToolResult),
        Self::new("compact.before", GateKind::Decision),
        Self::new("compact.after", GateKind::Lifecycle),
        Self::new("turn.stop", GateKind::Decision),
        Self::new("session.end", GateKind::Lifecycle),
        Self::new("model.before_request", GateKind::Decision),
        Self::tool_decision("security.violation"),
    ];

    /// Looks up the runtime gate contract for an implemented semantic Hook name.
    pub fn for_event(event: &str) -> Option<Self> {
        Self::ALL.iter().copied().find(|gate| gate.event == event)
    }

    /// Returns the canonical semantic Hook name.
    pub const fn event(self) -> &'static str {
        self.event
    }

    /// Returns the execution gate class for this Hook.
    pub const fn kind(self) -> GateKind {
        self.kind
    }

    /// Returns the authorized rewrite slot when this Hook is a mutation gate.
    pub const fn mutation_slot(self) -> Option<MutationSlot> {
        match self.kind {
            GateKind::Mutation(slot) => Some(slot),
            GateKind::Decision | GateKind::Lifecycle => None,
        }
    }

    /// Returns whether normalized events carry `tool` metadata and admit tool selectors.
    pub const fn has_tool_payload(self) -> bool {
        self.has_tool_payload
    }

    /// Returns whether uninterpreted `native-hook/v1alpha1` steps are defined for this Hook.
    pub const fn allows_native_hook(self) -> bool {
        self.allows_native_hook
    }

    /// Returns whether a candidate Provider or boolean Hook effect is permitted by this gate.
    pub fn allows_effect(self, effect: &str) -> bool {
        (effect == "ask" && matches!(self.event, "tool.before" | "permission.request"))
            || matches!(
                (self.kind, effect),
                (_, "observe")
                    | (
                        GateKind::Decision | GateKind::Mutation(MutationSlot::PreToolInput),
                        "block"
                    )
                    | (
                        GateKind::Mutation(MutationSlot::PreToolInput),
                        "replace_input"
                    )
                    | (
                        GateKind::Mutation(MutationSlot::PostToolResult),
                        "replace_result"
                    )
            )
    }

    /// Returns whether a step `on_error` failure action is defined for this gate.
    ///
    /// Callers must still verify that the selected Adapter supports blocking or
    /// result withholding at its actual runtime entrypoint.
    pub fn allows_failure_action(self, action: &str) -> bool {
        match action {
            "report" => true,
            "block" => self.allows_effect("block"),
            _ => self.allows_extra_failure_action(action),
        }
    }

    /// Returns whether an entrypoint-scoped `AdapterCapabilities::failure_actions` entry is valid.
    pub fn allows_extra_failure_action(self, action: &str) -> bool {
        self.mutation_slot() == Some(MutationSlot::PostToolResult) && action == "withhold_result"
    }
}
