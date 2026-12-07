//! Checks runtime control authority and durable operation transitions.

use super::{array, number, same, string};
use crate::{require, Error, Registry};
use serde_json::Value;

impl Registry {
    /// Checks a control grant against a trusted, current runtime binding.
    ///
    /// # Errors
    /// Rejects wrong owners, holders, generations, actions or expiry. The caller
    /// must authenticate the issuer and serialize this check with the action.
    pub fn validate_control(
        &self,
        grant: &Value,
        runtime: &Value,
        holder: &str,
        action: &str,
        now_ms: u64,
    ) -> Result<(), Error> {
        self.validate("control-grant-v1", grant)?;
        self.validate("runtime-binding-v1", runtime)?;
        same(grant, runtime, &["runtime_id", "binding_revision"])?;
        require(
            grant["runtime_generation"] == runtime["generation"]
                && grant["issuer_id"] == runtime["owner_id"]
                && grant["holder_id"] == holder,
            "control authority mismatch",
        )?;
        require(
            number(&grant["expires_at_ms"])? > now_ms
                && array(&grant["actions"])?.contains(&Value::String(action.into())),
            "control grant expired or action absent",
        )?;
        require(
            runtime["state"] != "detached"
                && ((action == "stop" && runtime["state"] == "running")
                    || (action == "resume" && runtime["state"] == "suspended")),
            "control action incompatible with runtime state",
        )
    }

    /// Validates a durable operation journal transition without executing it.
    ///
    /// # Errors
    /// Rejects identity mutation, skipped approval, invalid sequence and retries
    /// from uncertainty. Identical records are valid idempotent reads, never
    /// authorization to repeat an effect. Storage must enforce compare-and-swap.
    pub fn validate_operation_transition(
        &self,
        previous: &Value,
        next: &Value,
    ) -> Result<(), Error> {
        self.validate("operation-record-v1", previous)?;
        self.validate("operation-record-v1", next)?;
        same(
            previous,
            next,
            &[
                "operation_id",
                "capability",
                "scope",
                "resource_id",
                "resource_generation",
                "expected_revision",
                "input_digest",
                "idempotency_key",
            ],
        )?;
        if previous == next {
            return Ok(());
        }
        require(
            number(&previous["sequence"])? + 1 == number(&next["sequence"])?,
            "operation sequence must advance once",
        )?;
        if previous.get("approval_ref").is_some() {
            same(previous, next, &["approval_ref"])?;
        }
        let from = string(&previous["state"])?;
        let to = string(&next["state"])?;
        require(
            matches!(
                (from, to),
                ("prepared", "approved" | "no_effect")
                    | ("approved", "started" | "no_effect")
                    | ("started", "succeeded" | "no_effect" | "uncertain")
                    | ("uncertain", "succeeded" | "no_effect" | "uncertain")
            ),
            "invalid operation transition",
        )
    }
}
