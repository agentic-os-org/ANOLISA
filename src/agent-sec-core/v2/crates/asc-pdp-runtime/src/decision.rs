//! Coordinates five-state outcomes while preserving every matching requirement.

use asc_daemon_protocol::authorization::{
    ApprovalRequirement, ApprovalTarget, CommandRequest, Decision, DecisionVerdict,
    OsAuthorizationRequest, Validate,
};
use asc_policy_cedar::advice::{Advice, AdviceVerdict, Transform};
use asc_policy_types::denial::Denial;

use crate::{PdpError, PdpRuntime, cedar::forbidden, os_permissions::Projection, request};

pub(crate) type ScopedAdvice = (ApprovalTarget, Advice);

#[derive(Default)]
struct Requirements {
    warnings: Vec<String>,
    approval: bool,
    approval_reasons: Vec<String>,
    approval_items: Vec<ApprovalRequirement>,
    transform: Option<Transform>,
}

impl PdpRuntime {
    pub(crate) fn evaluate_request(
        &self,
        input: &OsAuthorizationRequest,
        now: u64,
    ) -> Result<(Decision, Option<Denial>), PdpError> {
        let mut decision = self.base_decision(input, now)?;
        if let Err(error) = self.evaluate_final(input, &mut decision) {
            // SDK errors can contain policy internals, paths or command arguments.
            let (denial, message) = match error {
                PdpError::Denied(denial, message) => (denial, message),
                PdpError::Unsupported(_) | PdpError::Validation(_) => (
                    Denial::UnsupportedProjection,
                    "The sandbox cannot enforce the requested permissions.".into(),
                ),
                PdpError::Evaluation(_) | PdpError::Cedar(_) | PdpError::Configuration(_) => (
                    Denial::EvaluationError {
                        failed_rules: Vec::new(),
                        omitted_rules: 0,
                    },
                    "Policy evaluation failed.".into(),
                ),
            };
            decision.verdict = DecisionVerdict::Deny;
            decision.effective_permissions = None;
            decision.reason = message;
            return Ok((decision, Some(denial)));
        }
        Ok((decision, None))
    }

    fn evaluate_final(
        &self,
        input: &OsAuthorizationRequest,
        decision: &mut Decision,
    ) -> Result<(), PdpError> {
        let mut current = input.clone();
        if !input.context.additional_permissions.is_empty() {
            current.context.requested_permissions = input.context.combined_permissions()?;
        }
        let (mut projection, advice) = self.authorize(&current)?;
        let mut requirements = Requirements::collect(advice)?;
        if let Some(transform) = requirements.transform.take() {
            let mut candidate = transform_candidate(&current.context.launch, &transform)
                .map_err(|_| invalid_transform())?;
            let program_changed = candidate.program != current.context.launch.program;
            if (program_changed || candidate.cwd != current.context.launch.cwd)
                && !candidate.program.starts_with('/')
            {
                decision.verdict = DecisionVerdict::Defer;
                decision.warnings = requirements.warnings;
                decision.reason = "changed command requires local program resolution".into();
                return Ok(());
            }
            if program_changed {
                candidate.resolved_program.clone_from(&candidate.program);
            }
            candidate.validate().map_err(|_| invalid_transform())?;
            if candidate != current.context.launch {
                current.context.launch = candidate;
                current
                    .resource
                    .id
                    .clone_from(&current.context.launch.program);
                current.validate().map_err(|_| invalid_transform())?;
                let (final_projection, final_advice) = self.authorize(&current)?;
                projection = final_projection;
                let final_requirements = Requirements::collect(final_advice)?;
                if final_requirements
                    .transform
                    .as_ref()
                    .is_some_and(|next| next != &transform)
                {
                    return Err(PdpError::Denied(
                        Denial::InvalidTransform,
                        "a second distinct transform is unsupported".into(),
                    ));
                }
                requirements.approval |= final_requirements.approval;
                // An original requirement still gates execution, but is not a final resource grant.
                for item in &mut requirements.approval_items {
                    item.target = ApprovalTarget::Execution {
                        original_request: true,
                    };
                }
                requirements
                    .approval_items
                    .extend(final_requirements.approval_items);
                requirements.warnings.extend(final_requirements.warnings);
                requirements
                    .approval_reasons
                    .extend(final_requirements.approval_reasons);
            }
        }
        decision.permission_removals = std::mem::take(&mut projection.removals);
        for target in &input.context.additional_permissions {
            if !projection.permits_extra(target) {
                return Err(self.extra_denial(&current, target, &decision.permission_removals));
            }
            requirements.approval = true;
            requirements.approval_items.push(ApprovalRequirement {
                target: target.clone(),
                message: Some("Additional permission for this command".into()),
            });
        }
        requirements.warnings.sort();
        requirements.warnings.dedup();
        decision.warnings = requirements.warnings;
        decision.verdict = if requirements.approval {
            DecisionVerdict::StepUp
        } else if current.context.launch != input.context.launch || projection.narrowed {
            DecisionVerdict::Modify
        } else {
            DecisionVerdict::Allow
        };
        decision.launch = current.context.launch;
        decision.require_files = projection.require_files.into_keys().collect();
        decision.effective_permissions = Some(projection.permissions);
        requirements.approval_items.sort();
        requirements.approval_items.dedup();
        decision.approval_requirements = requirements.approval_items;
        decision.reason = match decision.verdict {
            DecisionVerdict::StepUp => "the final invocation requires explicit confirmation",
            DecisionVerdict::Modify => "the final command or permissions differ from the request",
            _ => "the invocation and OS permissions are authorized",
        }
        .into();
        if requirements.approval && !requirements.approval_reasons.is_empty() {
            requirements.approval_reasons.sort();
            requirements.approval_reasons.dedup();
            decision.reason = requirements.approval_reasons.join("; ");
        }
        Ok(())
    }

    fn authorize(
        &self,
        input: &OsAuthorizationRequest,
    ) -> Result<(Projection, Vec<ScopedAdvice>), PdpError> {
        let command = request::invocation(input, &self.schema, true)?;
        let executable = request::invocation(input, &self.schema, false)?;
        let mut advice = Vec::new();
        let command = self.policy.evaluate(&command)?;
        let executable = self.policy.evaluate(&executable)?;
        let mut forbids = command.forbids;
        forbids.extend(executable.forbids);
        if !forbids.is_empty() {
            return Err(forbidden(forbids, None));
        }
        if !command.allowed && !executable.allowed {
            return Err(PdpError::Denied(
                Denial::MissingPermission {
                    actions: &["process.spawn", "file.exec"],
                },
                "neither process.spawn nor file.exec is permitted".into(),
            ));
        }
        advice.extend(
            command
                .advice
                .into_iter()
                .chain(executable.advice)
                .map(|value| {
                    (
                        ApprovalTarget::Execution {
                            original_request: false,
                        },
                        value,
                    )
                }),
        );
        let permissions = self.permissions(input, &mut advice)?;
        Ok((permissions, advice))
    }

    fn base_decision(
        &self,
        input: &OsAuthorizationRequest,
        now: u64,
    ) -> Result<Decision, PdpError> {
        let expires_at = now
            .checked_add(crate::DECISION_TTL_SECONDS)
            .ok_or_else(|| PdpError::Configuration("decision expiry overflow".into()))?;
        Ok(Decision {
            decision_id: uuid::Uuid::new_v4().to_string(),
            request_id: input.request_id.clone(),
            execution_id: input.context.execution_id.clone(),
            request_digest: input.digest()?,
            policy_version: self.version.clone(),
            expires_at,
            principal: input.context.agent.clone(),
            launch: input.context.launch.clone(),
            verdict: DecisionVerdict::Deny,
            effective_permissions: None,
            reason: String::new(),
            permission_removals: vec![],
            approval_requirements: Vec::new(),
            warnings: Vec::new(),
            require_files: Vec::new(),
        })
    }
}

impl Requirements {
    fn collect(advice: Vec<ScopedAdvice>) -> Result<Self, PdpError> {
        let mut requirements = Self::default();
        for (target, advice) in advice {
            match advice.verdict {
                AdviceVerdict::Warn => requirements.warnings.push(
                    advice
                        .message
                        .or(advice.reason)
                        .unwrap_or_else(|| "policy warning".into()),
                ),
                AdviceVerdict::Escalate => {
                    requirements.approval = true;
                    requirements.approval_items.push(ApprovalRequirement {
                        target,
                        message: advice
                            .message
                            .clone()
                            .filter(|value| !value.trim().is_empty()),
                    });
                    if let Some(reason) = advice.message.or(advice.reason) {
                        requirements.approval_reasons.push(reason);
                    }
                }
                AdviceVerdict::Transform => {
                    let transform = advice.transform.ok_or_else(|| {
                        PdpError::Evaluation("transform advice has no replacement".into())
                    })?;
                    if requirements
                        .transform
                        .as_ref()
                        .is_some_and(|other| other != &transform)
                    {
                        return Err(PdpError::Denied(
                            Denial::InvalidTransform,
                            "conflicting transform requirements".into(),
                        ));
                    }
                    requirements.transform = Some(transform);
                }
            }
        }
        Ok(requirements)
    }
}

fn invalid_transform() -> PdpError {
    PdpError::Denied(
        Denial::InvalidTransform,
        "The policy replacement is not a valid command.".into(),
    )
}

fn transform_candidate(
    launch: &CommandRequest,
    transform: &Transform,
) -> Result<CommandRequest, PdpError> {
    let mut candidate = launch.clone();
    match transform.path.as_str() {
        "$target.program" => {
            candidate.program = serde_json::from_value(transform.value.clone())
                .map_err(|error| PdpError::Unsupported(error.to_string()))?;
        }
        "$target.args" => {
            candidate.args = serde_json::from_value(transform.value.clone())
                .map_err(|error| PdpError::Unsupported(error.to_string()))?;
        }
        "$target.cwd" => {
            candidate.cwd = serde_json::from_value(transform.value.clone())
                .map_err(|error| PdpError::Unsupported(error.to_string()))?;
        }
        _ => {
            return Err(PdpError::Unsupported(
                "transform may replace only program, args, or cwd".into(),
            ));
        }
    }
    if candidate.program.is_empty()
        || candidate.program.contains('\0')
        || candidate.args.iter().any(|arg| arg.contains('\0'))
    {
        return Err(PdpError::Unsupported("invalid transformed command".into()));
    }
    crate::path_conditions::check_path(&candidate.cwd)?;
    Ok(candidate)
}
